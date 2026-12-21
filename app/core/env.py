from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from app.core.path_utils import get_user_env_path


def get_project_root(project_root: Path | str | None = None) -> Path:
    """解析项目根目录。

    默认使用当前运行目录，也可以通过显式路径或 BACKYARD_PROJECT_ROOT 指定。
    这里不再根据当前文件位置向上推导仓库根目录，避免框架层隐式依赖源码布局。
    """
    configured_root = (
        project_root or os.environ.get("BACKYARD_PROJECT_ROOT") or Path.cwd()
    )
    resolved_root = Path(configured_root).expanduser().resolve()
    if not resolved_root.is_dir():
        raise NotADirectoryError(f"项目根目录必须是目录: {resolved_root}")
    if not (resolved_root / "pyproject.toml").exists():
        raise FileNotFoundError(
            "无法定位项目根目录，请从项目根目录启动后端，"
            f"或通过 BACKYARD_PROJECT_ROOT 显式指定。当前路径: {resolved_root}"
        )
    return resolved_root


def load_backyard_env(*, override: bool = False, required: bool = False) -> Path | None:
    """从统一用户配置目录加载运行时环境变量。"""
    env_file = get_user_env_path()

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    logging.getLogger(__name__).info("加载 Backyard 环境配置")

    if not env_file.exists():
        if required:
            raise FileNotFoundError(f"未找到 Backyard 环境配置: {env_file}")

        return None

    load_dotenv(env_file, override=override)
    configured_proxy_exclusions = {
        value.strip()
        for key in ("NO_PROXY", "no_proxy")
        for value in (dotenv_values(env_file, interpolate=False).get(key) or "").split(",")
        if value.strip()
    }
    if configured_proxy_exclusions:
        for variable in ("NO_PROXY", "no_proxy"):
            inherited = os.environ.get(variable, "")
            inherited_values = [value.strip() for value in inherited.split(",") if value.strip()]
            merged = dict.fromkeys((*inherited_values, *configured_proxy_exclusions))
            os.environ[variable] = ",".join(merged)
    return env_file
