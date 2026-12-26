from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path
from typing import cast

from backyard_plugin_sdk.logging_contract import load_runtime_log_contract
from dotenv import load_dotenv

from app.core.path_utils import resolve_backyard_home, resolve_default_workspace_root
from app.core.user_storage_migration import migrate_gateway_storage_layout
from configs.diagnostics import diagnose_configuration, diagnostic_error
from configs.gateway_development_assets import install_gateway_development_assets
from configs.installer import (
    install_bundled_plugins,
    install_source_development_configuration,
    install_user_configuration,
    resolve_config_resource_source,
)

GATEWAY_DEVELOPMENT_ASSETS_ENV = "BACKYARD_INSTALL_DEVELOPMENT_ASSETS"
DEV_LOCAL_ONLY_ENV = "BACKYARD_DEV_LOCAL_ONLY"


def _environment_flag(name: str) -> bool:
    raw_value = os.environ.get(name, "0").strip()
    if raw_value not in {"0", "1"}:
        raise ValueError(f"{name} 只允许 0 或 1，实际值: {raw_value!r}")
    return raw_value == "1"


def _layout_schema_sources(
    project_root: Path | None,
) -> tuple[Path, Path]:
    return (
        resolve_config_resource_source(
            "gateway_schema.jsonc",
            project_root=project_root,
        ),
        resolve_config_resource_source(
            "workspace_schema.jsonc",
            project_root=project_root,
        ),
    )


