"""回放和中断测试共用真实模型工厂，确保未知模型同样启用原生流式传输。"""

from typing import Literal

from app.agents.sealed_assembly_dispatch import ProviderInvocationPurpose
from app.runtime.network_proxy import ProxyRoutes
from app.runtime.provider_model import build_model_from_provider


def replay_provider(
    protocol: Literal["chat", "responses"], endpoint: str = "https://provider.invalid/v1",
    *, invocation_purpose: ProviderInvocationPurpose = "agent",
):
    responses = protocol == "responses"
    return build_model_from_provider(
        provider={
            "provider_id": "backup_3" if responses else "primary",
            "model_id": "default",
            "model": "fixture-responses" if responses else "fixture-chat",
            "endpoint": endpoint, "api_key": "test-key", "custom_llm_provider": "openai",
            "api_mode": {
                "protocol": "responses" if responses else "chat_completions",
                "streaming": True, "model_info": {"supports_reasoning": True},
                "supports_reasoning": {"reasoning_items": {"summary": True, "encrypted_content": True}}
                if responses else {"reasoning_content": True},
            },
            "proxy_routes": ProxyRoutes(()),
        },
        request_overrides={}, invocation_purpose=invocation_purpose,
    )
