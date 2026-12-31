"""离线升级旧格式凭据，授权只来自原目标已生效的冻结配置。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import cast

from app.core.config_sources import config_revision
from app.core.distribution_identity import load_bundled_plugin_versions
from app.core.workspace_identity import read_workspace_id
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.registry import REGISTRY_SCHEMA_VERSION
from app.gateway.secrets.migrations.v1_json_to_v2_json import (
    VaultEvidence,
    migrate_secret_vault,
    secret_vault_version,
)
from app.services.infrastructure.config.state import (
    restore_environment_secret_references,
)
from app.services.infrastructure.config_service import ConfigService
from configs.inheritance.values import thaw
from configs.installer import resolve_config_resource_source
from configs.maintenance.browser_checkpoints import (
    has_browser_checkpoints,
    migrate_browser_checkpoints,
)
from configs.maintenance.private_inputs import (
    _CHANNEL_JOURNAL,
    has_private_inputs,
    migrate_channel_bundle_inputs,
    migrate_private_inputs,
)
from configs.maintenance.runtime_logging_commit import (
    _lock_databases,
    validate_runtime_logging_plan,
)
from configs.maintenance.runtime_logging_migration import (
    LoggingMigrationInput,
    RuntimeLoggingMigrationPlan,
    preview_runtime_logging_migration,
)
from configs.migrations.gateway.v6_sqlite_to_v6_sqlite import (
    _CHANNELS_PACKAGE,
    _channel_inputs,
)
from configs.runtime import read_jsonc_object


def _vault_evidence(
    plan: RuntimeLoggingMigrationPlan, *, gateway_id: str, backyard_home: Path,
    project_root: Path, workspaces: tuple[Path, ...],
) -> VaultEvidence:
    roots = {root / ".bkyd/state/workspace.sqlite": root for root in workspaces}
    consumers = []
    for item in plan.inputs:
        if item.kind != "active" or item.payload is None:
            continue
        payload = cast(dict[str, object], restore_environment_secret_references(item.payload))
        if item.domain == "gateway":
            if config_revision(payload) != item.digest:
                raise ValueError("Gateway 已生效配置摘要不符，保留原凭据")
            consumers.append({"network": payload["network"]})
            continue
        service = ConfigService(
            config_dir=backyard_home / "config", config_path=backyard_home / "config/workspace.jsonc",
            workspace_root=roots[item.path],
            inline_config_path=resolve_config_resource_source("workspace_inline.jsonc", project_root=project_root),
        )
        service._schema = read_jsonc_object(resolve_config_resource_source("workspace_schema.jsonc", project_root=project_root))
        snapshot = service._build_frozen_snapshot(payload, item.source_baseline or {})
        if snapshot.revision != item.digest:
            raise ValueError(f"工作区已生效配置摘要不符，保留原凭据: {item.path}")
        effective = thaw(snapshot.effective_values)
        consumers.append({"network": effective["network"]})
        for provider_id, provider in effective["llm"]["providers"].items():
            for node in (provider, *provider["models"].values()):
                options = node["options"]
                consumers.append({**options["model_options"], "provider_id": provider_id, "network": options["network"]})
    return VaultEvidence(gateway_id, tuple(ConfigService.llm_credential_uses(consumers)))


def _migrate_legacy_credentials(
    plan: RuntimeLoggingMigrationPlan, *, backyard_home: Path, gateway_root: Path, project_root: Path,
    workspaces: tuple[Path, ...], preview: bool,
    registry: Callable[[Path], dict[str, object] | None],
) -> tuple[RuntimeLoggingMigrationPlan, dict[str, object] | None]:
    old_vault = secret_vault_version(gateway_root) == 1
    private = has_private_inputs(backyard_home=backyard_home, workspaces=workspaces, plan=plan)
    browsers = tuple(root for root in workspaces if has_browser_checkpoints(root))
    if not (old_vault or private or browsers):
        return plan, None

    # 沿停写恢复计划的结论处理候选，凭据升级不单独放行任何未结算操作。
    if plan.conflicts or any(not (preview and item["kind"] == "runtime") for item in plan.blockers):
        raise ValueError("凭据迁移存在未结算的配置操作或运行中的服务，请先结算并停写，原件已保留")

    def identity() -> str:
        owner = load_or_create_gateway_id(gateway_root / "identity.json", read_only=True)
        record = registry(gateway_root)
        if record is None or record.get("schema_version") not in {14, REGISTRY_SCHEMA_VERSION} or record.get("gateway_id") != owner:
            raise ValueError("原 Gateway 注册身份缺失或不一致，保留原凭据")
        registered = {Path(item["root_path"]).resolve(): item["workspace_id"]
                      for item in cast(list[dict[str, str]], record["targets"])
                      if item["connection_kind"] == "local" and item["gateway_id"] == owner}
        if registered != {root: read_workspace_id(root) for root in workspaces}:
            raise ValueError("凭据迁移工作区与原 Gateway 登记不一致，保留原件")
        return owner

    def read_plan() -> RuntimeLoggingMigrationPlan:
        return preview_runtime_logging_migration(
            backyard_home=backyard_home, project_root=project_root, workspaces=workspaces,
            gateway_sqlite_path=gateway_root / "gateway.sqlite",
        )

    gateway_id = identity()
    projected: list[LoggingMigrationInput] = []
    report: dict[str, object] = {"state": "migration_required"}
    proof: dict[Path, bytes] = {}
    if private:
        report["private_inputs"] = migrate_private_inputs(
            backyard_home=backyard_home, workspaces=workspaces, gateway_root=gateway_root, gateway_id=gateway_id,
            preview=True, connections=None, plan=plan, projected_inputs=projected,
            proof=proof, project_root=project_root,
        )
    candidate = replace(plan, inputs=tuple(projected)) if projected else plan
    validate_runtime_logging_plan(candidate, project_root=project_root)

    def evidence() -> VaultEvidence:
        return _vault_evidence(candidate, gateway_id=identity(), backyard_home=backyard_home,
                               project_root=project_root, workspaces=workspaces)

    browser_proof: dict[Path, str] = {}

    def checkpoints(*, preview: bool) -> list[dict[str, object] | None]:
        return [migrate_browser_checkpoints(
            workspace_root=root, gateway_id=gateway_id, project_root=project_root,
            preview=preview, proof=browser_proof,
        ) for root in browsers]

    if old_vault:
        report["vault"] = migrate_secret_vault(gateway_root=gateway_root, preview=True, evidence=evidence)
    if browsers:
        report["browser_checkpoints"] = checkpoints(preview=True)
    if preview:
        return candidate, report

    with ExitStack() as stack:
        connections = _lock_databases([path for _, path in plan.databases], stack)
        if identity() != gateway_id or read_plan() != plan:
            raise RuntimeError("凭据升级期间配置或登记发生变化，请重新预检")
        if old_vault:
            report["vault"] = migrate_secret_vault(gateway_root=gateway_root, preview=False, evidence=evidence)
        if private:
            report["private_inputs"] = migrate_private_inputs(
                backyard_home=backyard_home, workspaces=workspaces, gateway_root=gateway_root, gateway_id=gateway_id,
                preview=False, plan=plan, connections=connections, projected_inputs=[],
                proof=proof, project_root=project_root,
            )
        if browsers:
            report["browser_checkpoints"] = checkpoints(preview=False)
    report["state"] = "completed"
    return read_plan(), report


def migrate_credentials(
    plan: RuntimeLoggingMigrationPlan, *, backyard_home: Path, gateway_root: Path, project_root: Path,
    workspaces: tuple[Path, ...], preview: bool,
    registry: Callable[[Path], dict[str, object] | None],
) -> tuple[RuntimeLoggingMigrationPlan, dict[str, object] | None]:
    plan, report = _migrate_legacy_credentials(
        plan, backyard_home=backyard_home, gateway_root=gateway_root, project_root=project_root,
        workspaces=workspaces, preview=preview, registry=registry,
    )
    target_version = load_bundled_plugin_versions().get(_CHANNELS_PACKAGE)
    journal = backyard_home / "config/private-inputs-migrations" / _CHANNEL_JOURNAL
    if not journal.exists() and (not target_version or not any(
        next(_channel_inputs(item.payload), None) is not None for item in plan.inputs
        if item.domain == "gateway" and item.kind in {"active", "pending"} and item.payload is not None
    )):
        return plan, report
    if not target_version:
        from app.core.config_migration_guard import require_settled_migration_journal

        require_settled_migration_journal(journal)
        return plan, report
    gateway_id = load_or_create_gateway_id(gateway_root / "identity.json", read_only=True)
    record = registry(gateway_root)
    if record is None or record.get("gateway_id") != gateway_id:
        raise ValueError("通道凭据迁移的原 Gateway 注册身份缺失或不一致，保留原件")

    def read_plan() -> RuntimeLoggingMigrationPlan:
        return preview_runtime_logging_migration(
            backyard_home=backyard_home, project_root=project_root, workspaces=workspaces,
            gateway_sqlite_path=gateway_root / "gateway.sqlite",
        )

    plan, result = migrate_channel_bundle_inputs(
        plan, home=backyard_home, gateway_root=gateway_root, gateway_id=gateway_id,
        project_root=project_root, package_version=target_version, preview=preview, read_plan=read_plan,
    )
    if result is not None:
        report = {**(report or {"state": result["state"]}), "channel_bundle": result}
    return plan, report
