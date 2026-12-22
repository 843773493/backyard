"""真实执行生成请求日志，经 Gateway 搜索并打开原详情。"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from time import perf_counter
from typing import cast

import httpx
import pytest

from app.core.path_utils import workspace_context
from app.core.workspace_identity import read_workspace_id
from app.schemas.search_federation import FederatedSearchRequest
from app.services.infrastructure.gateway_session_context_client import (
    GatewaySessionContextClient,
)
from app.services.infrastructure.llm_request_log_reader import LLMRequestLogReader
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.session_catalog_owner import fixture_catalog_scope


def seed_log_load(workspace: Path, session_id: str, thread_id: str) -> dict[str, object]:
    """用原日志 owner 装入容量样本。这里只测诊断容量和读取，不模拟实际 LLM 请求。"""
    windows: Sequence[str] = ("agent", "compaction", "session_naming", "memory_extraction", "generic_derived")
    samples = []
    with fixture_catalog_scope(), workspace_context(read_workspace_id(workspace), workspace):
        logs = LLMRequestLogReader(workspace / ".bkyd" / "sessions", limits=lambda _: (128, 64 * 1024**2))
        size = 0
        for index in range(520):
            text = "最后一条性能样本" if index == 519 else "诊断容量样本"
            body = json.dumps({"session_id": session_id, "timestamp": 1000 + index, "job_id": "log-benchmark",
                               "request": {"input": text}, "response": {
                                   "result": [{"type": "ai", "content": "容量样本的模型答复"}],
                               }}, ensure_ascii=False).encode("utf-8")
            started = perf_counter()
            logs.append(session_id, thread_id, windows[index % len(windows)], "log-benchmark", body,
                        logged_at=1000 + index, model_call_ids={f"log-benchmark-{index}"}, message_ids=set())
            samples.append((perf_counter() - started) * 1000)
            size += len(body)
    return {"writes_ms": samples, "json_bytes": size, "records": len(samples)}


async def test_request_content_search_opens_only_the_exact_record(
    request: pytest.FixtureRequest, chat_backend: tuple[str, Path, ModelStreamReplay],
    chat_backend_backyard_home: Path,
) -> None:
    web_workbench_assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "请求日志验收需要 Chromium"
    backend_url, workspace, replay = chat_backend
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port_block = integration_ports_for_file(Path(request.node.path))
    gateway = await asyncio.to_thread(start_gateway_process,
        workspace_root=workspace, default_backend_url=backend_url, port=port_block.port(20),
        backyard_home=chat_backend_backyard_home,
        artifacts_dir=context.artifacts_dir / "gateway", extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)})
    model = "browser-chat-tool-loop-stub"
    interaction = cast(list[object], build_cassette(asset_id="request-content", model=model,
        url=f"http://127.0.0.1:{port_block.port(10)}/v1/chat/completions",
        frames=chat_completion_frames(response_id="request-content", model=model,
            deltas=[{"role": "assistant", "content": "已完成请求日志验收"}], finish_reason="stop"),
    ).raw["interactions"])[0]
    result_path = context.artifacts_dir / "request-content.json"
    command = ["node", "tests/integration/clients/web/quick_access/request_content.mjs"]
    try:
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            completed = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **temporary, **replay.environment,
                     "BACKYARD_REQUEST_SEARCH_INTERACTION": json.dumps(interaction),
                     "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                     "BACKYARD_BROWSER_PYTHON": sys.executable, "BACKYARD_BROWSER_WORKSPACE": str(workspace),
                     "BACKYARD_BROWSER_SCREENSHOT_PATH": str(context.artifacts_dir / "request-content-failure.png"),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
                capture_output=True, text=True, timeout=150, check=False)
        (context.artifacts_dir / "browser.stdout.raw").write_text(completed.stdout)
        (context.artifacts_dir / "browser.stderr.raw").write_text(completed.stderr)
        (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command, "exit_code": completed.returncode}) + "\n")
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{result_path}"
        receipt = json.loads(result_path.read_text())
        for key in ("unselectedHasNoContentQuery", "exactRecordLocated", "samePaneNewLocation", "staleReferenceRejected",
                    "deletedRecordRejected", "noFullLogRead"):
            assert receipt[key], key
        assert receipt["pageErrors"] == []
        # 页面已证明原位置删除；恢复原件，让下方目录变更游标验证保持独立。
        assert not Path(receipt["deletion"]["path"]).exists()
        Path(receipt["deletion"]["backup"]).replace(receipt["deletion"]["path"])
        diagnostic = receipt["cursorDiagnostics"]
        transport = GatewaySessionContextClient(gateway_url=f"http://127.0.0.1:{gateway.port}",
            local_token_supplier=lambda: LOCAL_TOKEN_HEADERS["X-Local-Token"])
        try:
            original = [event async for event in transport.resource_search.search(FederatedSearchRequest.model_validate({
                "scope": {"mode": "origin", "origin": diagnostic["owner"]}, "queries": [diagnostic["searchQuery"]],
            }), request_id="req_log_cursor_scope")]
            scope, summary = original[0].scope, original[-1].summary
            assert scope is not None and summary is not None
            branch, = summary.branches
            events = [event.model_dump(mode="json") async for event in transport.resource_search.search(
                FederatedSearchRequest.model_validate({"scope": {"mode": "resume", "scope": scope.scope.model_dump(mode="json")},
                    "queries": [diagnostic["searchQuery"]], "continuations": [{"branch": branch.branch.model_dump(mode="json"),
                        "cursor": diagnostic["cursor"]}]}), request_id="req_log_stale_cursor")]
            failure, = events[-1]["summary"]["branches"]
            assert failure["state"] == "failed" and failure["code"] == "stale_request_log_cursor"
            assert failure["retryable"] is False and failure["requery"] is True
            assert failure["error_owner"] == "llm_request_log" and failure["reason"] == "catalog_changed"
            assert failure["http_status"] == 409 and failure["cursor"] == diagnostic["cursor"]
            assert failure["returned_results"] == 0 and not any(event["type"] == "page" for event in events)
            assert [event["branch"] for event in events if event["type"] == "branch"] == [failure]
            (context.artifacts_dir / "cursor-federation.json").write_text(json.dumps(events, ensure_ascii=False, indent=2) + "\n")
        finally:
            await transport.aclose()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS) as api:
            for index in range(66):
                (await api.post("/api/v1/sessions", json={"title": f"分页目录样本 {index}"})).raise_for_status()
            load_session = (await api.post("/api/v1/sessions", json={"title": "请求日志分页验收"})).raise_for_status().json()["data"]["session_id"]
            load_thread = (await api.get(f"/api/v1/sessions/{load_session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        load = await asyncio.to_thread(seed_log_load, workspace, load_session, load_thread)
        load["owner"] = {**diagnostic["owner"], "sessionId": load_session, "threadId": load_thread}
        (context.artifacts_dir / "request-log-load.json").write_text(json.dumps(load, ensure_ascii=False) + "\n")
        command = ["node", "tests/integration/clients/web/quick_access/request_log_retention.mjs"]
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-load") as temporary:
            completed = await asyncio.to_thread(
                subprocess.run, command, cwd=context.project_root, capture_output=True, text=True, timeout=150, check=False,
                env={**os.environ, **temporary, "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                     "BACKYARD_BROWSER_ARTIFACTS": str(context.artifacts_dir), "BACKYARD_BROWSER_CDP_PORT": str(port_block.port(21)),
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium},
            )
        (context.artifacts_dir / "request-log-load.stdout").write_text(completed.stdout)
        (context.artifacts_dir / "request-log-load.stderr").write_text(completed.stderr)
        assert completed.returncode == 0, f"{completed.stdout}\n{completed.stderr}\n{context.artifacts_dir}"
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)
