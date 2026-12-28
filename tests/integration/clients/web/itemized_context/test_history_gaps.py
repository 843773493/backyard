"""真实工作台双端重读损坏的已提交历史，并从 Composer 主动续聊。"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.session_catalog_owner import fixture_catalog_scope


@pytest.mark.parametrize("chat_backend", [{"assisted_settings": True, "tool_continuation": True}], indirect=True)
def test_history_gaps_across_pages_and_clients(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request):
    backend, workspace, replay = chat_backend
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(Path(request.node.path))
    artifacts = run.artifacts_dir
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    (workspace / "readable.txt").write_text("保留的工具结果", encoding="utf-8")

    def damage(operation):
        # 仅在装具停止自己的后端后改写隔离副本中的一个行首，不动相邻行、索引和提交边界。
        owner = json.loads(operation)
        with (
            fixture_catalog_scope(),
            RolloutCheckpointSaver(workspace / ".bkyd/sessions") as saver,
            saver._context_reader.open_snapshot(owner["session_id"], owner["thread_id"]) as snapshot,
        ):
            rows = snapshot.connection.execute(
                "SELECT item_id,jsonl_offset FROM item_catalog WHERE turn_id=? AND semantic_kind='reasoning'",
                (owner["turn_id"],),
            ).fetchall()
            assert len(rows) == 1, rows
            item, offset = rows[0]
            path = snapshot.jsonl_path
        with path.open("r+b") as stream:
            stream.seek(offset)
            assert stream.read(1) == b"{"
            stream.seek(offset)
            stream.write(b"\xff")
        return {"item": item, "offset": offset}

    command = [*bounded_command_args(run.project_root), "--memory-limit-kb", "4194304",
               "--timeout-seconds", "240", "--", "bun", "tests/integration/clients/web/itemized_context/history_gaps.mjs"]
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, artifacts_dir=artifacts / "gateway",
        extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
    )
    replay.control.bind_process_control("damage", damage)
    try:
        with chromium_temporary_environment(run.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary:
            result = subprocess.run(command, timeout=255, check=False, capture_output=True, env={
                **os.environ, **temporary, **replay.environment,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_CDP_PORT": str(ports.port("contrast-cdp")),
                "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                "BACKYARD_BROWSER_ARTIFACT_ROOT": str(artifacts),
            })
    finally:
        replay.control.unbind_process_control("damage")
        close_gateway_process(gateway)
    (artifacts / "browser.stdout.raw").write_bytes(result.stdout)
    (artifacts / "browser.stderr.raw").write_bytes(result.stderr)
    (artifacts / "browser-process.json").write_text(json.dumps({
        "command": command, "exitCode": result.returncode,
        "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text()),
    }))
    assert result.returncode == 0, result.stderr.decode()
    evidence = json.loads((artifacts / "browser-result.json").read_text())
    planned = evidence["calls"]
    assert len(planned) == 8
    assert [e["operation_id"] for e in replay.control.events if e["phase"] == "model.request_received"] == planned
    request_body = json.loads((replay.artifacts / f"{planned[-1]}.json").read_text())["request"]
    wire = json.dumps(request_body["messages"], ensure_ascii=False)
    assert "损坏的思考原文" not in wire
    assert wire.count("上下文不完整") == 1
    assert wire.count("保留的工具结果") == 1
    for index in range(1, 8):
        assert wire.count(f"历史问题第{index}轮") == 1
    assert wire.count("历史回答第6轮") == 1
