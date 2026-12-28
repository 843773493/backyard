"""较早回答的前缀分支回归；不是 Section 8 完整生命周期的第二个 owner。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Generator
from contextlib import ExitStack, closing
from pathlib import Path

import commentjson
import httpx
import psutil
import pytest

from app.core.path_utils import get_session_path_resolver
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.workspace_identity import read_workspace_id
from app.gateway.runtime.process_lifecycle import ManagedProcess
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 复用正式构建装具
)
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.scope import capture_test_processes, register_test_process
from tests.support.sealed_request_audit import audit_sealed_requests


@pytest.fixture(scope="module")
def prefix_runtime(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
) -> Generator[tuple[str, Path, ModelStreamReplay, int, Path], None, None]:
    """独立受管服务组；Backend 的停启必须由真实 Gateway 生命周期执行。"""
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.run_root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    prepared_assets = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    web_assets = source_workbench_assets(request, prepared_assets)
    assert (web_assets / "version.json").is_file(), web_assets
    if prepared_assets:
        with (web_assets / "out/main.js").open("rb") as main:
            (artifacts / "workbench-reused-assets.json").write_text(json.dumps({
                "assets": str(web_assets), "main_sha256": hashlib.file_digest(main, "sha256").hexdigest(),
                "version": json.loads((web_assets / "version.json").read_text()),
            }), encoding="utf-8")
    ports = integration_ports_for_file(Path(request.node.path))
    workspace = Path(integration_workspace_root_path)
    config_path = Path(integration_workspace_config_path)
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    # 本场景冷读同一 Thread 的多个请求，按验收需要保留测试日志。
    workspace_settings["logging"] = {"llm_requests": {"retention": {"max_records": 16}}}
    provider = workspace_settings["llm"]["providers"]["primary"]
    config["profiles"]["provider.primary"]["settings"]["model_options"].update({
        "endpoint": f"http://127.0.0.1:{ports.port(10)}/v1",
        "api_key": "${BACKYARD_TEST_MODEL_API_KEY}",
        "custom_llm_provider": "openai",
    })
    provider["models"]["default"]["model"] = "browser-chat-tool-loop-stub"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    runtime = context.runtime_root_for_node(request.node.nodeid)
    backyard_home = workspace.parent / "backyard-home"
    with ExitStack() as lifetime:
        replay = lifetime.enter_context(model_stream_replay(
            context.run_root / "artifacts", runtime_root=runtime, business_assertion="fork-prefix-backend-restart",
        ))
        for offset in (0, 10, 20):
            ports.port(offset)
        gateway = start_gateway_process(
            workspace_root=workspace, default_backend_url=None, port=ports.port(20),
            artifacts_dir=artifacts / "gateway",
            backyard_home=backyard_home,
            asgi_app="tests.support.e2e_control.gateway_app:app",
            extra_env=replay.environment | {
                "BACKYARD_WEB_ASSETS": str(web_assets),
                "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(0)),
                "BACKYARD_TEST_MODEL_API_KEY": "e2e-local-model-key",
            },
        )
        lifetime.callback(close_gateway_process, gateway)
        token_file = backyard_home / "state" / "gateway" / "credentials" / "local-token"
        yield f"http://127.0.0.1:{gateway.port}", workspace, replay, gateway.process.pid, token_file


def _cassettes(model_url: str) -> list[dict[str, object]]:
    responses = [
        ([{"role": "assistant", "tool_calls": [{"index": 0, "id": call, "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"README.md"}'}}]}], "tool_calls")
        if call else ([{"role": "assistant", "content": text}], "stop")
        for call, text in (
            ("prefix-kept-read", ""), ("", "较早回答：保留这次工具结果。"),
            ("prefix-excluded-read", ""), ("", "后续回答：不应进入较早分支。"),
            ("", "分支续聊：只使用较早的完整工具历史。"),
        )
    ]
    return [build_cassette(
        asset_id="fork-prefix-recovery", model="browser-chat-tool-loop-stub", url=model_url,
        frames=chat_completion_frames(
            response_id=f"fork-prefix-{index}", model="browser-chat-tool-loop-stub",
            deltas=deltas, finish_reason=finish,
        ),
    ).raw for index, (deltas, finish) in enumerate(responses)]


async def _run_browser(
    request: pytest.FixtureRequest,
    prefix_runtime: tuple[str, Path, ModelStreamReplay, int, Path],
    *,
    scenario: str,
    timeout: int,
) -> dict[str, object]:
    base_url, workspace, replay, gateway_pid, token_file = prefix_runtime
    async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=60) as client:
        await wait_for_workspace_ready(client, read_workspace_id(workspace))
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    ports = integration_ports_for_file(Path(request.node.path))
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "前缀分支 Web 回归需要真实 Chromium"
    command = ["node", "tests/integration/clients/web/itemized_context/fork_prefix_recovery.mjs", scenario]
    environment = {
        **os.environ, **replay.environment,
        "BACKYARD_BROWSER_BASE_URL": base_url,
        "BACKYARD_BROWSER_ARTIFACT_ROOT": str(artifacts),
        "BACKYARD_BROWSER_TEST_OWNER": str(request.node.path),
        "BACKYARD_PREFIX_PYTHON": sys.executable,
        "BACKYARD_PREFIX_TEST_TOKEN_FILE": str(token_file),
        "BACKYARD_PREFIX_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
        "BACKYARD_PREFIX_GATEWAY": json.dumps({
            "pid": gateway_pid, "created_at": psutil.Process(gateway_pid).create_time(),
        }),
        "BACKYARD_BROWSER_MODEL_CASSETTES": json.dumps(_cassettes(
            f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
        )),
        "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
    }
    with (
        chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary,
        (artifacts / "browser.log").open("x", encoding="utf-8") as output,
        capture_test_processes(),
    ):
        environment.update(temporary)
        process = await asyncio.to_thread(
            subprocess.Popen, command, env=environment, stdout=output, stderr=subprocess.STDOUT,
            text=True, start_new_session=True,
        )
        managed = ManagedProcess(process=process, log_file=output)
        register_test_process(managed, managed.close)
        returncode = await asyncio.to_thread(process.wait, timeout=timeout)
    (artifacts / "browser-process.json").write_text(json.dumps({
        "command": command, "exit_code": returncode,
    }, indent=2) + "\n", encoding="utf-8")
    assert returncode == 0, (artifacts / "browser.log").read_text()
    facts = json.loads((artifacts / "fork-prefix-result.json").read_text())
    assert facts["phase"] == "complete"
    assert facts["pageErrors"] == []
    return facts


@pytest.mark.asyncio
async def test_shared_fork_tree_deletion_and_pinned_retention(
    request: pytest.FixtureRequest,
    prefix_runtime: tuple[str, Path, ModelStreamReplay, int, Path],
) -> None:
    await _run_browser(request, prefix_runtime, scenario="deletion", timeout=120)


@pytest.mark.asyncio
async def test_earlier_answer_fork_excludes_later_tools_after_refresh_and_backend_restart(
    request: pytest.FixtureRequest,
    prefix_runtime: tuple[str, Path, ModelStreamReplay, int, Path],
) -> None:
    _, workspace, replay, gateway_pid, _ = prefix_runtime
    facts = await _run_browser(request, prefix_runtime, scenario="prefix", timeout=390)
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).prepare().artifacts_dir
    assert facts["refreshedHistory"] == facts["importedHistory"]
    assert facts["restartedHistory"] == facts["importedHistory"]
    assert facts["hardRestartedHistory"] == facts["importedHistory"]
    restart = facts["backendRestart"]
    assert restart["before"]["process_id"] != restart["after"]["process_id"]
    assert restart["before"]["workspace_id"] == restart["after"]["workspace_id"]
    assert restart["receipt"]["status"] == "restarted"
    assert restart["receipt"]["blockers"] == []
    assert restart["previousGeneration"] != restart["receipt"]["backend_generation"]
    crash = facts["backendCrash"]
    assert crash["after"] == restart["before"]
    assert crash["termination"]["pid"] == crash["before"]["process_id"]
    assert crash["termination"]["gateway_pid"] == gateway_pid
    assert crash["termination"]["alive"] is False
    assert crash["after"]["process_id"] != crash["before"]["process_id"]
    assert crash["after"]["workspace_id"] == crash["before"]["workspace_id"]
    assert crash["receipt"]["status"] == "started"
    assert crash["receipt"]["blockers"] == []
    assert crash["after"]["backend_generation"] == crash["receipt"]["backend_generation"]
    assert restart["before"]["backend_generation"] == crash["receipt"]["backend_generation"]
    assert restart["after"]["backend_generation"] == restart["receipt"]["backend_generation"]
    assert crash["previousGeneration"] != crash["receipt"]["backend_generation"]
    source, child = facts["source"], facts["child"]
    assert source["sessionId"] == child["sessionId"]
    assert source["threadId"] != child["threadId"]

    calls = facts["modelCalls"]
    assert len(calls) == len(set(calls)) == 5
    captures = {call: json.loads((replay.artifacts / f"{call}.json").read_text()) for call in calls}
    first, second, later, later_final, successor = [captures[call]["request"]["messages"] for call in calls]
    assert second[:-2] == first
    assert later_final[:-2] == later
    kept = [message for message in second if message["role"] in {"assistant", "tool"}]
    assert [message["role"] for message in kept] == ["assistant", "tool"]
    assert kept[0]["tool_calls"][0]["id"] == kept[1]["tool_call_id"] == "prefix-kept-read"
    assert "# 统一测试工作区" in kept[1]["content"]
    assert successor[0] == first[0]
    inherited = [message for message in successor if message["role"] in {"assistant", "tool"}]
    assert inherited == [*kept, {"role": "assistant", "content": [
        {"text": "较早回答：保留这次工具结果。", "type": "text"},
    ]}]
    for excluded in ("prefix-excluded-read", facts["prompts"][1], "后续回答：不应进入较早分支。"):
        assert excluded not in json.dumps(successor, ensure_ascii=False)
    for included in (facts["prompts"][0], facts["prompts"][2]):
        assert any(message["role"] == "user" and message["content"] == included for message in successor)

    argument_call, group_call, blank_call, result_call = facts["runningToolForkCalls"]
    requests = [json.loads((replay.artifacts / f"{call}.json").read_text())["request"]["messages"]
                for call in (argument_call, group_call, blank_call, result_call)]
    tool_results = [[(message["tool_call_id"], message["content"]) for message in messages
                     if message["role"] == "tool"] for messages in requests]
    assert tool_results[0] == [("running-b", "分支截点尚无结果")]
    assert tool_results[1] == [("running-b", "分支截点尚无结果"), ("running-c", "分支截点尚无结果")]
    assert tool_results[2] == tool_results[0]
    assert [call for call, _ in tool_results[3]] == ["running-b", "running-c"]
    assert "# 统一测试工作区" in tool_results[3][0][1]
    assert tool_results[3][1][1] == "分支截点尚无结果"

    resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
    session_node = resolver.resolve_session_node(source["sessionId"])
    samples = facts["forkTiming"]["warmCreates"]
    assert len(samples) == 20
    detached_id = facts["detachedThreadId"]
    storage_sizes = {}
    with closing(sqlite3.connect((session_node / CONTROL_DATABASE_NAME).as_uri() + "?mode=ro", uri=True)) as control:
        for sample in [*samples, {"threadId": detached_id}]:
            thread_id = sample["threadId"]
            rollout = resolver.resolve_thread_node(source["sessionId"], thread_id) / "rollout"
            receipt, = control.execute(
                "SELECT length(CAST(fork_completion_json AS BLOB)) FROM thread_creation_records "
                "WHERE child_thread_id=? AND state='published'", (thread_id,),
            ).fetchone()
            storage_sizes[thread_id] = {
                "receipt_bytes": receipt,
                "rollout_bytes": sum(file.stat().st_size for file in rollout.rglob("*") if file.is_file()),
            }
    assert all(storage_sizes[sample["threadId"]]["rollout_bytes"] == 0 for sample in samples)
    assert storage_sizes[detached_id]["rollout_bytes"] > sum(entry["receipt_bytes"] for entry in (
        storage_sizes[sample["threadId"]] for sample in samples
    ))
    (artifacts / "fork-storage-bytes.json").write_text(json.dumps(storage_sizes, indent=2) + "\n", encoding="utf-8")
    indexes = {owner["threadId"]: resolver.resolve_thread_node(owner["sessionId"], owner["threadId"]) / "rollout/index.sqlite"
               for owner in (source, child)}
    storage = RolloutCheckpointSaver(workspace / ".bkyd/sessions")._storage.storage
    reports = {thread: audit_sealed_requests(
        index, (resolver.resolve_session_node(source["sessionId"]) / "logs/llm_requests").glob("*.json"), captures,
        read_inherited_items=storage.read_shared_fork_items,
    ) for thread, index in indexes.items()}
    audited_count = 0
    for report in reports.values():
        audited = report["requests"]
        assert isinstance(audited, list)
        audited_count += len(audited)
    assert audited_count == 5
    # 只读核对历史来源身份；不能把 fork 继承的 canonical 正文改为 child 新产生的记录。
    rows = {}
    for thread, index in indexes.items():
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection:
            rows[thread] = connection.execute(
                "SELECT i.item_id,i.item_sequence,i.execution_id,i.turn_id,i.source_revision,e.session_id,e.thread_id "
                "FROM item_catalog i JOIN executions e USING(execution_id) WHERE i.turn_id=? ORDER BY i.item_sequence",
                (facts["sourceTurnIds"][0],),
            ).fetchall()
            if thread == child["threadId"]:
                assert connection.execute("SELECT count(*) FROM item_catalog WHERE turn_id=?", (facts["sourceTurnIds"][1],)).fetchone() == (0,)
    assert rows[source["threadId"]]
    assert rows[child["threadId"]] == []
    prefix = storage.read_shared_fork_items(
        child["sessionId"], child["threadId"], tuple(row[0] for row in rows[source["threadId"]]),
    )
    assert all(
        (item.item_id, item.item_sequence, item.turn_id,
         item.source_manifest.source_revision if item.source_manifest else None, owner)
        == (row[0], row[1], row[3], row[4], tuple(row[-2:]))
        for row in rows[source["threadId"]] for item, owner in (prefix[row[0]],)
    )
    (artifacts / "sealed-request-audit.json").write_text(
        json.dumps({"threads": reports, "historical_rows": rows}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
