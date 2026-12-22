from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.mounted_workspaces import MountedWorkspace
from app.core.path_utils import get_workspace_config_path
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config import ConfigRestartRequiredError
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs import WORKSPACE_CONFIG_VERSION

PRIMARY_KEY = "TEST_HEALTH_PROOF_PRIMARY_KEY"
BACKUP_KEY = "TEST_HEALTH_PROOF_BACKUP_KEY"


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    return tmp_path / "workspace"


@pytest.fixture
def workspace_config(workspace_root: Path) -> tuple[Path, dict]:
    path = get_workspace_config_path(workspace_root)
    path.parent.mkdir(parents=True)
    keys = {"primary": PRIMARY_KEY, "backup_1": BACKUP_KEY}
    document = {
        "config_version": WORKSPACE_CONFIG_VERSION, "extends": "builtin:workspace",
        "settings": {"workspace": {"llm": {"providers": {
            provider_id: {"config_ref": f"#/profiles/{provider_id}", "models": {
                "default": {"model": "health-proof-fixture", "config_ref": f"context:provider/{provider_id}"},
            }}
            for provider_id in keys
        }}}},
        "profiles": {
            provider_id: {"extends": "context:workspace", "settings": {"model_options": {
                "endpoint": "https://health-proof.invalid/v1", "api_key": "${" + key + "}",
                "custom_llm_provider": "openai", "api_mode": {"protocol": "chat_completions"},
            }}}
            for provider_id, key in keys.items()
        },
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path, document


async def test_active_health_proof_does_not_resolve_unused_model_credentials(
    workspace_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace_config,
) -> None:
    monkeypatch.setenv(PRIMARY_KEY, "selected-provider-secret")
    monkeypatch.delenv(BACKUP_KEY, raising=False)
    config_dir = Path.cwd() / "configs"

    with WorkspaceStateStore(workspace_root=workspace_root) as store:
        initial = ConfigService(
            config_dir=config_dir,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        initial.validate_workspace_config()

    with WorkspaceStateStore(workspace_root=workspace_root) as store:
        service = ConfigService(
            config_dir=config_dir,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )

        proof = service.get_loaded_config_proof()

        assert proof["loaded_source"] == "active"
        assert proof["secret_binding_digest"]
        primary = ModelReferenceDTO(provider_id="primary", model_id="default")
        backup = ModelReferenceDTO(provider_id="backup_1", model_id="default")
        assert service.get_llm_model(primary)["api_key"] == "${" + PRIMARY_KEY + "}"
        assert service.get_llm_model(backup)["api_key"] == "${" + BACKUP_KEY + "}"
        assert (await service.resolve_llm_model(primary))["api_key"] == "selected-provider-secret"
        with pytest.raises(ValueError, match=f"{BACKUP_KEY} 未设置"):
            await service.resolve_llm_model(backup)


@pytest.mark.asyncio
async def test_pending_restart_and_health_proof_do_not_resolve_model_credentials(
    workspace_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    workspace_config,
) -> None:
    secret_names = (PRIMARY_KEY, BACKUP_KEY)
    for secret_name in secret_names:
        monkeypatch.setenv(secret_name, f"test-value-{secret_name}")

    config_path, document = workspace_config
    config_dir = Path.cwd() / "configs"
    store = WorkspaceStateStore(workspace_root=workspace_root)
    try:
        service = ConfigService(
            config_dir=config_dir,
            workspace_root=workspace_root,
            workspace_state_store=store,
        )
        service.validate_workspace_config()
        document["settings"]["workspace"]["mcp"] = {"supervision": {"sealed_call_timeout_seconds": 2000}}
        config_path.write_text(json.dumps(document), encoding="utf-8")

        async def require_restart(*_args: object) -> None:
            raise ConfigRestartRequiredError(
                "需要重启工作区后端",
                changed_sections=("mcp",),
            )

        with pytest.raises(ConfigRestartRequiredError):
            await service.reload(candidate_applier=require_restart)

        pending = store.get_pending_config_candidate(config_domain="workspace")
        assert pending is not None
        assert pending.candidate_ref is not None
        assert pending.target_generation is not None
        assert pending.fencing_token is not None
        candidate_ref = pending.candidate_ref
        generation = pending.target_generation
        fencing_token = pending.fencing_token
        for secret_name in secret_names:
            monkeypatch.delenv(secret_name, raising=False)
        prepared = service.prepare_managed_restart()
        assert prepared is not None and prepared.candidate_ref == candidate_ref
        assert store.get_pending_config_candidate(config_domain="workspace") == pending
        with pytest.raises(ConfigConflictError, match="排空期间已变化"):
            service.start_managed_restart(prepared.model_copy(update={"target_generation": "old-generation"}))
        contract = service.start_managed_restart(prepared)
        assert not service.managed_restart_committed(candidate_ref=candidate_ref, proof=contract.expected_proof)
        assert contract.fencing_token == fencing_token
        assert contract.expected_proof.fencing_token_digest != fencing_token
        assert "fencing_token" not in contract.expected_proof.model_dump()
    finally:
        store.close()

    startup_mount = MountedWorkspace(
        load_or_create_workspace_id(workspace_root),
        workspace_root.resolve(),
        config_candidate_ref=candidate_ref,
        config_generation=generation,
        config_fencing_token=fencing_token,
    )
    with WorkspaceStateStore(workspace_root=workspace_root) as restored_store:
        restored = ConfigService(
            config_dir=config_dir,
            workspace_root=workspace_root,
            workspace_state_store=restored_store,
            startup_mount=startup_mount,
        )
        restored.get_snapshot()
        proof = restored.get_loaded_config_proof()
        assert proof["loaded_source"] == "pending"
        assert proof == contract.expected_proof.model_dump()
        assert proof["generation_id"] == generation
        primary = ModelReferenceDTO(provider_id="primary", model_id="default")
        with pytest.raises(ValueError, match=f"{PRIMARY_KEY} 未设置"):
            await restored.resolve_llm_model(primary)
