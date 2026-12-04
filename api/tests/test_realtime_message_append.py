import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import LLMContextFrame, LLMMessagesAppendFrame, StartFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.openai.realtime import events
from pipecat.utils.enums import EndTaskReason

from api.services.pipecat.realtime.openai_realtime import (
    DograhOpenAIRealtimeLLMService,
)
from api.services.workflow import pipecat_engine_callbacks
from api.services.workflow.pipecat_engine_callbacks import handle_user_idle


@pytest.mark.asyncio
async def test_openai_realtime_messages_append_frame_sends_conversation_item():
    service = DograhOpenAIRealtimeLLMService(api_key="test")
    service._api_session_ready = True
    service.send_client_event = AsyncMock()
    service._send_manual_response_create = AsyncMock()

    await service._handle_messages_append(
        LLMMessagesAppendFrame(
            [{"role": "user", "content": "Are you still there?"}],
            run_llm=True,
        )
    )

    service.send_client_event.assert_awaited_once()
    event = service.send_client_event.await_args.args[0]
    assert isinstance(event, events.ConversationItemCreateEvent)
    assert event.item.role == "user"
    assert event.item.type == "message"
    assert event.item.content == [
        events.ItemContent(type="input_text", text="Are you still there?")
    ]
    service._send_manual_response_create.assert_awaited_once()


@pytest.mark.asyncio
async def test_user_idle_handler_uses_realtime_append_path():
    engine = SimpleNamespace(
        llm=SimpleNamespace(),
        _is_realtime=True,
        end_call_with_reason=AsyncMock(),
    )
    aggregator = SimpleNamespace(push_frame=AsyncMock())
    await handle_user_idle(engine, aggregator, 0, after_greeting=True)

    aggregator.push_frame.assert_awaited_once()
    frame = aggregator.push_frame.await_args.args[0]
    assert isinstance(frame, LLMMessagesAppendFrame)
    assert frame.run_llm is True
    assert "Hello, can you hear me?" in frame.messages[0]["content"]
    engine.end_call_with_reason.assert_not_awaited()

    aggregator.push_frame.reset_mock()
    await handle_user_idle(engine, aggregator, 1, after_greeting=False)
    aggregator.push_frame.assert_awaited_once()
    goodbye_frame = aggregator.push_frame.await_args.args[0]
    assert "disconnecting the call now" in goodbye_frame.messages[0]["content"]
    engine.end_call_with_reason.assert_awaited_once_with(
        EndTaskReason.USER_IDLE_MAX_DURATION_EXCEEDED.value
    )


@pytest.mark.asyncio
async def test_user_idle_handler_cascade_queues_into_user_aggregator():
    context = LLMContext([{"role": "system", "content": "You are helpful."}])
    user_aggregator, _ = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(user_idle_timeout=0),
        realtime_service_mode=False,
    )
    pushed: list[object] = []
    started = asyncio.Event()

    def capture_push(_processor, frame):
        pushed.append(frame)
        if isinstance(frame, StartFrame):
            started.set()

    user_aggregator.add_event_handler("on_after_push_frame", capture_push)
    task = PipelineTask(
        Pipeline([user_aggregator]), enable_rtvi=False, idle_timeout_secs=None
    )
    runner = PipelineRunner(handle_sigint=False)
    run_task = asyncio.create_task(runner.run(task))
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        engine = SimpleNamespace(
            _is_realtime=False,
            end_call_with_reason=AsyncMock(),
        )

        await handle_user_idle(engine, user_aggregator, 1, after_greeting=False)
        async with asyncio.timeout(2.0):
            while not any(isinstance(frame, LLMContextFrame) for frame in pushed):
                await asyncio.sleep(0.01)

        assert any(
            m.get("role") == "user"
            and "disconnecting the call now" in m.get("content", "")
            for m in context.messages
        )
        assert any(isinstance(frame, LLMContextFrame) for frame in pushed)
        engine.end_call_with_reason.assert_awaited_once_with(
            EndTaskReason.USER_IDLE_MAX_DURATION_EXCEEDED.value
        )
    finally:
        await task.cancel()
        await asyncio.wait_for(run_task, timeout=2.0)


@pytest.mark.asyncio
async def test_user_idle_handler_waits_for_goodbye_playback_then_ends_call():
    finished = asyncio.Event()

    class FakeSpeech:
        async def wait(self):
            await finished.wait()

    playback = SimpleNamespace(expect_response=lambda **_kwargs: FakeSpeech())
    engine = SimpleNamespace(
        _is_realtime=False,
        speech_playback=playback,
        active_agent=SimpleNamespace(llm=SimpleNamespace()),
        end_call_with_reason=AsyncMock(),
    )
    aggregator = SimpleNamespace(queue_frame=AsyncMock())

    task = asyncio.create_task(
        handle_user_idle(engine, aggregator, 1, after_greeting=False)
    )
    await asyncio.sleep(0.05)
    aggregator.queue_frame.assert_awaited_once()
    assert aggregator.queue_frame.await_args.args[1] == FrameDirection.DOWNSTREAM
    engine.end_call_with_reason.assert_not_awaited()

    finished.set()
    await asyncio.wait_for(task, timeout=1.0)
    engine.end_call_with_reason.assert_awaited_once_with(
        EndTaskReason.USER_IDLE_MAX_DURATION_EXCEEDED.value
    )


@pytest.mark.asyncio
async def test_user_idle_handler_ends_call_when_goodbye_playback_cap_expires(
    monkeypatch,
):
    monkeypatch.setattr(pipecat_engine_callbacks, "GOODBYE_PLAYBACK_CAP_SECS", 0.05)
    never = asyncio.Event()

    class StalledSpeech:
        async def wait(self):
            await never.wait()

    playback = SimpleNamespace(expect_response=lambda **_kwargs: StalledSpeech())
    engine = SimpleNamespace(
        _is_realtime=False,
        speech_playback=playback,
        active_agent=SimpleNamespace(llm=SimpleNamespace()),
        end_call_with_reason=AsyncMock(),
    )
    aggregator = SimpleNamespace(queue_frame=AsyncMock())

    await asyncio.wait_for(
        handle_user_idle(engine, aggregator, 1, after_greeting=False), timeout=1.0
    )
    engine.end_call_with_reason.assert_awaited_once_with(
        EndTaskReason.USER_IDLE_MAX_DURATION_EXCEEDED.value
    )
