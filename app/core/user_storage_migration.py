from __future__ import annotations

from pathlib import Path


def _move_legacy_path(source: Path, target: Path) -> None:
    if not source.exists():
        return
    if target.exists():
        raise FileExistsError(
            f"迁移目标已存在，拒绝覆盖: source={source} target={target}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    # 只接受原子同卷改名。跨卷 copy/delete 会留下无法安全续跑的半份目标。
    source.rename(target)


def migrate_user_storage_layout(
    *,
    home: Path,
    boxteam_home: Path,
    default_workspace_root: Path,
    preview: bool = False,
) -> None:
    """把旧用户级安装数据迁入统一全局目录。

    该入口只由配置安装维护命令显式调用，不属于工作区后端启动流程。
    """
    config_root = boxteam_home / "config"
    legacy_config_root = home / ".boxteam"
    moves = (
        (default_workspace_root / ".boxteam/gateway", boxteam_home / "state/gateway"),
        (legacy_config_root / "boxteam.jsonc", config_root / "boxteam.jsonc"),
        (legacy_config_root / "config.schema.jsonc", boxteam_home / "state/migrated/legacy_config.schema.jsonc"),
        (legacy_config_root / "web_ui_settings.json", boxteam_home / "state/migrated/legacy_web_ui_settings.json"),
    )
    for source, target in moves:
        if source.exists():
            if target.exists() or target.is_symlink():
                raise FileExistsError(f"迁移目标已存在，拒绝覆盖: source={source} target={target}")
            target_parent = next(parent for parent in target.parents if parent.exists())
            if source.stat().st_dev != target_parent.stat().st_dev:
                raise ValueError(f"旧安装路径无法同卷原子迁移，保留原件: source={source} target={target}")
    if not preview:
        for source, target in moves:
            _move_legacy_path(source, target)
