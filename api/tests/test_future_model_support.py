"""Newer models must work without a code change (Lead Pipeline follow-up).

Providers release models faster than Dograh's model lists are updated. These
tests pin the two places that used to reject or break on an unlisted model:
the model picker (closed dropdown) and OpenAI reasoning-model handling
(temperature sent to a model that rejects it).
"""

import pytest

from api.services.configuration.registry import REGISTRY
from api.services.configuration.temperature import (
    is_openai_reasoning_model,
    resolve_temperature,
)
from api.services.pipecat.service_factory import _openai_reasoning_extra


def _model_fields():
    for service_type, providers in REGISTRY.items():
        for provider, cls in providers.items():
            props = cls.model_json_schema(mode="validation").get("properties", {})
            for name, prop in props.items():
                if name == "model" or name.endswith("_model"):
                    yield service_type, provider, name, prop


def test_every_model_field_accepts_a_model_newer_than_the_list():
    closed = [
        (st.name, str(p), name)
        for st, p, name, prop in _model_fields()
        if "enum" not in prop and not prop.get("allow_custom_input")
    ]
    assert closed == [], f"Model fields the UI would show as a closed list: {closed}"


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5",
        "gpt-5.5",
        "gpt-5.5-mini",
        "gpt-6",
        "gpt-6-mini",
        "gpt-10",
        "o3",
        "o4-mini",
        "o5",
        "o5-pro",
        "openai/gpt-6",
    ],
)
def test_reasoning_models_are_recognised_by_family(model):
    assert is_openai_reasoning_model(model)
    assert resolve_temperature("openai", model.split("/")[-1], 0.7) is None


@pytest.mark.parametrize(
    "model",
    ["gpt-4.1", "gpt-4.1-mini", "gpt-4o", "omni-moderation-latest", "ollama-llama3"],
)
def test_chat_models_keep_their_temperature(model):
    assert not is_openai_reasoning_model(model)
    assert resolve_temperature("openai", model, 0.7) == 0.7


