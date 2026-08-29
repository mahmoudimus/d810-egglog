"""Contract tests for the cheap d810-egglog entry-point manifest."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import tomllib
from pathlib import Path

import pytest


def test_manifest_has_the_exact_backend_declaration() -> None:
    from d810_egglog import MANIFEST

    assert MANIFEST == {
        "name": "egglog",
        "api_version": 1,
        "provides": "d810_egglog.plugin:PLUGIN",
        "requires": ("d810.mba.residual-observation.v1",),
        "implements": {"mba-egraph": "egglog-optimizer"},
    }


def test_plugin_activation_binds_one_native_host_and_creates_fresh_rules(
    monkeypatch,
) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810.mba.extension_api import MbaResidualObservationSink
    from d810_egglog import plugin

    class Host:
        def __init__(self):
            self.required = []

        def validate(self, requirements):
            self.validated.append(tuple(requirements))

        def require(self, capability):
            assert capability.__name__ == "MbaResidualObservationSink"
            self.required.append(capability)
            return object()

    host = Host()
    native_host = object()
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: native_host)

    class FakeOptimizer:
        def __init__(self):
            self._host = None

        def bind_mba_host(self, bound_host):
            self._host = bound_host

    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FakeOptimizer())
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", "d810-egglog", "0.1.0", "test"),
            host=host,
        )
    )

    first = activation.create_implementation("egglog-optimizer")
    second = activation.create_implementation("egglog-optimizer")
    assert first is not second
    assert first._host is native_host
    assert second._host is native_host
    assert host.required == [MbaResidualObservationSink]


def test_concurrent_exact_releases_do_not_orphan_or_double_clean(monkeypatch):
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    cleaned = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self)

    names = iter(("first", "second"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(
        plugin,
        "_new_optimizer",
        lambda _host: FakeOptimizer(next(names)),
    )
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )
    first = activation.create_implementation("egglog-optimizer")
    second = activation.create_implementation("egglog-optimizer")

    class CoordinatedRules(list):
        def __init__(self, values):
            super().__init__(values)
            self.first_iteration = threading.Event()
            self.second_iteration = threading.Event()
            self.allow_first = threading.Event()
            self.allow_second = threading.Event()
            self._iteration_count = 0
            self._iteration_lock = threading.Lock()

        def __iter__(self):
            with self._iteration_lock:
                self._iteration_count += 1
                iteration = self._iteration_count
            if iteration == 1:
                self.first_iteration.set()
                self.allow_first.wait(2)
            elif iteration == 2:
                self.second_iteration.set()
                self.allow_second.wait(2)
            return super().__iter__()

    rules = CoordinatedRules([first, second])
    activation._rules = rules
    errors = []

    def release_second():
        try:
            activation.release_implementation(second)
        except BaseException as error:
            errors.append(error)

    def release_first():
        try:
            activation.release_implementation(first)
        except BaseException as error:
            errors.append(error)

    second_thread = threading.Thread(target=release_second)
    first_thread = threading.Thread(target=release_first)
    second_thread.start()
    assert rules.first_iteration.wait(2)
    first_thread.start()
    second_iteration_started = rules.second_iteration.wait(2)
    if second_iteration_started:
        rules.allow_second.set()
    rules.allow_first.set()
    rules.allow_second.set()
    second_thread.join(2)
    first_thread.join(2)

    assert not second_thread.is_alive()
    assert not first_thread.is_alive()
    assert errors == []
    assert sorted(cleaned, key=lambda rule: rule.name) == [first, second]
    assert rules == []


def test_concurrent_create_and_close_drains_new_rule_once(monkeypatch):
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    construction_started = threading.Event()
    allow_construction = threading.Event()
    close_reached_rules = threading.Event()
    cleaned = []

    class FakeOptimizer:
        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self)

    class Rules(list):
        def clear(self):
            close_reached_rules.set()
            super().clear()

    def new_optimizer(_host):
        construction_started.set()
        assert allow_construction.wait(2)
        return FakeOptimizer()

    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", new_optimizer)
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )
    activation._rules = Rules()
    errors = []
    created = []

    def create():
        try:
            created.append(activation.create_implementation("egglog-optimizer"))
        except BaseException as error:
            errors.append(error)

    def close():
        try:
            activation.close()
        except BaseException as error:
            errors.append(error)

    create_thread = threading.Thread(target=create)
    close_thread = threading.Thread(target=close)
    create_thread.start()
    assert construction_started.wait(2)
    close_thread.start()
    close_reached_rules.wait(0.2)
    allow_construction.set()
    create_thread.join(2)
    close_thread.join(2)

    assert not create_thread.is_alive()
    assert not close_thread.is_alive()
    assert errors == []
    assert len(created) == 1
    assert cleaned == created
    assert activation._rules == []


def test_plugin_rejects_unknown_ids_and_construction_after_idempotent_close(
    monkeypatch,
) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    class Host:
        def validate(self, _requirements):
            return None

        def require(self, _capability):
            return object()

    monkeypatch.setattr(plugin, "native_mba_host_services", object)
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    with pytest.raises(ValueError, match="unknown implementation"):
        activation.create_implementation("EgglogOptimizer")
    activation.close()
    activation.close()
    with pytest.raises(RuntimeError, match="closed"):
        activation.create_implementation("egglog-optimizer")


def test_plugin_binding_failure_cleans_unpublished_optimizer(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    closed = []

    class FailingOptimizer:
        def bind_mba_host(self, _host):
            raise RuntimeError("bind failed")

        def close(self):
            closed.append(self)

    optimizer = FailingOptimizer()
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: optimizer)
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )

    with pytest.raises(RuntimeError, match="bind failed"):
        activation.create_implementation("egglog-optimizer")

    assert closed == [optimizer]
    assert activation._rules == []


def test_plugin_binding_and_cleanup_failures_are_aggregated(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    class FailingOptimizer:
        def bind_mba_host(self, _host):
            raise KeyboardInterrupt("bind failed")

        def close(self):
            raise SystemExit("cleanup failed")

    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FailingOptimizer())
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )

    with pytest.raises(BaseExceptionGroup) as raised:
        activation.create_implementation("egglog-optimizer")

    assert isinstance(raised.value.exceptions[0], KeyboardInterrupt)
    assert isinstance(raised.value.exceptions[1], SystemExit)
    assert activation._rules == []


def test_plugin_binding_preserves_hostile_close_lookup(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    class FailingOptimizer:
        def __getattribute__(self, name):
            if name == "close":
                raise RuntimeError("close lookup failed")
            return super().__getattribute__(name)

        def bind_mba_host(self, _host):
            raise KeyboardInterrupt("bind failed")

    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FailingOptimizer())
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )

    with pytest.raises(BaseExceptionGroup) as raised:
        activation.create_implementation("egglog-optimizer")

    assert isinstance(raised.value.exceptions[0], KeyboardInterrupt)
    assert "close lookup failed" in str(raised.value.exceptions[1])
    assert activation._rules == []


def test_plugin_close_attempts_every_rule_and_clears_activation_state(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    closed: list[str] = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def bind_mba_host(self, _host):
            return None

        def close(self):
            closed.append(self.name)
            if self.name == "first":
                raise ValueError("first close failed")

    names = iter(("first", "second"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FakeOptimizer(next(names)))

    class Host:
        def require(self, _capability):
            return object()

    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    activation.create_implementation("egglog-optimizer")
    activation.create_implementation("egglog-optimizer")

    with pytest.raises(ExceptionGroup, match="Egglog plugin close failed"):
        activation.close()
    assert closed == ["first", "second"]
    assert activation._rules == []
    assert activation._context is None
    assert activation._host is None
    activation.close()


def test_plugin_close_continues_after_hostile_close_lookup(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    closed: list[str] = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def __getattribute__(self, name):
            if name == "close" and object.__getattribute__(self, "name") == "first":
                raise RuntimeError("first close lookup failed")
            return super().__getattribute__(name)

        def bind_mba_host(self, _host):
            return None

        def close(self):
            closed.append(self.name)

    names = iter(("first", "second"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FakeOptimizer(next(names)))
    host = type("Host", (), {"require": lambda self, _capability: object()})()
    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=host,
        )
    )
    activation.create_implementation("egglog-optimizer")
    activation.create_implementation("egglog-optimizer")

    with pytest.raises(BaseExceptionGroup, match="Egglog plugin close failed"):
        activation.close()

    assert closed == ["second"]
    assert activation._rules == []


def test_plugin_release_removes_only_the_exact_rule_and_cleans_it_up(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    cleaned: list[str] = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def __eq__(self, _other):
            return True

        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self.name)

    names = iter(("first", "second"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(
        plugin, "_new_optimizer", lambda _host: FakeOptimizer(next(names))
    )

    class Host:
        def require(self, _capability):
            return object()

    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    first = activation.create_implementation("egglog-optimizer")
    second = activation.create_implementation("egglog-optimizer")

    activation.release_implementation(second)

    assert cleaned == ["second"]
    assert len(activation._rules) == 1
    assert activation._rules[0] is first


def test_plugin_release_is_idempotent_for_owned_and_unknown_rules(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    cleaned: list[object] = []

    class FakeOptimizer:
        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self)

    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(plugin, "_new_optimizer", lambda _host: FakeOptimizer())

    class Host:
        def require(self, _capability):
            return object()

    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    rule = activation.create_implementation("egglog-optimizer")
    unknown = FakeOptimizer()

    activation.release_implementation(rule)
    activation.release_implementation(rule)
    activation.release_implementation(unknown)

    assert cleaned == [rule]
    assert activation._rules == []


def test_plugin_release_failure_removes_rule_and_close_aggregates_remaining_failures(
    monkeypatch,
) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    cleaned: list[str] = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self.name)
            if self.name == "released":
                raise KeyboardInterrupt("release failed")
            if self.name == "remaining-one":
                raise ValueError("first close failed")
            raise RuntimeError("second close failed")

    names = iter(("released", "remaining-one", "remaining-two"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(
        plugin, "_new_optimizer", lambda _host: FakeOptimizer(next(names))
    )

    class Host:
        def require(self, _capability):
            return object()

    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    released = activation.create_implementation("egglog-optimizer")
    activation.create_implementation("egglog-optimizer")
    activation.create_implementation("egglog-optimizer")

    with pytest.raises(KeyboardInterrupt, match="release failed"):
        activation.release_implementation(released)
    assert [rule.name for rule in activation._rules] == [
        "remaining-one",
        "remaining-two",
    ]

    with pytest.raises(BaseExceptionGroup, match="Egglog plugin close failed") as exc_info:
        activation.close()
    assert cleaned == ["released", "remaining-one", "remaining-two"]
    assert len(exc_info.value.exceptions) == 2
    assert isinstance(exc_info.value.exceptions[0], ValueError)
    assert isinstance(exc_info.value.exceptions[1], RuntimeError)


def test_plugin_close_after_release_does_not_clean_released_rule_twice(monkeypatch) -> None:
    from d810.core.plugins import PluginActivationContext, PluginIdentity
    from d810_egglog import plugin

    cleaned: list[str] = []

    class FakeOptimizer:
        def __init__(self, name):
            self.name = name

        def bind_mba_host(self, _host):
            return None

        def close(self):
            cleaned.append(self.name)

    names = iter(("released", "remaining"))
    monkeypatch.setattr(plugin, "native_mba_host_services", lambda: object())
    monkeypatch.setattr(
        plugin, "_new_optimizer", lambda _host: FakeOptimizer(next(names))
    )

    class Host:
        def require(self, _capability):
            return object()

    activation = plugin.PLUGIN.activate(
        PluginActivationContext(
            identity=PluginIdentity("egglog", None, None, "test"),
            host=Host(),
        )
    )
    released = activation.create_implementation("egglog-optimizer")
    activation.create_implementation("egglog-optimizer")

    activation.release_implementation(released)
    activation.close()

    assert cleaned == ["released", "remaining"]


def test_optimizer_close_releases_host_and_transient_state() -> None:
    pytest.importorskip("ida_hexrays")
    from d810_egglog.rules.egglog_optimizer import EgglogOptimizer

    class Host:
        def maturities_for_names(self, _names):
            return (1,)

    host = Host()
    optimizer = EgglogOptimizer(host=host)
    optimizer._pending_provider_observation = object()
    optimizer._pending_composite_rewrite = object()
    optimizer._composite_cache = object()
    optimizer._replay_semantics = object()
    optimizer._function_budget = object()
    optimizer._stage_timer = object()
    optimizer._last_provider_outcome = object()
    optimizer.close()

    assert optimizer._host is None
    assert optimizer._pending_provider_observation is None
    assert optimizer._pending_composite_rewrite is None
    assert optimizer._composite_cache is None
    assert optimizer._replay_semantics is None
    assert optimizer._function_budget is None
    assert optimizer._stage_timer is None
    assert optimizer._last_provider_outcome is None


def test_project_metadata_declares_the_runtime_python_floor() -> None:
    extension_root = Path(__file__).parents[2]
    metadata = tomllib.loads(
        (extension_root / "pyproject.toml").read_text(encoding="utf-8")
    )

    assert metadata["project"]["requires-python"] == ">=3.11"


def test_root_manifest_import_does_not_load_runtime_or_optional_dependencies() -> None:
    extension_root = Path(__file__).parents[2]
    core_root = os.environ.get("D810_EGGLOG_CORE_SRC", "")
    script = """
import sys
import d810_egglog

assert d810_egglog.MANIFEST["name"] == "egglog"
for module in (
    "egglog",
    "d810_egglog.runtime",
    "d810_egglog.rules",
    "d810_egglog.rules.egglog_optimizer",
    "d810.manager",
    "d810.ui",
):
    assert module not in sys.modules, module
"""
    env = dict(os.environ)
    inherited = [value for value in (core_root, env.get("PYTHONPATH", "")) if value]
    env["PYTHONPATH"] = os.pathsep.join((str(extension_root / "src"), *inherited))
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
