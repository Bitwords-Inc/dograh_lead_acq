"""How a lead's Dograh call records become its pipeline result, and when a
number is blocked from ever being dialed again."""

from datetime import UTC, datetime
from types import SimpleNamespace

from api.services.lead_pipeline.outcome import (
    OutcomeRules,
    derive_call_fields,
    legacy_row_blocks_number,
)
from api.services.lead_pipeline.settings import (
    DEFAULT_NOT_REACHED,
    DEFAULT_TRANSFER_DISPOSITIONS,
)

RULES = OutcomeRules(
    frozenset(DEFAULT_NOT_REACHED), frozenset(DEFAULT_TRANSFER_DISPOSITIONS)
)
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def queued(id_, state="processed", retry=0):
    return SimpleNamespace(id=id_, state=state, retry_count=retry)


def run(id_, *, done=True, outcome="accepted", gathered=None, usage=None):
    return SimpleNamespace(
        id=id_,
        is_completed=done,
        state="completed" if done else "running",
        logs={"campaign_dispatch": {"outcome": outcome}},
        gathered_context=gathered or {},
        usage_info=usage or {},
        cost_info={},
        created_at=T0,
    )


def test_answered_call_is_called_and_blocks_number():
    f = derive_call_fields(
        [queued(1)],
        [
            run(
                10,
                gathered={"call_disposition": "user_qualified", "call_tags": ["x"]},
                usage={"call_duration_seconds": 67},
            )
        ],
        RULES,
    )
    assert f["stage"] == "call_finished" and f["call_status"] == "called"
    assert f["blocks_redial"] is True and f["call_duration_s"] == 67.0
    assert f["workflow_run_id"] == 10 and f["call_attempts"] == 1


def test_no_answer_is_call_failed_and_does_not_block():
    f = derive_call_fields(
        [queued(1)], [run(10, gathered={"call_disposition": "no-answer"})], RULES
    )
    assert f["call_status"] == "call_failed" and f["blocks_redial"] is False


def test_custom_mapped_label_cannot_hide_a_no_answer():
    f = derive_call_fields(
        [queued(1)],
        [
            run(
                10,
                gathered={
                    "call_disposition": "voicemail_detected",
                    "mapped_call_disposition": "Left Voicemail (custom)",
                },
            )
        ],
        RULES,
    )
    assert f["call_status"] == "call_failed"


def test_transferred_call_is_always_called():
    f = derive_call_fields(
        [queued(1)],
        [run(10, gathered={"call_disposition": "transfer_call"})],
        RULES,
    )
    assert (
        f["call_transferred"] is True
        and f["call_status"] == "called"
        and f["blocks_redial"]
    )
    failed = derive_call_fields(
        [queued(1)], [run(10, gathered={"call_disposition": "transfer_failed"})], RULES
    )
    assert failed["call_transferred"] is False


def test_pending_retry_keeps_lead_calling():
    f = derive_call_fields(
        [queued(1), queued(2, state="queued", retry=1)],
        [run(10, gathered={"call_disposition": "busy"})],
        RULES,
    )
    assert (
        f["stage"] == "calling" and f["is_final"] is False and f["queued_run_id"] == 2
    )


def test_call_still_on_the_line_keeps_lead_calling():
    f = derive_call_fields([queued(1)], [run(10, done=False)], RULES)
    assert f["stage"] == "calling" and f["status"] == "dialing"


def test_never_dialed_run_is_failed_without_attempt():
    f = derive_call_fields(
        [queued(1, state="failed")],
        [run(10, outcome="not_started", gathered={"error": "Quota exceeded"})],
        RULES,
    )
    assert f["call_status"] == "call_failed" and f["call_attempts"] == 0
    assert f["status_detail"] == "Quota exceeded" and f["blocks_redial"] is False


def test_uncertain_dispatch_with_no_result_blocks_number():
    f = derive_call_fields(
        [queued(1, state="failed")], [run(10, outcome="uncertain")], RULES
    )
    assert f["call_status"] == "call_timeout" and f["blocks_redial"] is True


def test_failed_dispatch_is_call_failed_and_does_not_block():
    f = derive_call_fields(
        [queued(1, state="failed")],
        [run(10, outcome="failed", gathered={"error": "Provider 400"})],
        RULES,
    )
    assert f["call_status"] == "call_failed" and f["call_disposition"] == "failed"
    assert f["call_attempts"] == 1 and f["blocks_redial"] is False
    assert f["status_detail"] == "Provider 400"


def test_retry_attempts_are_counted_and_latest_wins():
    f = derive_call_fields(
        [queued(1), queued(2, retry=1)],
        [
            run(10, gathered={"call_disposition": "busy"}),
            run(11, gathered={"call_disposition": "user_qualified"}),
        ],
        RULES,
    )
    assert (
        f["call_attempts"] == 2
        and f["workflow_run_id"] == 11
        and f["call_status"] == "called"
    )


def test_legacy_rows_follow_dograh_caller_rule():
    nr = DEFAULT_NOT_REACHED
    assert legacy_row_blocks_number("+15125550101", "called", None, None, nr)
    assert legacy_row_blocks_number("+15125550101", "call_timeout", None, None, nr)
    assert legacy_row_blocks_number("+15125550101", None, "2435", None, nr)
    assert not legacy_row_blocks_number(
        "+15125550101", "call_failed", "2435", "no-answer", nr
    )
    assert not legacy_row_blocks_number("", "called", "2435", None, nr)
    assert not legacy_row_blocks_number(
        "+15125550101", "not_interested", None, None, nr
    )
