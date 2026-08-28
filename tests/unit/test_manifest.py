"""Contract tests for the cheap d810-egglog entry-point manifest."""

from __future__ import annotations

import os
import subprocess
import sys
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
