"""原 Markdown Webview 经真实文件 owner 加载 CSS／字体及复用缓存。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.workbench.metadata import (
    metadata_case as metadata_case,  # noqa: PLC0414
)
from tests.support.workbench.webview_cache import (
    assert_webview_result,
    prepare_webview_files,
)
from tests.support.workbench.webview_cache import (
    metadata_web_assets as metadata_web_assets,  # noqa: PLC0414
)


@pytest.mark.asyncio
async def test_original_markdown_webview_revalidates_css_and_font(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> None:
    client, context, workspace, provider = metadata_case
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "原 Webview 资源验收需要 Chromium"
    fixture = await prepare_webview_files(client, context, workspace)
    runtime = context.runtime_root_for_node(request.node.nodeid)
    result_path = context.artifacts_dir / "webview-cache.json"
    command = ["node", "tests/integration/clients/web/quick_access/webview_resource_cache.mjs"]
    supervisor = context.project_root / "app/runtime" / ("windows_job.py" if sys.platform == "win32" else "posix_job.py")
    protected = [sys.executable, str(supervisor), "--memory-limit-kb", "4194304",
                 "--timeout-seconds", "150", "--", *command]
    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
        process = await asyncio.to_thread(subprocess.run, protected, cwd=context.project_root,
            env={**os.environ, **temporary, "BOXTEAM_BROWSER_BASE_URL": str(client.base_url).rstrip("/"),
                 "BOXTEAM_BROWSER_RESULT_PATH": str(result_path),
                 "BOXTEAM_WEBVIEW_FIXTURE": json.dumps(fixture),
                 "BOXTEAM_WEBVIEW_PROFILE": str(runtime / "browser-profile"),
                 "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            capture_output=True, text=True, timeout=165, check=False)
    (context.artifacts_dir / "browser.stdout.raw").write_text(process.stdout, encoding="utf-8")
    (context.artifacts_dir / "browser.stderr.raw").write_text(process.stderr, encoding="utf-8")
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
        "command": protected, "exit_code": process.returncode,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert process.returncode == 0, process.stdout + process.stderr
    assert_webview_result(result_path)
    with provider.control._condition:
        calls = {key: count for key, count in provider.control._counters.items() if key.startswith("model_call/")}
    assert calls == {}, "原文件 Webview 读取不应触发模型请求"
