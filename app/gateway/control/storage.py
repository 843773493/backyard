from __future__ import annotations

import json
from pathlib import Path

from app.core.atomic_fs import atomic_write_text
from app.core.file_permissions import restrict_private_path_access


def read_json_object(path: Path, *, default: dict[str, object]) -> dict[str, object]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(default)
    if not isinstance(payload, dict):
        raise RuntimeError(f"Gateway 控制面文件必须是 JSON 对象: {path}")  # noqa: TRY004 — 保留控制存储错误归属。
    return payload


def atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    atomic_write_text(
        path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        prepare_file=lambda candidate, fd: restrict_private_path_access(candidate, descriptor=fd),
        sync_directory=False,
    )
