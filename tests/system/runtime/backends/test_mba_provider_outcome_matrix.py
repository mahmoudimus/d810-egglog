"""Egglog provider outcome matrix cases owned by the optional extension."""

from __future__ import annotations

from uuid import uuid4

from d810.mba.egraph_contracts import EgraphExtractionReceipt, EgraphSkipReason
from d810.mba.provider_outcome import MbaProviderOutcome, ProviderOutcomeStatus
from d810.mba.provider_routing import MbaProviderKind
from d810.mba.semantic_canonicalization import canonicalize_mba_term
from d810.mba.typed_term import TypedBvTerm, term_fingerprint
from d810.mba.extension_api import PendingMbaProviderObservation
from d810_egglog.rules.egglog_optimizer import EgglogOptimizer


def _pending() -> PendingMbaProviderObservation:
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


def test_egglog_attempt_matrix_retains_one_final_row_per_skip_or_proof_result() -> None:
    handler = EgglogOptimizer()
    handler.begin_provider_outcome_capture()
    receipts = (
        EgraphExtractionReceipt(skip_reason=EgraphSkipReason.RUNTIME_UNAVAILABLE),
        EgraphExtractionReceipt(skip_reason=EgraphSkipReason.TIME_BUDGET),
        EgraphExtractionReceipt(skip_reason=EgraphSkipReason.PROOF_FAILED),
        EgraphExtractionReceipt(input_cost=(4, 7), extracted_cost=(4, 7)),
    )

    for receipt in receipts:
        handler._begin_provider_attempt()
        handler._record_extraction_receipt(receipt)

    assert [outcome.status for outcome in handler.provider_outcomes()] == [
        ProviderOutcomeStatus.UNAVAILABLE,
        ProviderOutcomeStatus.OVER_BUDGET,
        ProviderOutcomeStatus.PROOF_FAILED,
        ProviderOutcomeStatus.UNCHANGED,
    ]

    handler._begin_provider_attempt()
    handler._record_extraction_receipt(
        EgraphExtractionReceipt(input_cost=(4, 7), extracted_cost=(2, 3))
    )
    handler._record_extraction_receipt(
        EgraphExtractionReceipt(skip_reason=EgraphSkipReason.PROOF_FAILED)
    )
    assert len(handler.provider_outcomes()) == 5
    assert handler.provider_outcomes()[-1].status is ProviderOutcomeStatus.PROOF_FAILED


def test_egglog_candidate_is_only_applied_after_outer_mutation_acceptance() -> None:
    handler = EgglogOptimizer()
    handler.begin_provider_outcome_capture()
    handler._begin_provider_attempt()
    handler._record_extraction_receipt(
        EgraphExtractionReceipt(input_cost=(4, 7), extracted_cost=(2, 3))
    )

    assert handler.provider_outcomes()[-1].status is ProviderOutcomeStatus.IMPROVED

    handler.record_mutation_accepted()

    assert handler.provider_outcomes()[-1].status is ProviderOutcomeStatus.APPLIED


def test_pending_observation_is_updated_in_place_and_destructively_drained() -> None:
    handler = EgglogOptimizer()
    pending = _pending()
    handler._pending_provider_observation = pending
    handler._begin_provider_attempt()
    handler._pending_provider_observation = pending
    handler._record_extraction_receipt(
        EgraphExtractionReceipt(input_cost=(2, 3), extracted_cost=(1, 1))
    )

    updated = handler.pending_provider_observation()
    assert updated is not None
    assert updated.attempt_uuid == pending.attempt_uuid
    assert updated.raw_term == pending.raw_term
    assert updated.canonical_term == pending.canonical_term
    assert updated.outcome.status is ProviderOutcomeStatus.IMPROVED
    assert updated.replacement_cost == (1, 1)
    assert handler.pending_provider_observation() is None


def test_outer_rejection_keeps_improved_pending_outcome_and_reason() -> None:
    handler = EgglogOptimizer()
    pending = _pending()
    handler._pending_provider_observation = pending
    handler._begin_provider_attempt()
    handler._pending_provider_observation = pending
    handler._record_extraction_receipt(
        EgraphExtractionReceipt(input_cost=(2, 3), extracted_cost=(1, 1))
    )
    handler.record_mutation_rejected("rewrite_cycle")

    rejected = handler.pending_provider_observation()
    assert rejected is not None
    assert rejected.outcome.status is ProviderOutcomeStatus.IMPROVED
    assert rejected.outcome.refusal_reason == "rewrite_cycle"