def _prepare_startup_configuration(
    *,
    home: Path,
    backyard_home: Path,
    config_root: Path,
    gateway_root: Path,
    workspace: Path | None,
    project_root: Path | None,
    preview: bool = False,
    allow_incompatible_workspaces: bool = False,
    include_deferred_rollouts: bool = False,
    credential_source: str | None = None,
) -> dict[str, object]:
    from configs.maintenance.layout import (
        migrate_legacy_user_configuration,
        migrate_legacy_workspace_configuration,
        plan_legacy_user_configuration,
        plan_legacy_workspace_configuration,
    )
    from configs.maintenance.runtime_logging_commit import _lock_databases
    from configs.maintenance.startup import _registry, prepare_startup_migrations

    gateway_schema, workspace_schema = _layout_schema_sources(project_root)
    default_home = backyard_home == (home / ".backyard").resolve()
    registered = _registry(gateway_root)
    bootstrap_item = next((
        item for item in cast(list[dict[str, object]], registered["targets"])
        if item.get("owner") == "system" and item.get("connection_kind") == "local"
    ), None) if registered is not None else None
    default_root = (Path(cast(str, bootstrap_item["root_path"]))
                    if bootstrap_item is not None else resolve_default_workspace_root(backyard_home))
    legacy_gateway_root = default_root.expanduser().resolve() / ".bkyd/gateway"
    gateway_layout_target = backyard_home / "state/gateway"
    journals = (config_root / ".runtime-logging-migration.json", gateway_root / ".workspace-identity-migration.json")
    if any(path.exists() and json.loads(path.read_text(encoding="utf-8"))["state"] != "completed" for path in journals):
        return {"migrated_user_layout": False, "migrated_workspace_layout": False,
                "upgrades": prepare_startup_migrations(
                    credential_source=credential_source,
                    backyard_home=backyard_home, project_root=project_root or Path.cwd(),
                    gateway_root=gateway_root, workspaces=(workspace,) if workspace is not None else (),
                    preview=preview, allow_incompatible_workspaces=allow_incompatible_workspaces,
                )}
    user_plan = plan_legacy_user_configuration(
        config_root=config_root, gateway_schema_path=gateway_schema,
        workspace_schema_path=workspace_schema,
    )
    # 预检读取尚未搬动的原 owner；真正启动仍使用同一个目标 Gateway 根。
    source_gateway_root = (legacy_gateway_root if default_home and legacy_gateway_root.exists()
                           and gateway_root == gateway_layout_target else gateway_root)
    gateway_sources = [source_gateway_root]
    if default_home and legacy_gateway_root.exists() and legacy_gateway_root not in gateway_sources:
        gateway_sources.append(legacy_gateway_root)
    roots = [workspace] if workspace is not None else []
    for source_root in gateway_sources:
        registry = _registry(source_root)
        if registry is not None:
            roots.extend(Path(item["root_path"]) for item in registry["targets"] if item.get("connection_kind") == "local")
    roots = list(dict.fromkeys(root.expanduser().resolve() for root in roots))
    workspace_plans = [plan for root in roots if (plan := plan_legacy_workspace_configuration(
        workspace_root=root, workspace_schema_path=workspace_schema,
    )) is not None]
    if default_home:
        migrate_gateway_storage_layout(source=legacy_gateway_root, target=gateway_layout_target, preview=True)
    layout_required = user_plan is not None or bool(workspace_plans) or (default_home and legacy_gateway_root.exists())
    migrated_user = migrated_workspace = False
    if layout_required:
        # 全来源版本、日志取舍和目标候选先在内存中确认；首个搬动或拆分之前不提交其他资产。
        plans = ([user_plan] if user_plan is not None else []) + workspace_plans
        planned_files = {path: content for plan in plans for path, content in plan.targets}
        upgrades = prepare_startup_migrations(
            backyard_home=backyard_home, project_root=project_root or Path.cwd(),
            gateway_root=source_gateway_root, workspaces=tuple(roots), preview=True,
            planned_files=planned_files, credential_source=credential_source,
        )
        for source_root in gateway_sources[1:]:
            prepare_startup_migrations(
                backyard_home=backyard_home, project_root=project_root or Path.cwd(),
                gateway_root=source_root, workspaces=tuple(roots), preview=True,
                planned_files=planned_files, credential_source=credential_source,
            )
        upgrades["layout"] = {"state": "migration_required"}
        if preview:
            return {"migrated_user_layout": False, "migrated_workspace_layout": False,
                    "upgrades": upgrades}
        with ExitStack() as stack:
            # 布局写入也必须先取得原数据库 owner；不能拆分完才发现服务仍在写。
            _lock_databases([root / ".bkyd/state/workspace.sqlite" for root in roots], stack)
            if source_gateway_root != legacy_gateway_root:
                _lock_databases([gateway_root / "gateway.sqlite"], stack)
            if default_home:
                if legacy_gateway_root.exists():
                    if os.name == "nt":
                        # Windows 原子改名会拒绝仍持有目录内文件句柄的 writer。
                        with ExitStack() as source_access:
                            _lock_databases([legacy_gateway_root / "gateway.sqlite"], source_access)
                    else:
                        _lock_databases([legacy_gateway_root / "gateway.sqlite"], stack)
                migrate_gateway_storage_layout(source=legacy_gateway_root, target=gateway_layout_target)
            migrated_user = migrate_legacy_user_configuration(
                config_root=config_root, gateway_schema_path=gateway_schema,
                workspace_schema_path=workspace_schema,
            )
            for root in roots:
                migrated_workspace = migrate_legacy_workspace_configuration(
                    workspace_root=root, workspace_schema_path=workspace_schema,
                ) or migrated_workspace
    upgrades = prepare_startup_migrations(
        backyard_home=backyard_home, project_root=project_root or Path.cwd(),
        gateway_root=gateway_root, workspaces=tuple(roots),
        preview=preview, allow_incompatible_workspaces=allow_incompatible_workspaces,
        include_deferred_rollouts=include_deferred_rollouts, credential_source=credential_source,
    )
    return {"migrated_user_layout": migrated_user, "migrated_workspace_layout": migrated_workspace,
            "upgrades": upgrades,
            **({"default_workspace_bootstrap_path": str(default_root)} if registered is None and not preview else {})}


def _validate_installed_configuration(
    *,
    config_root: Path,
    workspace: Path | None,
) -> dict[str, object]:
    from app.gateway.config import load_gateway_config
    from app.services.infrastructure.config_service import ConfigService

    gateway = load_gateway_config(
        config_path=config_root / "gateway.jsonc",
        entry_path=config_root / "gateway_local.jsonc",
        schema_path=config_root / "gateway_schema.jsonc",
    )
    service = ConfigService(
        config_dir=config_root,
        config_path=config_root / "workspace.jsonc",
        workspace_root=workspace,
    )
    service.validate_workspace_config()
    return {
        "gateway_count": len(gateway.workspaces),
        "workspace_revision": service.get_revision(),
        "workspace_sources": [
            str(path) for path in service.get_snapshot().source_paths
        ],
    }


class _DiagnosticLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        error = record.exc_info[1] if record.exc_info is not None else None
        facts = (
            diagnostic_error(error, stage="diagnostic_log")
            if error is not None
            else "详情见诊断 JSON"
        )
        return f"{record.levelname}: logger={record.name}, {facts}"


