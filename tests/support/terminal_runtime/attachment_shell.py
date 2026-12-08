"""附件工作目录的模型隔离与真实 PTY 进程观察。"""

from __future__ import annotations

import json
from pathlib import Path

import psutil
import pytest

from configs.runtime import read_jsonc_object
from tests.support.workspaces import clear_test_provider_api_keys


@pytest.fixture(autouse=True)
def shell_model_configuration(terminal_workspace_root_path: str) -> None:
    """Shell 验收不调用模型，配置不得依赖个人凭据或外部 Provider。"""
    config_path = Path(terminal_workspace_root_path) / ".boxteam/workspace.jsonc"
    config = read_jsonc_object(config_path)
    clear_test_provider_api_keys(config, endpoint="http://127.0.0.1:1/v1")
    config_path.write_text(json.dumps(config, ensure_ascii=False) + "\n", encoding="utf-8")


def process_running(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
    except psutil.NoSuchProcess:
        return False
