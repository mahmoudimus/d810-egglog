"""D810 plugin API 1 activation for the optional Egglog provider."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from d810.mba.extension_api import MbaResidualObservationSink

if TYPE_CHECKING:
    from d810.core.plugins import PluginActivationContext


def native_mba_host_services():
    """Resolve the IDA-bound host only when activation is requested."""

    from d810.backends.mba.extension_host import native_mba_host_services as factory

    return factory()


def _new_optimizer(host):
    optimizer_module = importlib.import_module("d810_egglog.rules.egglog_optimizer")
    return optimizer_module.EgglogOptimizer(host=host)


def d810_backend_probe() -> str | None:
    """Forward probing so loading this protocol object stays lightweight."""

    runtime_module = importlib.import_module("d810_egglog.runtime")
    return runtime_module.d810_backend_probe()


class _Activation:
    def __init__(self, context: PluginActivationContext, host: object) -> None:
        self._context = context
        self._host = host
        self._rules: list[object] = []
        self._closed = False

    def create_implementation(self, implementation_id: str) -> object:
        if self._closed:
            raise RuntimeError("Egglog plugin activation is closed")
        if implementation_id != "egglog-optimizer":
            raise ValueError(f"unknown implementation ID: {implementation_id!r}")
        rule = _new_optimizer(self._host)
        try:
            rule.bind_mba_host(self._host)
        except BaseException as error:
            cleanup_error: BaseException | None = None
            try:
                close = getattr(rule, "close", None)
                if callable(close):
                    close()
            except BaseException as cleanup_failure:
                cleanup_error = cleanup_failure
            if cleanup_error is not None:
                raise BaseExceptionGroup(
                    "Egglog implementation construction and cleanup failed",
                    [error, cleanup_error],
                )
            raise
        self._rules.append(rule)
        return rule

    def capability_offers(self) -> tuple[object, ...]:
        return ()

    def release_implementation(self, implementation: object) -> None:
        """Release one activation-owned rule by exact object identity."""

        for index, rule in enumerate(self._rules):
            if rule is implementation:
                del self._rules[index]
                break
        else:
            return

        close = getattr(implementation, "close", None)
        if callable(close):
            close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        errors: list[BaseException] = []
        try:
            for rule in self._rules:
                try:
                    close = getattr(rule, "close", None)
                except BaseException as exc:
                    errors.append(exc)
                    continue
                if not callable(close):
                    continue
                try:
                    close()
                except BaseException as exc:
                    errors.append(exc)
        finally:
            self._rules.clear()
            self._context = None
            self._host = None
        if errors:
            raise BaseExceptionGroup("Egglog plugin close failed", errors)


class _Plugin:
    def activate(self, context: PluginActivationContext) -> _Activation:
        # The registry validates manifest IDs before activation. Resolve the
        # typed capability here as the activation gate and retain the scoped
        # host view for the outer D810 publication finalizer.
        context.host.require(MbaResidualObservationSink)
        host = native_mba_host_services()
        return _Activation(context, host)


PLUGIN = _Plugin()

__all__ = ["PLUGIN", "d810_backend_probe"]