def test_reasoning_request_fields_fit_each_family():
    from pipecat.services.openai.responses.llm import _THINKING_DEFAULTS

    from api.services.pipecat.service_factory import _gpt5_reasoning_effort

    for model, expected in _THINKING_DEFAULTS.items():
        assert _gpt5_reasoning_effort(model) == expected
    assert _openai_reasoning_extra("gpt-5") == {
        "reasoning_effort": "minimal",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("gpt-6.2-sol") == {
        "reasoning_effort": "low",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("gpt-6.2-astra") == {
        "reasoning_effort": "low",
        "verbosity": "low",
    }
    # Unknown future models send "none": on Chat Completions newer releases take
    # function tools only at "none", and omitting it can default to an effort
    # that rejects the tools workflow transitions are made of.
    assert _openai_reasoning_extra("gpt-6") == {
        "reasoning_effort": "none",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("gpt-7") == {
        "reasoning_effort": "none",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("gpt-6.3-pro") == {
        "reasoning_effort": "medium",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("gpt-5-pro-2026-01-01") == {
        "reasoning_effort": "high",
        "verbosity": "low",
    }
    assert _openai_reasoning_extra("o5-mini") == {"reasoning_effort": "low"}


def test_openai_reasoning_detection_normalizes_case_prefix_tags_and_chat():
    from api.services.configuration.temperature import (
        is_azure_openrouter_reasoning_model,
    )

    assert not is_openai_reasoning_model("gpt-5-chat-latest")
    assert not is_openai_reasoning_model("openai/gpt-5-chat-latest:nitro")
    assert not is_azure_openrouter_reasoning_model("gpt-5-chat-latest")
    assert is_openai_reasoning_model("GPT-5")
    assert is_openai_reasoning_model("openai/gpt-5:nitro")
    assert is_azure_openrouter_reasoning_model("GPT-5")
    assert is_azure_openrouter_reasoning_model("openai/gpt-5:nitro")
    assert resolve_temperature("openai", "gpt-5-chat-latest", 0.7) == 0.7
    assert resolve_temperature("openai", "GPT-5", 0.7) is None
    assert resolve_temperature("openrouter", "openai/gpt-5:nitro", 0.7) is None


def test_openai_reasoning_model_moves_max_tokens_to_max_completion_tokens():
    from pipecat.services.openai.base_llm import OpenAILLMSettings

    from api.services.pipecat.service_factory import OpenAILLMService

    reasoning = OpenAILLMService(
        api_key="test-key",
        settings=OpenAILLMSettings(model="gpt-5", max_tokens=2048),
    )
    reasoning_params = reasoning.build_chat_completion_params({"messages": []})
    assert "max_tokens" not in reasoning_params
    assert reasoning_params["max_completion_tokens"] == 2048

    chat = OpenAILLMService(
        api_key="test-key",
        settings=OpenAILLMSettings(model="gpt-4.1", max_tokens=2048),
    )
    chat_params = chat.build_chat_completion_params({"messages": []})
    assert chat_params["max_tokens"] == 2048


async def test_minimax_run_inference_strips_leading_think_block(monkeypatch):
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.services.minimax.llm import MiniMaxLLMService as BaseMiniMaxLLMService

    from api.services.pipecat.service_factory import MiniMaxLLMService

    service = MiniMaxLLMService(api_key="test-key")

    async def fake_super(*_args, **_kwargs):
        return "  <think>internal reasoning</think>\n  Final answer  "

    monkeypatch.setattr(BaseMiniMaxLLMService, "run_inference", fake_super)
    assert await service.run_inference(LLMContext()) == "Final answer"

    async def fake_none(*_args, **_kwargs):
        return None

    monkeypatch.setattr(BaseMiniMaxLLMService, "run_inference", fake_none)
    assert await service.run_inference(LLMContext()) is None


def test_openai_live_model_matching_and_backend_reasoning():
    from types import SimpleNamespace

    from api.services.configuration.registry import OpenAIRealtimeLLMConfiguration
    from api.services.configuration.temperature import is_openai_live_model
    from api.services.pipecat.realtime.openai_live import DograhOpenAILiveLLMService
    from api.services.pipecat.service_factory import create_realtime_llm_service

    assert is_openai_live_model("gpt-live-1")
    assert is_openai_live_model("gpt-live-1.1")
    assert is_openai_live_model("gpt-live-1.5")
    assert is_openai_live_model("GPT-LIVE-2")
    assert not is_openai_live_model("gpt-realtime-2.1")

    for model in ("gpt-live-1", "gpt-live-1.1", "GPT-LIVE-2"):
        cfg = OpenAIRealtimeLLMConfiguration(
            api_key="test-key",
            model=model,
            backend_model="gpt-5.4-mini",
        )
        assert cfg.voice == "marin"
        service = create_realtime_llm_service(
            SimpleNamespace(realtime=cfg),
            SimpleNamespace(
                transport_in_sample_rate=16000, transport_out_sample_rate=24000
            ),
        )
        assert isinstance(service, DograhOpenAILiveLLMService)
        assert service._delegation.settings.reasoning is not None
        assert service._delegation.settings.reasoning.effort == "none"


def test_realtime_reasoning_gate_and_gemini_live_version_check():
    from pipecat.services.openai.realtime import events

    from api.services.pipecat.realtime.gemini_live import DograhGeminiLiveLLMService
    from api.services.pipecat.realtime.openai_realtime import (
        DograhOpenAIRealtimeLLMService,
    )

    rt = DograhOpenAIRealtimeLLMService(api_key="test-key")
    reasoning = events.Reasoning(effort="low")
    for supported in (
        "gpt-realtime-2.1",
        "gpt-realtime-3",
        "openai/gpt-realtime-3:tag",
    ):
        props = events.SessionProperties(model=supported, reasoning=reasoning)
        assert rt._strip_unsupported_reasoning(props).reasoning is reasoning
    legacy_props = events.SessionProperties(
        model="gpt-realtime-1.5", reasoning=reasoning
    )
    assert rt._strip_unsupported_reasoning(legacy_props).reasoning is None

    for model, expected in (
        ("gemini-3.8-live", True),
        ("gemini-4-live", True),
        ("gemini-2.5-flash", False),
    ):
        svc = DograhGeminiLiveLLMService(
            api_key="test-key",
            settings=DograhGeminiLiveLLMService.Settings(model=model),
        )
        assert svc._is_gemini_3 is expected


async def test_azure_embedding_requests_1536_dimensions():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.services.gen_ai.embedding.azure_openai_service import (
        AzureOpenAIEmbeddingService,
    )

    large = AzureOpenAIEmbeddingService(
        db_client=SimpleNamespace(),
        api_key="test-key",
        endpoint="https://example.openai.azure.com",
        model_id="text-embedding-3-large",
    )
    large.client = SimpleNamespace(
        embeddings=SimpleNamespace(
            create=AsyncMock(
                return_value=SimpleNamespace(
                    data=[SimpleNamespace(embedding=[0.0] * 1536)]
                )
            )
        )
    )
    await large.embed_texts(["hello"])
    assert large.client.embeddings.create.await_args.kwargs["dimensions"] == 1536

    small = AzureOpenAIEmbeddingService(
        db_client=SimpleNamespace(),
        api_key="test-key",
        endpoint="https://example.openai.azure.com",
        model_id="text-embedding-3-small",
    )
    small.client = SimpleNamespace(
        embeddings=SimpleNamespace(
            create=AsyncMock(
                return_value=SimpleNamespace(
                    data=[SimpleNamespace(embedding=[0.0] * 1536)]
                )
            )
        )
    )
    await small.embed_texts(["hello"])
    assert "dimensions" not in small.client.embeddings.create.await_args.kwargs


async def test_qa_own_llm_without_real_model_returns_none():
    from types import SimpleNamespace

    from api.services.workflow.qa.llm_config import create_qa_llm_service

    for bad_model in ("", "default", None):
        qa = SimpleNamespace(
            qa_use_workflow_llm=False,
            qa_provider="openai",
            qa_endpoint=None,
            qa_model=bad_model,
            qa_api_key="k",
        )
        assert await create_qa_llm_service(qa, None) is None


def test_catalog_defaults_validate_and_new_models_build():
    from api.services.configuration.registry import (
        OPENAI_MODELS,
        ServiceType,
    )
    from api.services.pipecat.service_factory import create_llm_service_from_provider

    for _st, providers in REGISTRY.items():
        for _provider, cls in providers.items():
            cfg = cls(
                api_key="test-key",
                project_id="test-project",
                endpoint="https://test.openai.azure.com",
                aws_access_key="test-access-key",
                aws_secret_key="test-secret-key",
                region="eastus",
                group_id="test-group",
            )
            assert cfg.model is not None or not hasattr(cfg, "model")

    for model in OPENAI_MODELS:
        svc = create_llm_service_from_provider("openai", model, "test-key")
        assert svc._settings.model == model

    g_svc = create_llm_service_from_provider("google", "gemini-3.8-flash", "test-key")
    assert g_svc._settings.model == "gemini-3.8-flash"
    # The default stays a Chat Completions model that calls tools at any
    # setting; newer models are offered in the list and routed by the factory.
    assert REGISTRY[ServiceType.LLM]["openai"](api_key="test-key").model == "gpt-4.1"


@pytest.mark.parametrize(
    "provider, model",
    [
        ("google", "gemini-3.6-flash"),
        ("google", "gemini-3.8-flash"),
        ("google", "gemini-4-flash"),
        ("google_vertex", "gemini-4.5-pro"),
        ("openrouter", "anthropic/claude-opus-4.7"),
        ("openrouter", "anthropic/claude-sonnet-5"),
        ("aws_bedrock", "anthropic.claude-opus-10"),
        ("dograh", "gpt-6"),
        ("hopper", "gpt-5.5"),
    ],
)
def test_future_models_omit_unsupported_temperature(provider, model):
    assert resolve_temperature(provider, model, 0.7) is None


def test_gemini_thinking_level_support_by_version():
    from api.services.lead_pipeline.decision_maker import _supports_thinking_level

    assert not _supports_thinking_level("gemini-2.5-flash")
    assert _supports_thinking_level("gemini-3.5-flash")
    assert _supports_thinking_level("gemini-3.8-flash")
    assert _supports_thinking_level("gemini-4-pro")
