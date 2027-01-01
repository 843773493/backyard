"""显式配置迁移的启动屏障；恢复操作只由配置安装器执行。"""

from __future__ import annotations

import json
from pathlib import Path

ROLLOUT_V84_MIGRATION_JOURNAL = ".rollout-storage-v84-migration.json"
ROLLOUT_V85_MIGRATION_JOURNAL = ".rollout-storage-v85-migration.json"
ROLLOUT_V86_MIGRATION_JOURNAL = ".rollout-storage-v86-migration.json"
ROLLOUT_V91_MIGRATION_JOURNAL = ".rollout-storage-v91-migration.json"
ROLLOUT_V92_MIGRATION_JOURNAL = ".rollout-storage-v92-migration.json"


def config_migration_marker(path: Path) -> Path:
    return path.with_name(f".{path.name}.runtime-logging-migration.json")


def require_settled_config_migration(path: Path) -> None:
    marker = config_migration_marker(path)
    if not marker.exists():
        return
    pointer = json.loads(marker.read_text(encoding="utf-8"))
    require_settled_migration_journal(Path(pointer["journal"]))


def require_settled_migration_journal(journal_path: Path) -> None:
    if not journal_path.exists():
        raise FileNotFoundError(f"迁移屏障指向不存在的 journal: {journal_path}")
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    if journal["state"] not in {"completed", "restored"}:
        if journal_path.name == ".model-plans-migration.json":
            home = journal_path.parent.parent
            project = journal.get("project_root", ".")
            raise RuntimeError(
                "模型方案迁移尚未完成，停止相关服务后执行 "
                "uv run python -m configs.maintenance.model_plans "
                f"--home {str(home)!r} --project {project!r} 续跑，或加 --restore 恢复原件。"
            )
        if journal.get("action") == "session-history":
            option = {
                ".session-queue-dispatch-migration.json": " --queue-dispatch",
                ".session-thread-selection-migration.json": " --thread-selection",
                ".session-task-turns-migration.json": " --task-turns",
                ".session-archive-migration.json": " --archive",
                ".session-naming-history-migration.json": " --session-naming",
                ".session-pending-delete-control-migration.json": " --pending-delete-control",
                ".workspace-copy-history-migration.json": " --workspace-copy",
                ".session-sibling-order-migration.json": " --session-sibling-order",
                ".session-fork-index-migration.json": " --fork-indexes",
                ".session-request-budget-index-migration.json": " --request-budget-index",
                ".session-replay-header-index-migration.json": " --replay-header-index",
                ".session-turnless-execution-index-migration.json": " --turnless-execution-index",
                ".rollout-storage-migration.json": " --rollout-storage",
                ROLLOUT_V84_MIGRATION_JOURNAL: " --rollout-storage",
                ROLLOUT_V85_MIGRATION_JOURNAL: " --rollout-storage",
                ROLLOUT_V86_MIGRATION_JOURNAL: " --rollout-storage",
                ROLLOUT_V91_MIGRATION_JOURNAL: " --rollout-storage",
                ROLLOUT_V92_MIGRATION_JOURNAL: " --rollout-storage",
            }.get(journal_path.name, "")
            raise RuntimeError(
                "控制面迁移尚未完成，禁止读取部分迁移状态；停止相关服务后执行 "
                "uv run python -m configs.maintenance.session_history "
                f"--workspace {journal['workspaces'][0]!r}{option} 续跑，或加 --restore 恢复原件。"
            )
        action = journal.get("action", "migrate-runtime-config")
        if action == "migrate":
            raise RuntimeError("配置迁移尚未完成；停止相关服务后执行 uv run python -m configs.backyard migrate 继续。")
        raise RuntimeError(
            "控制面迁移尚未完成，禁止读取部分迁移状态；停止相关服务后执行 "
            f"uv run python -m configs.backyard {action} 继续，"
            "或加 --restore 恢复原件。"
        )
