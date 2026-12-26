"""Provider 候选来自完整 LiteLLM 目录，模板和实际接入范围分别表达。"""

from __future__ import annotations

import pytest

from app.runtime import model_metadata
from app.services.infrastructure.config import llm_catalog


@pytest.fixture
def catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_catalog, "local_model_catalog", lambda **_kwargs: {
        "sample_spec": {"litellm_provider": "文档示例，不是 Provider"},
        "fallback_generalizations": {},
        "known": {"litellm_provider": "openai", "mode": "chat"},
        "chatgpt/known": {"litellm_provider": "chatgpt", "mode": "responses"},
        "azure/known": {"litellm_provider": "azure", "mode": "chat"},
        "custom/response": {"litellm_provider": "new-provider", "mode": "responses"},
        "custom/embed": {"litellm_provider": "new-provider", "mode": "embedding"},
        "image": {"litellm_provider": "image-only", "mode": "image_generation"},
    })


def test_all_providers_remain_selectable_without_claiming_connection_support(catalog: None) -> None:
    providers = llm_catalog.list_catalog_providers().providers
    assert [item.provider for item in providers] == ["azure", "chatgpt", "image-only", "new-provider", "openai"]
    azure, codex, image, custom, openai = providers
    assert azure.default_endpoint is None and azure.protocol is None and not azure.upstream_discovery
    assert codex.default_endpoint == "https://chatgpt.com/backend-api/codex" and codex.protocol == "responses"
    assert codex.chat_model_count == 1 and not codex.upstream_discovery
    assert image.model_count == 1 and image.chat_model_count == 0
    assert custom.model_count == 2 and custom.chat_model_count == 1
    assert openai.default_endpoint == "https://api.openai.com/v1" and openai.protocol == "responses"
    assert openai.upstream_discovery


def test_voice_entries_use_canonical_provider_and_preserve_declared_endpoint_list(monkeypatch):
    entries = {
        "same": {"litellm_provider": "openai", "mode": "audio_transcription",
                 "supported_endpoints": ["/v1/audio/transcriptions"]},
        "azure/same": {"litellm_provider": "azure", "mode": "audio_transcription",
                       "supported_endpoints": ["/v1/realtime/transcription_sessions"]},
        "live-only": {"litellm_provider": "openai", "mode": "realtime", "supported_endpoints": ["/v1/realtime"]},
        "unknown": {"litellm_provider": "openai", "mode": "realtime"},
    }
    monkeypatch.setattr(llm_catalog, "local_model_catalog", lambda **_: entries)
    monkeypatch.setattr(model_metadata, "local_model_catalog", lambda **_: entries)
    models = {item.model: item.metadata for item in llm_catalog.list_catalog_models("openai").models}
    assert set(models) == {"same", "live-only", "unknown"}
    assert models["same"].supported_endpoints == ["/v1/audio/transcriptions"]
    assert models["same"].sources == {"mode": "litellm", "supported_endpoints": "litellm"}
    assert models["live-only"].supported_endpoints == ["/v1/realtime"]
    assert models["unknown"].supported_endpoints is None
    azure, = llm_catalog.list_catalog_models("azure").models
    assert azure.model == "same"
    assert azure.metadata.supported_endpoints == ["/v1/realtime/transcription_sessions"]
