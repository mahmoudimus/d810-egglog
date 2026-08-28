"""Provider receipts, replay, and outer-mutation guards on native candidates."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

ida_hexrays = pytest.importorskip("ida_hexrays")
pytest.importorskip("egglog")


@pytest.fixture(autouse=True)
def _release_native_hexrays_state():
    """Release generated microcode before the next native proof test.

    The cross-block preparation case calls ``gen_microcode`` directly.  IDA
    retains cfunc/microcode state beyond the disposable database fixture, and
    that stale state makes a later synthetic proof fail only in module order.
    Keep this acceptance module lifecycle-local instead of relying on test
    ordering or forking an already initialized IDA process.
    """

    yield
    import gc

    ida_hexrays.clear_cached_cfuncs()
    gc.collect()


from d810.mba.extension_api import compiled_rules_for_families  # noqa: E402
from d810.mba.extension_api import (  # noqa: E402
    MbaResidualObservationSink,
    NativeMbaReconstruction,
    NativeMbaCandidate,
    PendingMbaProviderObservation,
    profile_typed_term,
)
from d810.mba.provider_outcome import (  # noqa: E402
    MbaProviderOutcome,
    ProviderOutcomeStatus,
)
from d810.mba.provider_routing import MbaProviderKind  # noqa: E402
from d810.mba.semantic_canonicalization import canonicalize_mba_term  # noqa: E402
from d810.mba.typed_term import TypedBvTerm, term_fingerprint  # noqa: E402
from d810.core.function_execution_identity import (  # noqa: E402
    FunctionExecutionIdentity,
    MbaObservationContext,
)
from d810.core.plugins import PluginIdentity, PluginRuleServices  # noqa: E402
from d810.mba.discovery_store import MbaDiscoveryStore  # noqa: E402
from d810.mba.discovery_models import ResidualGroupState  # noqa: E402
from d810.mba.residual_observation_sink import (  # noqa: E402
    SqliteMbaResidualObservationSink,
)
from d810.optimizers.microcode.instructions.peephole.handler import (  # noqa: E402
    PeepholeOptimizer,
    PeepholeSimplificationRule,
)
from d810.hexrays.hooks.optinsn_adapter import InstructionOptimizerManager  # noqa: E402
from d810.hexrays.hooks import optinsn_adapter  # noqa: E402
from d810_egglog.composite_rewrite import EgglogCompositeRewrite  # noqa: E402
from d810_egglog.rules.egglog_optimizer import EgglogOptimizer  # noqa: E402
from d810_egglog.saturation import (  # noqa: E402
    EgglogExtractionBudget,
    extract_bounded_term,
)
from d810_egglog.structural_rules import structural_catalogue_for_rules  # noqa: E402
from tests.system.e2e.test_domain_lifted_semantic_simplification import (  # noqa: E402
    _native_candidate_terms,
    _native_fixed_shift_case,
    _native_semantic_instruction,
)


def _native_handler(*, time_budget_ms: int, learned_replay_enabled: bool = False):
    handler = EgglogOptimizer()
    handler.configure(
        {
            "families": ["xor"],
            "maturities": ["GLOBAL_OPTIMIZED"],
            "max_leaves": 2,
            "max_operator_nodes": 16,
            "max_degree": 1,
            "saturation_rounds": 1,
            "max_eclasses": 128,
            "max_enodes": 256,
            "max_rule_firings": 32,
            "time_budget_ms": time_budget_ms,
            "learned_replay_enabled": learned_replay_enabled,
            "require_proof": True,
        }
    )
    # The native semantic fixture intentionally reaches the extension's
    # saturation/replay path rather than the direct catalogue fast path.
    handler._direct_native_application = lambda **_kwargs: None
    handler.cross_block_constant_preparation = True
    return handler


def _interactive_instruction(*, historical: bool = False):
    """Use the smallest supported width for the wall-clock-bounded proof lane."""

    return _native_semantic_instruction(
        historical=historical,
        destination_size=1,
    )


def _publication_pending() -> PendingMbaProviderObservation:
    raw = TypedBvTerm(
        "xor",
        32,
        children=(TypedBvTerm(None, 32, value=1), TypedBvTerm(None, 32, value=2)),
    )
    canonical = canonicalize_mba_term(raw).canonical_term
    return PendingMbaProviderObservation(
        attempt_uuid=str(uuid4()),
        raw_term=raw,
        canonical_term=canonical,
        outcome=MbaProviderOutcome(
            provider=MbaProviderKind.EGRAPH,
            status=ProviderOutcomeStatus.UNCHANGED,
            fingerprint=term_fingerprint(canonical),
            input_cost=(2, 3),
        ),
        candidate_cost=(2, 3),
    )


class _SinkHost:
    def __init__(self, sink):
        self.sink = sink

    def require(self, capability):
        assert capability is MbaResidualObservationSink
        return self.sink


class _RecordingSink:
    def __init__(self, sink):
        self.sink = sink
        self.records = []

    def record(self, observation):
        self.records.append(observation)
        return self.sink.record(observation)


class _TerminalProvider(PeepholeSimplificationRule):
    NAME = "Task10TerminalProvider"
    maturities = []

    def __init__(self, pending):
        super().__init__()
        self.pending = pending

    def check_and_replace(self, _blk, _ins):
        return None

    def pending_provider_observation(self):
        pending, self.pending = self.pending, None
        return pending


class _PreparedCandidateHost:
    def __init__(self, candidate, replacement_instruction=None):
        self.candidate = candidate
        self.replacement_instruction = replacement_instruction

    def maturities_for_names(self, _names):
        return (ida_hexrays.MMAT_PREOPTIMIZED,)

    def capture_instruction(self, _instruction):
        return self.candidate

    def prepare_cross_block(self, candidate, **_kwargs):
        return candidate

    def rebuild(self, _candidate, _replacement_term):
        return NativeMbaReconstruction(
            replacement_ast=object(),
            replacement_instruction=self.replacement_instruction,
        )

    def prove(self, _candidate, _reconstruction, **_kwargs):
        return True


class _ManagerInstruction:
    def __init__(self, *, marker=0):
        self.opcode = ida_hexrays.m_add
        self.ea = 0x401002
        self.d = SimpleNamespace(size=4)
        self.marker = marker

    def swap(self, other):
        self.marker = other.marker

    def _print(self):
        return f"manager-instruction-{self.marker}"


def _manager_context():
    identity = FunctionExecutionIdentity(
        input_identity="idb-local:12345678-1234-5678-1234-567812345678",
        input_identity_provenance="current_idb",
        external_evidence_allowed=False,
        database_uuid="12345678-1234-5678-1234-567812345678",
        database_identity="task10-real-egglog-idb",
        function_ea=0x401000,
        function_rva=0x1000,
        function_fingerprint="task10-real-egglog-function",
        decompilation_session_id="12345678-1234-5678-1234-567812345679",
        top_level_epoch=1,
        maturity="ir.canonical",
        evidence_generation=1,
    )
    return MbaObservationContext(
        function_identity=identity,
        plugin_identity=PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
        instruction_ea=0x401002,
        block_serial=7,
        block_ea=0x401000,
    )


def _real_manager(rule, context):
    optimizer = PeepholeOptimizer([ida_hexrays.MMAT_PREOPTIMIZED], stats=None)
    assert optimizer.add_rule(rule)
    manager = InstructionOptimizerManager.__new__(InstructionOptimizerManager)
    manager.current_maturity = ida_hexrays.MMAT_PREOPTIMIZED
    manager._active_optimizers = [optimizer]
    manager._last_optimizer_tried = None
    manager._rewrite_seen = defaultdict(set)
    manager._cycle_quarantined_rule_names = defaultdict(set)
    manager._scheduled_implementation_names = frozenset()
    manager._resolve_active_instruction_rule_names = lambda _blk: None
    manager._residual_admission_cache_key = None
    manager._residual_admission_cache_value = False
    manager._has_active_fast_mba_provider = lambda **_kwargs: False
    manager.analyzer = SimpleNamespace(analyze=lambda _blk, _ins: None)
    manager.stats = None
    manager.generate_z3_code = False
    manager._observation_context_for_rule = lambda *_args, **_kwargs: context
    manager._set_residual_admission = lambda *_args, **_kwargs: None
    return manager


def _improved_candidate():
    leaf_x = TypedBvTerm(None, 32, leaf_key=("register", "x"))
    leaf_y = TypedBvTerm(None, 32, leaf_key=("register", "y"))
    raw_term = TypedBvTerm(
        "add",
        32,
        children=(
            TypedBvTerm("xor", 32, children=(leaf_x, leaf_y)),
            TypedBvTerm(
                "mul",
                32,
                children=(
                    TypedBvTerm(None, 32, value=2),
                    TypedBvTerm("and", 32, children=(leaf_x, leaf_y)),
                ),
            ),
        ),
    )
    term = canonicalize_mba_term(raw_term).canonical_term
    return NativeMbaCandidate(
        destination_size=4,
        term=term,
        raw_term=raw_term,
        profile=profile_typed_term(raw_term),
        native_context=object(),
    )


def _real_improved_manager(sink, replacement_instruction):
    candidate = _improved_candidate()
    host = _PreparedCandidateHost(candidate, replacement_instruction)
    rule = EgglogOptimizer(host=host)
    rule.configure(
        {
            "families": ["add"],
            "max_leaves": 2,
            "max_operator_nodes": 16,
            "max_degree": 1,
            "saturation_rounds": 1,
            "max_eclasses": 128,
            "max_enodes": 256,
            "max_rule_firings": 32,
            "time_budget_ms": 1000,
            "require_proof": True,
        }
    )
    rule._direct_native_application = lambda **_kwargs: None
    rule.begin_provider_outcome_capture()
    rule.bind_plugin_services(
        PluginRuleServices(
            PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
            _SinkHost(sink),
        )
    )
    return _real_manager(rule, _manager_context()), rule


def test_real_egglog_provider_publishes_candidate_budget_once(monkeypatch):
    """A valid prepared Egglog candidate survives admission-budget refusal."""

    store = MbaDiscoveryStore(":memory:")
    sink = _RecordingSink(SqliteMbaResidualObservationSink(store))
    leaf_x = TypedBvTerm(None, 32, leaf_key=("register", "x"))
    leaf_y = TypedBvTerm(None, 32, leaf_key=("register", "y"))
    term = TypedBvTerm("add", 32, children=(leaf_x, leaf_y))
    candidate = NativeMbaCandidate(
        destination_size=4,
        term=term,
        raw_term=term,
        profile=profile_typed_term(term),
        native_context=object(),
    )
    host = _PreparedCandidateHost(candidate)
    rule = EgglogOptimizer(host=host)
    rule.configure(
        {
            "families": ["add"],
            "max_leaves": 1,
            "max_operator_nodes": 16,
            "time_budget_ms": 1000,
            "require_proof": True,
        }
    )
    rule.bind_plugin_services(
        PluginRuleServices(
            PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
            _SinkHost(sink),
        )
    )
    optimizer = PeepholeOptimizer([ida_hexrays.MMAT_PREOPTIMIZED], stats=None)
    assert optimizer.add_rule(rule)
    manager = InstructionOptimizerManager.__new__(InstructionOptimizerManager)
    manager.current_maturity = ida_hexrays.MMAT_PREOPTIMIZED
    manager._active_optimizers = [optimizer]
    manager._last_optimizer_tried = None
    manager._rewrite_seen = defaultdict(set)
    manager._cycle_quarantined_rule_names = defaultdict(set)
    manager._scheduled_implementation_names = frozenset()
    manager._resolve_active_instruction_rule_names = lambda _blk: None
    manager._residual_admission_cache_key = None
    manager._residual_admission_cache_value = False
    manager._has_active_fast_mba_provider = lambda **_kwargs: False
    manager.analyzer = SimpleNamespace(analyze=lambda _blk, _ins: None)
    manager.stats = None
    manager.generate_z3_code = False
    identity = FunctionExecutionIdentity(
        input_identity="idb-local:12345678-1234-5678-1234-567812345678",
        input_identity_provenance="current_idb",
        external_evidence_allowed=False,
        database_uuid="12345678-1234-5678-1234-567812345678",
        database_identity="task10-real-egglog-idb",
        function_ea=0x401000,
        function_rva=0x1000,
        function_fingerprint="task10-real-egglog-function",
        decompilation_session_id="12345678-1234-5678-1234-567812345679",
        top_level_epoch=1,
        maturity="ir.canonical",
        evidence_generation=1,
    )
    context = MbaObservationContext(
        function_identity=identity,
        plugin_identity=PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
        instruction_ea=0x401002,
        block_serial=7,
        block_ea=0x401000,
    )
    manager._observation_context_for_rule = lambda *_args, **_kwargs: context
    manager._set_residual_admission = lambda *_args, **_kwargs: None
    monkeypatch.setattr(optinsn_adapter, "check_ins_mop_size_are_ok", lambda _x: True)
    blk = SimpleNamespace(
        mba=SimpleNamespace(maturity=ida_hexrays.MMAT_PREOPTIMIZED, entry_ea=0x401000),
        serial=7,
    )
    ins = SimpleNamespace(
        opcode=ida_hexrays.m_add,
        ea=0x401002,
        d=SimpleNamespace(size=4),
    )

    assert manager.optimize(blk, ins) is False
    assert manager.optimize(blk, ins) is False
    status = dict(store.status_counts().group_counts)
    assert status[ResidualGroupState.OBSERVED] == 1
    assert len(sink.records) == 2
    assert len({observation.attempt_uuid for observation in sink.records}) == 2
    for observation in sink.records:
        assert observation.raw_term == term
        assert observation.canonical_term == term
        assert observation.outcome.provider is MbaProviderKind.EGRAPH
        assert observation.context.plugin_identity.name == "egglog"
        assert observation.outcome.status is ProviderOutcomeStatus.OVER_BUDGET
        assert observation.candidate_cost == (1, 3)
        assert observation.outcome.input_cost == observation.candidate_cost
    assert rule.pending_provider_observation() is None
    store.close()


def test_real_egglog_manager_acceptance_is_not_published_as_residual(monkeypatch):
    """A real improved Egglog result is consumed by the outer acceptance hook."""

    store = MbaDiscoveryStore(":memory:")
    sink = _RecordingSink(SqliteMbaResidualObservationSink(store))
    replacement = _ManagerInstruction(marker=1)
    manager, rule = _real_improved_manager(sink, replacement)
    monkeypatch.setattr(optinsn_adapter, "check_ins_mop_size_are_ok", lambda _x: True)
    monkeypatch.setattr(optinsn_adapter, "count_minsn_nodes", lambda _x: 1)
    monkeypatch.setattr(
        optinsn_adapter,
        "hash_minsn",
        lambda instruction, _func_ea: instruction.marker,
    )
    block = SimpleNamespace(
        mba=SimpleNamespace(maturity=ida_hexrays.MMAT_PREOPTIMIZED, entry_ea=0x401000),
        serial=7,
    )
    instruction = _ManagerInstruction()

    assert manager.optimize(block, instruction) is True
    assert sink.records == []
    assert rule.provider_outcomes()[-1].status is ProviderOutcomeStatus.APPLIED
    store.close()


def test_real_egglog_manager_veto_publishes_one_improved_residual(monkeypatch):
    """An outer bloat veto publishes the real improved candidate exactly once."""

    store = MbaDiscoveryStore(":memory:")
    sink = _RecordingSink(SqliteMbaResidualObservationSink(store))
    replacement = _ManagerInstruction(marker=1)
    manager, rule = _real_improved_manager(sink, replacement)
    monkeypatch.setattr(optinsn_adapter, "check_ins_mop_size_are_ok", lambda _x: True)
    monkeypatch.setattr(
        optinsn_adapter,
        "count_minsn_nodes",
        lambda instruction: 1 if instruction.marker == 0 else 3,
    )
    monkeypatch.setattr(
        optinsn_adapter,
        "hash_minsn",
        lambda instruction, _func_ea: instruction.marker,
    )
    block = SimpleNamespace(
        mba=SimpleNamespace(maturity=ida_hexrays.MMAT_PREOPTIMIZED, entry_ea=0x401000),
        serial=7,
    )
    instruction = _ManagerInstruction()

    assert manager.optimize(block, instruction) is False
    assert len(sink.records) == 1
    observation = sink.records[0]
    assert observation.outcome.status is ProviderOutcomeStatus.IMPROVED
    assert observation.outcome.refusal_reason == "expression_bloat"
    assert observation.context.plugin_identity.name == "egglog"
    assert observation.canonical_term == canonicalize_mba_term(observation.raw_term).canonical_term
    assert observation.candidate_cost == observation.outcome.input_cost
    assert rule.pending_provider_observation() is None
    store.close()


def test_real_instruction_manager_publishes_terminal_provider_once(monkeypatch):
    """The public InstructionOptimizerManager owns the one publication drain."""

    store = MbaDiscoveryStore(":memory:")
    sink = SqliteMbaResidualObservationSink(store)
    rule = _TerminalProvider(_publication_pending())
    rule.bind_plugin_services(
        PluginRuleServices(
            PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
            _SinkHost(sink),
        )
    )
    optimizer = PeepholeOptimizer([ida_hexrays.MMAT_PREOPTIMIZED], stats=None)
    optimizer.add_rule(rule)
    manager = InstructionOptimizerManager.__new__(InstructionOptimizerManager)
    manager.current_maturity = ida_hexrays.MMAT_PREOPTIMIZED
    manager._active_optimizers = [optimizer]
    manager._last_optimizer_tried = None
    manager._rewrite_seen = defaultdict(set)
    manager._cycle_quarantined_rule_names = defaultdict(set)
    manager._scheduled_implementation_names = frozenset()
    manager._resolve_active_instruction_rule_names = lambda _blk: None
    manager._residual_admission_cache_key = None
    manager._residual_admission_cache_value = False
    manager._has_active_fast_mba_provider = lambda **_kwargs: False
    manager.analyzer = SimpleNamespace(analyze=lambda _blk, _ins: None)
    manager.stats = None
    manager.generate_z3_code = False
    identity = FunctionExecutionIdentity(
        input_identity="idb-local:12345678-1234-5678-1234-567812345678",
        input_identity_provenance="current_idb",
        external_evidence_allowed=False,
        database_uuid="12345678-1234-5678-1234-567812345678",
        database_identity="task10-runtime-idb",
        function_ea=0x401000,
        function_rva=0x1000,
        function_fingerprint="task10-function",
        decompilation_session_id="12345678-1234-5678-1234-567812345679",
        top_level_epoch=1,
        maturity="ir.canonical",
        evidence_generation=1,
    )
    context = MbaObservationContext(
        function_identity=identity,
        plugin_identity=PluginIdentity("egglog", "d810-egglog", "0.1.0", "task10"),
        instruction_ea=0x401002,
        block_serial=7,
        block_ea=0x401000,
    )
    manager._observation_context_for_rule = lambda *_args, **_kwargs: context
    manager._set_residual_admission = lambda *_args, **_kwargs: None
    monkeypatch.setattr(optinsn_adapter, "check_ins_mop_size_are_ok", lambda _x: True)
    blk = SimpleNamespace(
        mba=SimpleNamespace(maturity=ida_hexrays.MMAT_PREOPTIMIZED, entry_ea=0x401000),
        serial=7,
    )
    ins = SimpleNamespace(opcode=ida_hexrays.m_mov, ea=0x401002)

    assert manager.optimize(blk, ins) is False
    assert manager.optimize(blk, ins) is False
    status = dict(store.status_counts().group_counts)
    assert status[ResidualGroupState.OBSERVED] == 1
    assert rule.pending is None
    store.close()


def test_native_budget_receipt_and_interactive_extraction(monkeypatch, copy_of_idb):
    """Telemetry-only admission never loads Egglog; interactive extraction does."""

    del copy_of_idb
    telemetry = _native_handler(time_budget_ms=3)
    monkeypatch.setattr(
        telemetry,
        "_create_egglog_runtime",
        lambda: pytest.fail("telemetry-only route must not load Egglog"),
    )
    telemetry.begin_provider_outcome_capture()
    try:
        assert (
            telemetry._check_and_replace(_interactive_instruction(), blk=None)
            is None
        )
        telemetry_receipt = telemetry.last_extraction_receipt
        assert telemetry_receipt is not None
        assert telemetry_receipt.execution_path == "telemetry_only"
        assert telemetry_receipt.skip_reason.value == "time_budget"
        assert (
            telemetry.provider_outcomes()[-1].status
            is ProviderOutcomeStatus.OVER_BUDGET
        )
    finally:
        telemetry.end_provider_outcome_capture()

    interactive = _native_handler(time_budget_ms=1000)
    interactive.begin_provider_outcome_capture()
    try:
        assert (
            interactive._check_and_replace(_interactive_instruction(), blk=None)
            is not None
        )
        receipt = interactive.last_extraction_receipt
        assert receipt is not None
        assert receipt.execution_path == "fresh_saturation"
        assert receipt.selected_family == "xor"
        assert receipt.legacy_proof_verdict is True
        assert (
            interactive.provider_outcomes()[-1].status is ProviderOutcomeStatus.IMPROVED
        )
    finally:
        interactive.end_provider_outcome_capture()


def test_native_unavailable_runtime_keeps_a_runtime_receipt(copy_of_idb):
    """The bounded extractor reports an unavailable runtime, not a fake rewrite."""

    del copy_of_idb
    from d810.backends.mba.hexrays_island import lower_hexrays_island
    from d810.hexrays.ir.minsn_utils import minsn_to_ast

    instruction = _native_semantic_instruction()
    ast = minsn_to_ast(instruction)
    assert ast is not None
    lowering = lower_hexrays_island(ast, destination_size=4)
    assert lowering.raw_term is not None
    rules = compiled_rules_for_families(("xor",))
    result = extract_bounded_term(
        lowering.raw_term,
        rules,
        EgglogExtractionBudget(
            max_leaves=2,
            max_operator_nodes=16,
            max_degree=1,
            saturation_rounds=1,
            max_eclasses=128,
            max_enodes=256,
            max_rule_firings=32,
            time_budget_ms=1000,
        ),
        destination_size=4,
        profile=lowering.profile,
        catalogue=structural_catalogue_for_rules(()),
        egglog_runtime=None,
    )

    assert result.replacement_term is None
    assert result.receipt.skip_reason.value == "runtime_unavailable"
    assert result.receipt.execution_path == "fresh_saturation"


def test_cross_block_preparation_uses_a_live_native_block(copy_of_idb):
    """Cross-block preparation is exercised through the native host facade."""

    from d810.backends.mba.extension_host import native_mba_host_services
    import idaapi
    import idautils
    from tests.system.runtime.conftest import gen_microcode_at_maturity

    del copy_of_idb
    assert idaapi.init_hexrays_plugin()
    block = instruction = None
    for function_ea in idautils.Functions():
        mba = gen_microcode_at_maturity(function_ea, ida_hexrays.MMAT_GLBOPT2)
        if mba is None:
            continue
        for block_serial in range(mba.qty):
            candidate_block = mba.get_mblock(block_serial)
            if candidate_block is None or candidate_block.head is None:
                continue
            block = candidate_block
            instruction = candidate_block.head
            break
        if block is not None:
            break
    assert block is not None
    assert instruction is not None
    output = ida_hexrays.mop_t()
    output.make_reg(0, 4)
    candidate = _native_fixed_shift_case(
        ida_hexrays.m_or,
        count=7,
        root_or=True,
    )
    candidate.dst_mop = output
    host = native_mba_host_services()
    native_candidate = host.capture_ast(candidate, destination_size=4)
    prepared = host.prepare_cross_block(
        native_candidate,
        block=block,
        instruction=instruction,
        use_constants=True,
        use_def_use=True,
    )

    assert prepared is not None
    assert prepared.term is not None
    assert prepared.native_context is not None
    assert prepared.profile.width_bits == 32


class _MemoryRewriteCache:
    """Tiny cache seam retaining real native-produced rewrite records."""

    def __init__(self, rewrite=None):
        self.rewrite = rewrite

    def lookup(self, _bucket_key):
        if self.rewrite is None:
            return "miss", ()
        return "hit", (self.rewrite,)

    def store(self, rewrite):
        self.rewrite = rewrite


def test_native_replay_hit_stale_miss_and_outer_acceptance(copy_of_idb):
    """Fresh learning, replay validation, stale fallback, and final mutation state."""

    del copy_of_idb
    first = _native_handler(time_budget_ms=1000, learned_replay_enabled=True)
    cache = _MemoryRewriteCache()
    first._composite_cache = cache
    first_instruction = _interactive_instruction()
    from d810.hexrays.ir.minsn_utils import minsn_to_ast

    first_ast = minsn_to_ast(first_instruction)
    assert first_ast is not None
    _lowering, replacement_term = _native_candidate_terms(
        first_ast,
        destination_size=1,
    )

    first.begin_provider_outcome_capture()
    try:
        first_replacement = first._check_and_replace(first_instruction, blk=None)
        assert first_replacement is not None, first.last_extraction_receipt
        first_receipt = first.last_extraction_receipt
        assert first_receipt is not None
        assert first_receipt.execution_path == "fresh_saturation"
        pending = first._pending_composite_rewrite
        assert pending is not None
        first.record_mutation_accepted()
        assert first.provider_outcomes()[-1].status is ProviderOutcomeStatus.APPLIED
    finally:
        first.end_provider_outcome_capture()

    replay = _native_handler(time_budget_ms=1000, learned_replay_enabled=True)
    replay._composite_cache = cache
    replay.begin_provider_outcome_capture()
    try:
        assert replay._check_and_replace(
            _interactive_instruction(historical=True), blk=None
        )
        replay_receipt = replay.last_extraction_receipt
        assert replay_receipt is not None
        assert replay_receipt.execution_path == "learned_replay"
        assert replay_receipt.egraph_run_count == 0
        assert replay.provider_outcomes()[-1].status is ProviderOutcomeStatus.IMPROVED
        replay.record_mutation_accepted()
        assert replay.provider_outcomes()[-1].status is ProviderOutcomeStatus.APPLIED
    finally:
        replay.end_provider_outcome_capture()

    current = replay._current_replay_semantics()
    stale_semantics = replace(current, catalogue_digest="0" * 64)
    stale = EgglogCompositeRewrite.from_extraction(
        input_term=_lowering.raw_term or _lowering.term,
        output_term=replacement_term,
        derivation_trace=pending.derivation_trace,
        semantics=stale_semantics,
        egraph_run_count=pending.egraph_run_count,
    )
    fallback = _native_handler(time_budget_ms=1000, learned_replay_enabled=True)
    fallback._composite_cache = _MemoryRewriteCache(stale)
    fallback.begin_provider_outcome_capture()
    try:
        assert (
            fallback._check_and_replace(_interactive_instruction(), blk=None)
            is not None
        )
        fallback_receipt = fallback.last_extraction_receipt
        assert fallback_receipt is not None
        assert fallback_receipt.execution_path == "fresh_saturation"
        assert fallback_receipt.cache_status == "stale"
        assert fallback_receipt.replay_fallback_reason == "stale_template"
        assert fallback.provider_outcomes()[-1].status is ProviderOutcomeStatus.IMPROVED
        fallback.record_mutation_accepted()
        assert fallback.provider_outcomes()[-1].status is ProviderOutcomeStatus.APPLIED
    finally:
        fallback.end_provider_outcome_capture()
