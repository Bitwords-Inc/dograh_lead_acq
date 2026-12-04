from unittest.mock import patch

import pytest

from api.services.pipecat.service_factory import create_llm_service_from_provider


def _settings(model: str, provider: str = "openai"):
    with patch("api.services.pipecat.service_factory.OpenAILLMService") as mock_service:
        create_llm_service_from_provider(
            provider=provider, model=model, api_key="test-key"
        )
    return mock_service.call_args.kwargs["settings"]


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-2025-08-07",
        "gpt-5-mini-2025-08-07",
    ],
)
def test_first_gpt5_releases_send_minimal_effort(model):
    # These releases reject "none".
    assert _settings(model).extra == {
        "reasoning_effort": "minimal",
        "verbosity": "low",
    }


@pytest.mark.parametrize(
    "model",
    [
        "gpt-5.1",
        "gpt-5.4-mini",
        "gpt-5.5-2026-04-23",
        "gpt-5.6-terra",
    ],
)
def test_later_gpt5_releases_send_none_effort(model):
    # These reject "minimal", and accept function tools only with "none".
    assert _settings(model).extra == {
        "reasoning_effort": "none",
        "verbosity": "low",
    }


def test_provider_prefixed_gpt5_model_uses_its_base_name():
    assert _settings("openai/gpt-5-mini", provider="atlascloud").extra == {
        "reasoning_effort": "minimal",
        "verbosity": "low",
    }


def test_non_gpt5_model_sends_no_reasoning_effort():
    settings = _settings("gpt-4.1")

    assert "reasoning_effort" not in (settings.extra or {})
    assert settings.temperature == 0.1


@pytest.mark.parametrize(
    "model, effort",
    [
        ("gpt-6.2-sol", "low"),
        ("gpt-6.2-astra", "low"),
        ("gpt-6.1-sol", "low"),
        ("gpt-6-astra", "low"),
        ("gpt-5.4-pro", "medium"),
        ("gpt-5-pro", "high"),
    ],
)
def test_models_that_reject_none_use_the_responses_api(model, effort):
    # Their lowest effort is above "none"/"minimal", and Chat Completions takes
    # function tools (workflow transitions) only at those efforts.
    with (
        patch("api.services.pipecat.service_factory.OpenAILLMService") as chat,
        patch(
            "api.services.pipecat.service_factory.OpenAIResponsesLLMService"
        ) as responses,
    ):
        create_llm_service_from_provider(
            provider="openai", model=model, api_key="test-key"
        )
    chat.assert_not_called()
    settings = responses.Settings.call_args.kwargs
    assert settings["model"] == model
    assert settings["reasoning"].effort == effort


@pytest.mark.parametrize(
    "model", ["gpt-5", "gpt-5.4-mini", "gpt-6-luna", "gpt-6-sol", "gpt-7", "o3"]
)
def test_tool_capable_models_stay_on_chat_completions(model):
    with (
        patch("api.services.pipecat.service_factory.OpenAILLMService") as chat,
        patch(
            "api.services.pipecat.service_factory.OpenAIResponsesLLMService"
        ) as responses,
    ):
        create_llm_service_from_provider(
            provider="openai", model=model, api_key="test-key"
        )
    responses.assert_not_called()
    chat.assert_called_once()


def test_responses_service_builds_without_network():
    from api.services.pipecat.service_factory import OpenAIResponsesLLMService

    service = create_llm_service_from_provider(
        provider="openai", model="gpt-6.2-sol", api_key="test-key"
    )
    assert isinstance(service, OpenAIResponsesLLMService)
    assert service._settings.reasoning.effort == "low"


def test_atlascloud_reasoning_models_stay_on_chat_completions():
    # Only OpenAI itself serves the Responses API.
    assert _settings("openai/gpt-6.2-sol", provider="atlascloud").extra == {
        "reasoning_effort": "low",
        "verbosity": "low",
    }
