"""产品打开与关闭生成最近历史，正常刷新后由原历史恢复精确归属。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys

import pytest

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)
from tests.support.workbench.recent_history import (
    RecentHistoryCase,
    ThreadCacheCleanupCase,
    assert_cache_cleanup_result,
    assert_deleted_history_result,
    assert_recent_history_result,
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
from tests.support.workbench.recent_history import (
    recent_history_case as recent_history_case,  # noqa: PLC0414
)
from tests.support.workbench.view_backend import (
    browser_backend as browser_backend,  # noqa: PLC0414
)


async def test_closed_resources_survive_history_reload_without_deleting_business_state(
    request: pytest.FixtureRequest,
    recent_history_case: RecentHistoryCase,
) -> None:
    case = recent_history_case
    context = case.context
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "最近历史验收需要 Chromium"
    output = context.artifacts_dir / "recent-history.json"
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304",
               "--timeout-seconds", "210", "--", "node", "tests/integration/clients/web/quick_access/recent_history.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": case.gateway_url,
                 "BOXTEAM_BROWSER_RESULT_PATH": str(output), "BOXTEAM_HISTORY_OTHER_WORKSPACE": str(case.other),
                 "BOXTEAM_HISTORY_REPLACEMENT_WORKSPACE": str(case.replacement),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=225, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert_recent_history_result(output, case)


async def test_clear_thread_history_cache_preserves_business_and_recovery(
    request: pytest.FixtureRequest,
    cache_cleanup_case: ThreadCacheCleanupCase,
) -> None:
    case = cache_cleanup_case
    context = case.context
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "历史缓存清理验收需要 Chromium"
    output = context.artifacts_dir / "thread-cache-cleanup.json"
    command = ["node", "tests/integration/clients/web/quick_access/thread_cache_cleanup.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": case.gateway_url,
                 "BOXTEAM_BROWSER_RESULT_PATH": str(output), "BOXTEAM_CACHE_THREADS": json.dumps(case.threads),
                 "BOXTEAM_CACHE_FILE_ROOT_URI": case.root_uri,
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=150, check=False)
    (context.artifacts_dir / "cache-browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "cache-browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "cache-browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert_cache_cleanup_result(output, case)


async def test_deleted_thread_recent_history_rejects_cached_content_and_same_name_replacement(
    request: pytest.FixtureRequest,
    cache_cleanup_case: ThreadCacheCleanupCase,
) -> None:
    case = cache_cleanup_case
    context = case.context
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "已删除最近历史验收需要 Chromium"
    output = context.artifacts_dir / "deleted-thread-history.json"
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    command = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304", "--timeout-seconds", "120", "--",
               "node", "tests/integration/clients/web/quick_access/deleted_thread_history.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "deleted-history-chromium") as temporary:
        completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": case.gateway_url,
                 "BOXTEAM_BROWSER_RESULT_PATH": str(output), "BOXTEAM_CACHE_THREADS": json.dumps(case.threads),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=135, check=False)
    (context.artifacts_dir / "deleted-history-browser.stdout.raw").write_text(completed.stdout, encoding="utf-8")
    (context.artifacts_dir / "deleted-history-browser.stderr.raw").write_text(completed.stderr, encoding="utf-8")
    (context.artifacts_dir / "deleted-history-browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": completed.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert_deleted_history_result(output, case)
