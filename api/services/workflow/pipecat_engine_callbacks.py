"""Callback factory helpers for :pyclass:`~api.services.workflow.pipecat_engine.PipecatEngine`.

Each helper takes a :class:`PipecatEngine` instance and returns an async
callback function suitable for passing to the various pipeline processors.
Separating these helpers into their own module keeps
``pipecat_engine.py`` focused on high-level engine orchestration logic while
encapsulating the callback implementations here for easier maintenance and
unit-testing.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

from loguru import logger
from pipecat.frames.frames import (
    LLMMessagesAppendFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.utils.enums import EndTaskReason

if TYPE_CHECKING:
    from api.services.workflow.pipecat_engine import PipecatEngine


# ---------------------------------------------------------------------------
# User-idle handling
# ---------------------------------------------------------------------------

GOODBYE_PLAYBACK_CAP_SECS = 8.0


async def handle_user_idle(
    engine: "PipecatEngine",
    aggregator,
    attempt: int,
    *,
    after_greeting: bool = False,
) -> None:
    """Execute the monitor's idle decision; timing and retry state live there."""
    logger.info(
        f"Handling user_idle, attempt: {attempt}, after_greeting: {after_greeting}"
    )
    if after_greeting:
        content = (
            "The user has not responded yet after the greeting. Briefly ask "
            "'Hello, can you hear me?' in the language that the call is in."
        )
    else:
        content = (
            "The user has been quiet. We will be disconnecting the call now. "
            "Wish them a good day in the language that the user has been speaking so far."
        )

    frame = LLMMessagesAppendFrame([{"role": "user", "content": content}], run_llm=True)
    is_realtime = bool(getattr(engine, "_is_realtime", False))

    goodbye_speech = None
    if not after_greeting:
        speech_playback = getattr(engine, "speech_playback", None)
        active_agent = getattr(engine, "active_agent", None)
        llm_source = (
            getattr(active_agent, "llm", None) if active_agent is not None else None
        )
        if speech_playback is not None and llm_source is not None:
            try:
                goodbye_speech = speech_playback.expect_response(
                    source=llm_source, timeout=GOODBYE_PLAYBACK_CAP_SECS
                )
            except RuntimeError:
                logger.warning(
                    "Could not track idle goodbye speech; a response is already pending"
                )

    if is_realtime:
        await aggregator.push_frame(frame)
    else:
        # In cascade mode, queue into the user aggregator so its own
        # _handle_llm_messages_append adds the message and pushes LLMContextFrame
        # downstream to the active agent.
        await aggregator.queue_frame(frame, FrameDirection.DOWNSTREAM)

    if not after_greeting:
        if goodbye_speech is not None:
            try:
                await asyncio.wait_for(
                    goodbye_speech.wait(), timeout=GOODBYE_PLAYBACK_CAP_SECS
                )
            except asyncio.TimeoutError:
                logger.warning("Idle goodbye speech playback timed out; ending call")
        await engine.end_call_with_reason(
            EndTaskReason.USER_IDLE_MAX_DURATION_EXCEEDED.value
        )


# ---------------------------------------------------------------------------
# Max-duration handling
# ---------------------------------------------------------------------------


def create_max_duration_callback(engine: "PipecatEngine"):
    """Return a callback that cancels the task when the hard call limit is exceeded."""

    async def handle_max_duration():
        logger.info("Max call duration exceeded. Terminating call")
        await engine.end_call_with_reason(
            EndTaskReason.CALL_DURATION_EXCEEDED.value,
            abort_immediately=True,
        )

    return handle_max_duration


# ---------------------------------------------------------------------------
# Generation-started handling
# ---------------------------------------------------------------------------


def create_generation_started_callback(
    engine: "PipecatEngine", *, visit_id: str | None = None
):
    """Return a callback that resets flags at the start of each LLM generation.

    Args:
        engine: The call's engine.
        visit_id: The agent visit whose generation stage fires this. A
            generation starting in an agent that has already handed the call
            over is ignored, so it cannot clear the reference text the new
            agent is mid-way through building.
    """

    async def handle_generation_started():
        if not engine.owns_generation(visit_id):
            logger.debug(f"Ignoring generation start from retired visit {visit_id}")
            return
        logger.debug("LLM generation started in callback processor")
        # Clear reference text from previous generation
        engine._current_llm_generation_reference_text = ""

    return handle_generation_started


def create_aggregation_correction_callback(engine: "PipecatEngine"):
    """Create a callback that uses engine's reference text to correct corrupted aggregation."""

    def correct_corrupted_aggregation(ref: str, corrupted: str) -> str:
        """Correct corrupted text by aligning it with reference text.

        This is a pure function that doesn't depend on engine instance.
        """
        # 1) Safety check: if ref (minus spaces) is shorter than corrupted, bail out
        # also if corrupted is less than 10 characters, lets also return that since most likely
        # Elevenlabs returned the right alignment
        alnum_corr = "".join(ch for ch in corrupted if ch.isalnum())
        alnum_ref = "".join(ch for ch in ref if ch.isalnum())

        if corrupted in ref or len(alnum_ref) < len(alnum_corr) or len(alnum_corr) < 10:
            return corrupted

        logger.debug(
            f"In correct_corrupted_aggregation: ref: {ref} corrupted: {corrupted}"
        )

        # 2) Find where in `ref` we should start aligning.
        #    We take the first N (N=10) characters of `corrupted`
        #    and look for all their occurrences in `ref`.
        #    We pick the *last* one
        prefix = corrupted[:10]

        # find all start‐indices of that prefix in ref
        starts = [m.start() for m in re.finditer(re.escape(prefix), ref)]
        start_idx = starts[-1] if starts else 0

        # 3) Now run the same two‑pointer scan from start_idx
        i, j = start_idx, 0
        out_chars = []
        while i < len(ref) and j < len(corrupted):
            r_ch, c_ch = ref[i], corrupted[j]
            if r_ch == c_ch:
                out_chars.append(r_ch)
                i += 1
                j += 1

            elif c_ch == " ":
                # extra space in corrupted → skip it
                j += 1

            elif r_ch == " " or r_ch in ".,;:!?":
                # missing structural char in corrupted → emit from ref
                out_chars.append(r_ch)
                i += 1

            else:
                # letter mismatch → best‑effort copy from ref
                out_chars.append(r_ch)
                i += 1
                j += 1

        # 4) A final check - the final created output should be exactly
        # as corrupted sentence sans whitespace.
        alnum_out = "".join([ch for ch in out_chars if ch.isalnum()])
        if alnum_out != alnum_corr:
            return corrupted

        # 5) Join and return exactly what we built
        return "".join(out_chars)

    def correct_aggregation(corrupted: str) -> str:
        reference = engine._current_llm_generation_reference_text

        if not reference:
            return corrupted

        # Apply the correction algorithm
        corrected = correct_corrupted_aggregation(reference, corrupted)
        return corrected

    return correct_aggregation
