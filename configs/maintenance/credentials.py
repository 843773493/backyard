"""离线升级 1.0.23 Insiders 的凭据，授权只来自原目标已生效的冻结配置。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import cast

from app.core.config_sources import config_revision
from app.core.workspace_identity import read_workspace_id
from app.gateway.credentials import load_or_create_gateway_id
from app.gateway.secrets.migrations.v1_json_to_v2_json import (
    SOURCE_COMMIT,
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
    has_private_inputs,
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
    return VaultEvidence(gateway_id, SOURCE_COMMIT, tuple(ConfigService.llm_credential_uses(consumers)))


# TODO(1.0.23-insiders): 该额外来源退出支持后移除显式来源选择和三类离线转换。
def migrate_credentials(
    plan: RuntimeLoggingMigrationPlan, *, backyard_home: Path, gateway_root: Path, project_root: Path,
    workspaces: tuple[Path, ...], source_version: str | None, preview: bool,
    registry: Callable[[Path], dict[str, object] | None],
) -> tuple[RuntimeLoggingMigrationPlan, dict[str, object] | None]:
    old_vault = secret_vault_version(gateway_root) == 1
    private = has_private_inputs(backyard_home=backyard_home, workspaces=workspaces, plan=plan)
    browsers = tuple(root for root in workspaces if has_browser_checkpoints(root))
    if not (old_vault or private or browsers):
        return plan, None
    if source_version != "1.0.23-insiders":
        raise ValueError("旧凭据或浏览器检查点缺少发行来源，保留原件。确认来自 1.0.23 Insiders 后使用 "
                         "migrate --credential-source 1.0.23-insiders --preview 预检，再去掉 --preview 提交")

    # 沿停写恢复计划的结论处理候选，凭据升级不单独放行任何未结算操作。
    if plan.conflicts or any(not (preview and item["kind"] == "runtime") for item in plan.blockers):
        raise ValueError("凭据迁移存在未结算的配置操作或运行中的服务，请先结算并停写，原件已保留")

    def identity() -> str:
        owner = load_or_create_gateway_id(gateway_root / "identity.json", read_only=True)
        record = registry(gateway_root)
        if record is None or record.get("schema_version") != 14 or record.get("gateway_id") != owner:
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
    report: dict[str, object] = {"source_commit": SOURCE_COMMIT, "state": "migration_required"}
    proof: dict[Path, bytes] = {}
    if private:
        report["private_inputs"] = migrate_private_inputs(
            backyard_home=backyard_home, workspaces=workspaces, gateway_root=gateway_root, gateway_id=gateway_id,
            source_version=source_version, preview=True, connections=None, plan=plan, projected_inputs=projected,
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
            source_version=source_version, preview=preview, proof=browser_proof,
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
                source_version=source_version, preview=False, plan=plan, connections=connections, projected_inputs=[],
                proof=proof, project_root=project_root,
            )
        if browsers:
            report["browser_checkpoints"] = checkpoints(preview=False)
    report["state"] = "completed"
    return read_plan(), report
