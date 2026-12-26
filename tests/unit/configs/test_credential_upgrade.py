"""从 1.0.23 的命名密钥格式和真实配置发布入口核对离线升级。"""

import json
from pathlib import Path

import pytest

from app.core.filesystem import atomic_write_private
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.config import GatewayConfigReloadService, load_gateway_config
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.secrets.vault import SecretVault
from app.runtime.secret_cipher import Fernet
from app.schemas.gateway.secrets import SecretBinding, SecretUse
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.cli import main
from configs.installer import (
    install_user_configuration,
    install_workspace_configuration,
)

_MODEL = "sec_" + "1" * 32
_PROXY = "sec_" + "2" * 32
_SOURCE = ["--credential-source", "1.0.23-insiders"]


@pytest.fixture
def installed_123(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    gateway = home / "state/gateway"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(gateway))
    config = home / "config"
    install_user_configuration(config_root=config, profile="default")
    install_workspace_configuration(workspace_root=workspace)
    gateway_id = load_or_create_gateway_id(gateway / "identity.json")
    workspace_id = load_or_create_workspace_id(workspace)
    gateway_config = config / "gateway.jsonc"
    gateway_config.write_text(json.dumps({
        "config_version": 6, "extends": "builtin:gateway", "settings": {"network": {"proxy": {
            "mode": "explicit", "url": "http://proxy.example:8000",
            "auth": {"username": "proxy-user", "password": "secret:" + _PROXY},
        }}},
    }))
    with GatewayStateStore(path=gateway / "gateway.sqlite") as store:
        target = {"gateway_id": gateway_id, "workspace_id": workspace_id}
        store.replace_workspace_registry({
            "schema_version": 14, "gateway_id": gateway_id, "active_workspace": target,
            "targets": [{**target, "root_path": str(workspace), "connection_kind": "local"}],
        }, expected_revision=0)
        local = config / "gateway_local.jsonc"
        resolved = load_gateway_config(config_path=gateway_config, entry_path=local, gateway_id=gateway_id,
                                       schema_path=config / "gateway_schema.jsonc", state_store=store)
        GatewayConfigReloadService(
            state_store=store, config=resolved, config_path=gateway_config, local_config_path=local, gateway_id=gateway_id,
        ).initialize_active_snapshot()
    workspace_config = config / "workspace.jsonc"
    workspace_config.write_text(json.dumps({
        "config_version": 7, "extends": "builtin:workspace",
        "settings": {"workspace": {"llm": {"providers": {"primary": {
            "config_ref": "#/profiles/primary",
            "models": {"default": {"model": "model-a", "config_ref": "context:provider/primary"}},
        }}}}},
        "profiles": {"primary": {"extends": "context:workspace", "settings": {"model_options": {
            "endpoint": "https://models.example/v1", "api_key": "secret:" + _MODEL, "custom_llm_provider": "openai",
            "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True}},
        }}}},
    }))
    with WorkspaceStateStore(workspace_root=workspace) as state:
        ConfigService(config_dir=config, config_path=workspace_config, workspace_root=workspace,
                      workspace_state_store=state).validate_workspace_config()
    directory = gateway / "credentials/secrets"
    key = Fernet.generate_key()
    atomic_write_private(directory / "master.key", key)
    cipher = Fernet(key)
    atomic_write_private(directory / "vault.json", json.dumps({"version": 1, "items": [
        {"id": key_id, "name": "same", "revision": 4, "created_at": "2026-12-01", "updated_at": "2026-12-02",
         "ciphertext": cipher.encrypt(secret).decode()}
        for key_id, secret in [(_MODEL, b"test-model-key"), (_PROXY, b"test-proxy-password")]
    ]}))
    return gateway_id, directory, workspace_config


def test_migrate_credentials_cli(installed_123: tuple, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    gateway_id, directory, config = installed_123
    def run(action, *args):
        monkeypatch.setattr("sys.argv", ["configs.backyard", action, "--project-root", str(Path.cwd()), *args])
        main()
        output = capsys.readouterr().out
        assert "test-model-key" not in output and "test-proxy-password" not in output
        return json.loads(output)["upgrades"]

    config.write_text(config.read_text().replace("models.example", "unpublished.example"))
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.iterdir()}
    with pytest.raises(ValueError, match="credential-source"):
        run("migrate", "--preview")
    with pytest.raises(ValueError, match="credential-source"):
        run("initialize", "--gateway-startup")
    with pytest.raises(SystemExit, match="2"):
        run("initialize", *_SOURCE)
    assert run("migrate", "--preview", *_SOURCE)["credentials"]["state"] == "migration_required"
    assert {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in directory.iterdir()} == before
    report = run("initialize", "--gateway-startup", *_SOURCE)["credentials"]
    assert report["state"] == "completed" and Path(report["vault"]["backup"]).read_bytes() == before["vault.json"][1]
    vault = SecretVault(directory, gateway_id=gateway_id)
    uses = [
        SecretUse(id=_MODEL, binding=SecretBinding(purpose="model", target="https://models.example/v1", provider_id="primary")),
        SecretUse(id=_PROXY, binding=SecretBinding(purpose="proxy", target="http://proxy.example:8000", username="proxy-user")),
    ]
    result = vault.resolve(uses)
    assert result[_MODEL].value.get_secret_value() == "test-model-key"
    assert result[_PROXY].value.get_secret_value() == "test-proxy-password"
    assert "credentials" not in run("migrate", "--preview")
    assert "credentials" not in run("initialize", "--gateway-startup", *_SOURCE)
