"""Gateway 私有挂载与工作区传输共用的物理布局。"""

from pathlib import Path


def upload_staging_root(workspace: Path) -> Path:
    return workspace / ".bkyd/navigation/workspace-up2k"
