"""真实 Linux ASAR 清理展示镜像后正常关窗，验证受保护恢复数据。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.electron_package import (
    electron_service_ports as electron_service_ports,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    packaged_electron as packaged_electron,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import run_electron_process
from tests.support.workbench.recent_history import (
    ThreadCacheCleanupCase,
    assert_cache_cleanup_result,
)
from tests.support.workbench.recent_history import (
    cache_cleanup_case as cache_cleanup_case,  # noqa: PLC0414
)
from tests.support.workbench.recent_history import (
    history_cache_case as history_cache_case,  # noqa: PLC0414
)
from tests.support.workbench.recent_history import (
    metadata_web_assets as metadata_web_assets,  # noqa: PLC0414
)
from tests.support.workbench.view_backend import (
    browser_backend as browser_backend,  # noqa: PLC0414
)


async def test_packaged_electron_cleanup_preserves_history_backups_and_split_views(
    request: pytest.FixtureRequest,
    packaged_electron: Path,
    cache_cleanup_case: ThreadCacheCleanupCase,
) -> None:
    case = cache_cleanup_case
    context = case.context
    runtime = context.runtime_root_for_node(request.node.nodeid)
    artifacts = context.artifacts_dir
    result_path = artifacts / "thread-cache-cleanup.json"
    node = shutil.which("node")
    assert node is not None, "Playwright 原生 Electron inspector 驱动需要 Node"
    command = [*bounded_command_args(context.project_root),
        "--memory-limit-kb", "4194304", "--timeout-seconds", "180", "--", "xvfb-run", "-a",
        node, "tests/integration/clients/electron/thread_cache_cleanup.mjs"]
    with chromium_temporary_environment(runtime / "native-tmp") as temporary:
        exit_code = await asyncio.to_thread(run_electron_process, command, cwd=context.project_root,
            log=artifacts / "driver.log", timeout=195, environment={**os.environ, **temporary,
                "BACKYARD_ELECTRON_EXECUTABLE": str(packaged_electron),
                "BACKYARD_ELECTRON_GATEWAY": case.gateway_url,
                "BACKYARD_ELECTRON_RUNTIME": str(runtime), "BACKYARD_ELECTRON_ARTIFACTS": str(artifacts),
                "BACKYARD_BROWSER_RESULT_PATH": str(result_path), "BACKYARD_CACHE_THREADS": json.dumps(case.threads),
                "BACKYARD_CACHE_FILE_ROOT_URI": case.root_uri})
    assert exit_code == 0, f"Electron 清理及受保护恢复验收失败：{artifacts}"
    result = assert_cache_cleanup_result(result_path, case)
    native = result["native"]
    assert len(native["launches"]) == len(native["exits"]) == 2
    assert len({entry["url"] for entry in native["launches"]}) == 1
    assert all(entry["code"] == 0 and entry["signal"] is None for entry in native["exits"])
    assert not [entry for entry in native["consoleErrors"] if "IndexedDB" in entry["text"]
        or "database" in entry["text"].lower() and "closed" in entry["text"].lower()]
