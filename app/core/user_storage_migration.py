from __future__ import annotations

from pathlib import Path


def migrate_gateway_storage_layout(*, source: Path, target: Path, preview: bool = False) -> None:
    """在工作区与 Backyard Home 的已知路径之间搬动原 Gateway 状态。"""
    if not source.exists():
        return
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"迁移目标已存在，拒绝覆盖: source={source} target={target}")
    target_parent = next(parent for parent in target.parents if parent.exists())
    if source.stat().st_dev != target_parent.stat().st_dev:
        raise ValueError(f"旧安装路径无法同卷原子迁移，保留原件: source={source} target={target}")
    if not preview:
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
