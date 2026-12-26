"""保留真实加密库及绑定校验，仅替换到 Gateway 的传输。"""

import pytest

from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.secrets import CreateSecretRequest
from app.services.infrastructure.gateway_secrets.client import GatewaySecretsClient


@pytest.fixture
def mcp_vault(tmp_path, monkeypatch):
    vault = SecretVault(tmp_path / "gateway" / "secrets", gateway_id="gateway_" + "a" * 32)

    async def create_bound(self, use, *, name, value, gateway_id):
        return vault.create(CreateSecretRequest(
            id=use.id, name=name, value=value, purpose=use.binding.purpose, bindings=(use.binding,),
        ))

    async def resolve_bound(self, use, *, gateway_id):
        return vault.resolve([use])[use.id]

    monkeypatch.setattr(GatewaySecretsClient, "create_bound", create_bound)
    monkeypatch.setattr(GatewaySecretsClient, "resolve_bound", resolve_bound)
    return vault