def _print_configuration_diagnostic(
    *,
    home: Path,
    project_root: Path | None,
    workspace_root: Path | None,
) -> None:
    # 离线终端没有原始服务日志例外；JSON 报告错误事实，日志只发布事件归属。
    root_logger = logging.getLogger()
    original_handlers = root_logger.handlers
    handler = logging.StreamHandler()
    handler.setFormatter(_DiagnosticLogFormatter())
    root_logger.handlers = [handler]
    try:
        backyard_home = resolve_backyard_home(home.expanduser().resolve())
        config_root = backyard_home / "config"
        project_root = (
            project_root.expanduser().resolve() if project_root is not None else None
        )
        gateway_schema_source, workspace_schema_source = _layout_schema_sources(
            project_root
        )
        print(
            json.dumps(
                diagnose_configuration(
                    config_root=config_root,
                    gateway_inline_path=resolve_config_resource_source(
                        "gateway_inline.jsonc", project_root=project_root
                    ),
                    gateway_schema_path=(
                        config_root / "gateway_schema.jsonc"
                        if (config_root / "gateway_schema.jsonc").is_file()
                        else gateway_schema_source
                    ),
                    workspace_inline_path=resolve_config_resource_source(
                        "workspace_inline.jsonc", project_root=project_root
                    ),
                    workspace_schema_path=(
                        config_root / "workspace_schema.jsonc"
                        if (config_root / "workspace_schema.jsonc").is_file()
                        else workspace_schema_source
                    ),
                    gateway_sqlite_path=(
                        Path(os.environ["BACKYARD_GATEWAY_ROOT"])
                        if os.environ.get("BACKYARD_GATEWAY_ROOT")
                        else backyard_home / "state" / "gateway"
                    )
                    / "gateway.sqlite",
                    workspace_root=(
                        workspace_root.expanduser().resolve()
                        if workspace_root is not None
                        else None
                    ),
                ),
                ensure_ascii=False,
            )
        )
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        print(
            json.dumps(
                {
                    "action": "diagnose",
                    "read_only": True,
                    "error": diagnostic_error(error, stage="select_resources"),
                },
                ensure_ascii=False,
            )
        )
        raise SystemExit(1) from None
    finally:
        root_logger.handlers = original_handlers
        handler.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="管理 Backyard 双域 JSONC 配置")
    parser.add_argument(
        "action",
        nargs="?",
        choices=(
            "initialize",
            "install-source-development",
            "migrate",
            "migrate-runtime-config",
            "preview-workspace-identity",
            "migrate-workspace-identity",
            "doctor",
            "diagnose",
        ),
        default="initialize",
    )
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--bundled-plugins", type=json.loads, default=[])
    parser.add_argument("--workspace", type=Path)
    parser.add_argument("--migration-workspace", type=Path, action="append", default=[])
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--credential-source", choices=("1.0.23-insiders",),
                        help="指定已核实的凭据与浏览器检查点来源版本")
    parser.add_argument("--gateway-startup", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--rollback-check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--verify-remote", action="store_true", help="身份预检时通过既有凭据和 SSH 隧道只读核验远端，不自动配对或启动服务")
    parser.add_argument("--recovery-output", type=Path, help="身份迁移成功后导出供客户端显式导入的恢复材料")
    parser.add_argument("--restore", action="store_true", help="恢复对应维护操作最近一次迁移的原件")
    parser.add_argument("--level")
    parser.add_argument("--pretty", choices=("true", "false"))
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--force",
        action="store_true",
        help="显式用普通静态模板重建 Gateway 与 Workspace 用户配置",
    )
    args = parser.parse_args()
    if args.credential_source and not (
        args.action == "migrate" and not args.rollback_check
        or args.action == "initialize" and args.gateway_startup
    ):
        parser.error("--credential-source 仅用于离线 migrate 或已核实安装来源的 Gateway 启动")
    if args.gateway_startup and (
        args.action not in {"initialize", "install-source-development"} or args.preview or args.force or args.workspace
    ):
        parser.error("--gateway-startup 仅用于启动所属 Gateway，不执行显式维护")
    if args.rollback_check and (args.action != "migrate" or not args.preview):
        parser.error("--rollback-check 仅用于回退前的只读兼容检查")
    if args.verify_remote and args.action not in {"preview-workspace-identity", "migrate-workspace-identity"}:
        parser.error("--verify-remote 只用于工作区身份维护")
    if args.recovery_output is not None and args.action != "migrate-workspace-identity":
        parser.error("--recovery-output 只用于 migrate-workspace-identity")
    if args.action != "migrate-runtime-config" and (
        args.preview and args.action not in {"initialize", "migrate"}
        or args.restore and args.action != "migrate-workspace-identity"
        or args.level is not None
        or args.pretty is not None
        or args.migration_workspace
    ):
        parser.error("--preview 用于 initialize/migrate/migrate-runtime-config；--restore 用于原迁移；其它选择参数只用于 migrate-runtime-config")
    home = args.home.expanduser().resolve()
    backyard_home = resolve_backyard_home(home)
    config_root = backyard_home / "config"
    project_root = (
        args.project_root.expanduser().resolve()
        if args.project_root is not None
        else None
    )
    if args.action == "install-source-development":
        if project_root is None:
            raise ValueError("安装源码开发配置必须提供 --project-root")
        source_env_path = project_root / ".env"
        if not source_env_path.is_file():
            raise FileNotFoundError(f"源码环境配置不存在: {source_env_path}")
        load_dotenv(source_env_path, override=False)
    else:
        load_dotenv(config_root / ".env", override=False)
    if args.action in {"doctor", "diagnose"}:
        _print_configuration_diagnostic(
            home=home, project_root=project_root, workspace_root=args.workspace,
        )
        return
    startup = {}
    if args.action in {"initialize", "install-source-development", "migrate"}:
        gateway_root = Path(os.environ.get("BACKYARD_GATEWAY_ROOT") or backyard_home / "state/gateway").expanduser().resolve()
        startup = _prepare_startup_configuration(
            home=home,
            backyard_home=backyard_home,
            config_root=config_root,
            gateway_root=gateway_root,
            workspace=args.workspace,
            project_root=project_root,
            allow_incompatible_workspaces=args.action != "migrate", preview=args.preview,
            include_deferred_rollouts=args.rollback_check, credential_source=args.credential_source,
        )
        if args.preview:
            print(json.dumps({"action": args.action, "read_only": True,
                              "upgrade_required": bool(startup["upgrades"]),
                              **({"rollback_check": 1} if args.rollback_check else {}),
                              **startup}, ensure_ascii=False))
            return
    if args.action in {"preview-workspace-identity", "migrate-workspace-identity"}:
        from configs.maintenance.workspace_identity_migration import (
            preview_workspace_identity_migration,
            verify_remote_workspace_identities,
        )

        gateway_root = (Path(os.environ["BACKYARD_GATEWAY_ROOT"]) if os.environ.get("BACKYARD_GATEWAY_ROOT")
                        else backyard_home / "state/gateway").expanduser().resolve()
        try:
            if args.action == "migrate-workspace-identity":
                from configs.maintenance.workspace_identity_commit import (
                    commit_workspace_identity_migration,
                )

                # 继续与回退使用已冻结计划；不再次要求旧格式预检或已离线远端。
                journal = gateway_root / ".workspace-identity-migration.json"
                verified = None
                if args.verify_remote and not args.restore and (not journal.exists() or json.loads(journal.read_text())["state"] == "restored"):
                    verified = asyncio.run(verify_remote_workspace_identities(
                        preview_workspace_identity_migration(gateway_root=gateway_root, project_root=project_root or Path.cwd()),
                        gateway_root=gateway_root, log_dir=load_runtime_log_contract().root_for(backyard_home),
                    ))
                report = commit_workspace_identity_migration(
                    gateway_root=gateway_root, project_root=project_root or Path.cwd(), restore=args.restore,
                    verified_preview=verified, recovery_output=args.recovery_output,
                )
                print(json.dumps({"action": args.action, **report}, ensure_ascii=False))
                return
            preview = preview_workspace_identity_migration(
                gateway_root=gateway_root, project_root=project_root or Path.cwd(),
            )
            if args.verify_remote:
                log_dir = load_runtime_log_contract().root_for(backyard_home)
                preview = asyncio.run(verify_remote_workspace_identities(
                    preview, gateway_root=gateway_root, log_dir=log_dir,
                ))
            report = preview.report()
        except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as error:
            print(json.dumps({"action": args.action, "read_only": args.action == "preview-workspace-identity",
                              "error": str(error),
                              "diagnostic": diagnostic_error(error, stage="registry_identity_preflight")}, ensure_ascii=False))
            raise SystemExit(1) from None
        print(json.dumps({"action": args.action, **report}, ensure_ascii=False))
        if report["blockers"]:
            raise SystemExit(1)
        return
    if args.action == "migrate-runtime-config":
        from configs.maintenance.runtime_logging_commit import (
            commit_runtime_logging_migration,
            validate_runtime_logging_plan,
        )
        from configs.maintenance.runtime_logging_migration import (
            preview_runtime_logging_migration,
        )

        workspaces = tuple(args.migration_workspace)
        if args.workspace is not None:
            workspaces = (args.workspace, *workspaces)
        if args.preview and args.restore:
            parser.error("--preview 与 --restore 不能同时使用")
        options = {
            "backyard_home": backyard_home, "workspaces": workspaces,
            "level": args.level, "pretty": None if args.pretty is None else args.pretty == "true",
            "project_root": project_root,
            "gateway_sqlite_path": (
                Path(os.environ["BACKYARD_GATEWAY_ROOT"]) / "gateway.sqlite"
                if os.environ.get("BACKYARD_GATEWAY_ROOT") else None
            ),
        }
        if args.preview:
            plan = preview_runtime_logging_migration(**options)
            if not plan.conflicts and not any(item["kind"] != "runtime" for item in plan.blockers):
                validate_runtime_logging_plan(plan, project_root=project_root)
            report = plan.report()
        else:
            report = commit_runtime_logging_migration(**options, restore=args.restore)
        print(json.dumps({"action": args.action, "preview": args.preview, **report}, ensure_ascii=False))
        return
    if args.action == "install-source-development":
        local_only = _environment_flag(DEV_LOCAL_ONLY_ENV)
        development_root = cast(Path, project_root)
        bootstrap_workspace = startup.get("default_workspace_bootstrap_path")
        installation = install_source_development_configuration(
            project_root=development_root,
            config_root=config_root,
            local_only=local_only,
            force=args.force,
            bundled_packages=args.bundled_plugins,
            workspace_root=args.workspace or (Path(bootstrap_workspace) if args.gateway_startup and isinstance(bootstrap_workspace, str) else None),
        )
        gateway_development_assets = _environment_flag(
            GATEWAY_DEVELOPMENT_ASSETS_ENV
        )
        if gateway_development_assets:
            install_gateway_development_assets(
                project_root=development_root,
                home=home,
            )
        print(
            json.dumps(
                {
                    "action": args.action,
                    "env_path": str(installation.env_path),
                    "config_paths": [str(path) for path in installation.config_paths],
                    "schema_paths": [str(path) for path in installation.schema_paths],
                    "gateway_development_assets": gateway_development_assets,
                    "local_only": local_only,
                    **startup,
                },
                ensure_ascii=False,
            )
        )
        return

    if args.action == "initialize":
        bundled_plugins = install_bundled_plugins(backyard_home=backyard_home, packages=args.bundled_plugins)
        installation = install_user_configuration(
            config_root=config_root,
            profile="default",
            project_root=project_root,
            force=args.force,
            bundled_packages=args.bundled_plugins,
            workspace_root=args.workspace,
        )
        print(
            json.dumps(
                {
                    "action": args.action,
                    "installed_bundled_plugins": bundled_plugins,
                    "config_paths": [str(path) for path in installation.config_paths],
                    "schema_paths": [str(path) for path in installation.schema_paths],
                    "created_config_paths": [
                        str(path) for path in installation.created_config_paths
                    ],
                    **startup,
                },
                ensure_ascii=False,
            )
        )
        return

    if args.action == "migrate":
        missing_paths = [
            config_root / f"{domain}.jsonc"
            for domain in ("gateway", "workspace")
            if not (config_root / f"{domain}.jsonc").is_file()
        ]
        if missing_paths:
            raise FileNotFoundError(
                f"没有可迁移的完整用户配置: {missing_paths}"
            )
        install_user_configuration(
            config_root=config_root,
            profile="default",
            project_root=project_root,
            workspace_root=args.workspace,
        )

    details = _validate_installed_configuration(
        config_root=config_root,
        workspace=(
            args.workspace.expanduser().resolve()
            if args.workspace is not None
            else None
        ),
    )
    print(
        json.dumps(
            {
                "action": args.action,
                "valid": True,
                **startup,
                **details,
            },
            ensure_ascii=False,
        )
    )
