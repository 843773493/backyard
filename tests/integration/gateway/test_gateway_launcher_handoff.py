from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import commentjson
import httpx
from boxteam_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.filesystem import atomic_write_private
from app.core.workspace_identity import read_workspace_id
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.integration.gateway.runtime_logging_controls import (
    join_runtime_logging_workspaces,
    verify_runtime_logging_controls,
    verify_runtime_logging_diagnostics_ui,
    verify_runtime_logging_reload,
)
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.developer_tools import (
    seed_developer_tools_package,
    wait_for_workspace_plugin_handoff,
)
from tests.support.gateway_config import write_source_launcher_manifest
from tests.support.model_stream.config import prepare_e2e_model_stream_config
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import read_gateway_json, wait_for_gateway_json
from tests.support.processes.workspace import resolve_workspace_python_executable


def _request_json(
    url: str,
    token: str,
    *,
    method: str,
    payload: dict[str, object] | None = None,
    cookie: str | None = None,
) -> dict[str, object]:
    body = None
    headers = {"X-Local-Token": token}
    if cookie is not None:
        headers["Cookie"] = cookie
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, method=method, headers=headers)
    try:
        with urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
            if not isinstance(result, dict):
                raise TypeError(f"Gateway 响应必须是对象: url={url}")
            request_id = result.get("request_id")
            if response.headers.get("X-Request-ID") != request_id:
                raise AssertionError(f"Gateway request_id 头体不一致: payload={result}")
            return result
    except HTTPError as error:
        with error:
            error.add_note(error.read().decode("utf-8", errors="replace"))
        raise


def test_launcher_rejects_shared_log_sink_before_rotation(tmp_path: Path) -> None:
    project_root = Path.cwd()
    contract = load_runtime_log_contract()
    boxteam_home = tmp_path / "home"
    log_path = contract.path_for(contract.root_for(boxteam_home), "gateway")
    log_path.parent.mkdir(parents=True)
    with log_path.open("wb") as stream:
        stream.truncate(contract.max_bytes)
    previous_identity = log_path.stat().st_ino
    result = subprocess.run(
        ["node", "packages/launcher/bin/boxteam.mjs", "start", "--no-open"],
        cwd=project_root,
        env={
            **os.environ,
            "BOXTEAM_HOME": str(boxteam_home),
            "BOXTEAM_RUNTIME_MANIFEST": str(write_source_launcher_manifest(
                tmp_path / "runtime-manifest.json",
                python_executable=resolve_workspace_python_executable(project_root),
            )),
            "BOXTEAM_SERVICE_LOG_PATH": str(log_path),
            "BOXTEAM_SERVICE_LOG_CAPTURED": "0",
        },
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode != 0
    assert "Launcher 显式日志路径不能占用 Gateway 日志文件" in result.stderr
    assert log_path.stat().st_ino == previous_identity
    assert log_path.stat().st_size == contract.max_bytes
    assert not log_path.with_name(log_path.name + ".1").exists()


def test_launcher_handoff_keeps_public_listener_and_workspace_runtime(
    request,
    integration_workspace_root_path: str,
    web_workbench_assets: Path,
    prepared_developer_tools_package: Path,
) -> None:
    project_root = Path.cwd().resolve()
    workspace_root = Path(integration_workspace_root_path).resolve()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    boxteam_home = context.boxteam_home_for_node(request.node.nodeid)
    seed_developer_tools_package(prepared_developer_tools_package, boxteam_home, workspace_defaults=True)
    token = "launcher-handoff-test-token"
    credential_path = (
        boxteam_home / "state" / "gateway" / "credentials" / "local-token"
    )
    credential_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(credential_path, f"{token}\n", sync_directory=False)

    port = integration_ports_for_file(Path(request.node.fspath)).port(20)
    node_executable = shutil.which("node")
    bun_executable = shutil.which("bun")
    if node_executable is None or bun_executable is None:
        raise RuntimeError("Launcher 集成测试需要 PATH 中存在 node 和 bun")
    python_executable = resolve_workspace_python_executable(project_root)
    runtime_manifest = write_source_launcher_manifest(
        context.runtime_root_for_node(request.node.nodeid) / "runtime-manifest.json",
        python_executable=python_executable,
    )

    artifacts = context.artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    stdout_path = artifacts / "launcher-handoff.stdout.log"
    stderr_path = artifacts / "launcher-handoff.stderr.log"
    environment = {
        **os.environ,
        "BOXTEAM_HOME": str(boxteam_home),
        "BOXTEAM_PROJECT_ROOT": str(project_root),
        "BOXTEAM_RUNTIME_MANIFEST": str(runtime_manifest),
        "BOXTEAM_PYTHON_BIN": str(python_executable),
        "BOXTEAM_WEB_ASSETS": str(web_workbench_assets),
        "BOXTEAM_NODE_BIN": node_executable,
        "BOXTEAM_GATEWAY_PORT": str(port),
        "BOXTEAM_DEFAULT_USER_WORKSPACE_ROOT": str(workspace_root),
        "WORKSPACE_ROOT": str(workspace_root),
        "BOXTEAM_DEVELOPMENT_RESTART_RUNNER": bun_executable,
        "BOXTEAM_DEVELOPMENT_RESTART_SCRIPT": (
            str(project_root / "scripts" / "launch" / "dev.mjs")
        ),
        "BOXTEAM_DEVELOPMENT_RESTART_CWD": str(project_root),
        "BOXTEAM_TEST_MODEL_STREAM_CONFIG": str(prepare_e2e_model_stream_config(
            project_root / "configs/tests/model_stream/model_stream_chat_basic.jsonc",
            runtime_root=context.runtime_root_for_node(request.node.nodeid),
            artifacts_dir=context.artifacts_dir,
            mode="replay",
        )),
    }
    process = None
    stdout_file = stdout_path.open("w", encoding="utf-8")
    stderr_file = stderr_path.open("w", encoding="utf-8")
    workspace_config_path = workspace_root / ".boxteam" / "workspace.jsonc"
    workspace_config = commentjson.loads(
        workspace_config_path.read_text(encoding="utf-8")
    )
    workspace_settings = workspace_config["settings"]["workspace"]
    primary_provider = workspace_settings["llm"]["providers"]["primary"]
    primary_provider["models"]["default"]["model"] = "big-pickle"
    workspace_config["profiles"]["provider.primary"]["settings"]["model_options"].update(
        {
            "endpoint": "https://opencode.ai/zen/v1",
            "api_key": "${LAUNCHER_HANDOFF_MODEL_KEY}",
            "custom_llm_provider": "openai",
        }
    )
    workspace_settings["llm"]["model_plans"]["default"] = {
        "primary": {"provider_id": "primary", "model_id": "default"},
        "fallbacks": [],
    }
    workspace_config_path.write_text(
        json.dumps(workspace_config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    environment["LAUNCHER_HANDOFF_MODEL_KEY"] = "e2e-local-model-key"
    try:
        process = subprocess.Popen(
            [node_executable, "packages/launcher/bin/boxteam.mjs", "start", "--no-open"],
            cwd=project_root,
            env=environment,
            stdout=stdout_file,
            stderr=stderr_file,
            text=True,
        )
        health_url = f"http://127.0.0.1:{port}/api/gateway/health"
        status_url = f"http://127.0.0.1:{port}/api/gateway/config/reload-status"
        gateway_events_url = f"http://127.0.0.1:{port}/api/gateway/config/events"
        initial_health = wait_for_gateway_json(
            health_url,
            token,
            process,
            lambda payload: payload.get("code") == 0,
        )
        initial_data = initial_health.get("data")
        if not isinstance(initial_data, dict):
            raise TypeError(f"Gateway health data 无效: {initial_health}")
        initial_process_id = initial_data.get("process_id")
        if not isinstance(initial_process_id, int):
            raise TypeError(f"Gateway health 缺少 process_id: {initial_health}")

        workspace_config_url = f"http://127.0.0.1:{port}/api/v1/config"
        workspace_status_url = (
            f"http://127.0.0.1:{port}/api/v1/config/reload-status"
        )
        workspace_sources_url = f"http://127.0.0.1:{port}/api/v1/config/sources"
        workspace_events_url = f"http://127.0.0.1:{port}/api/v1/config/events"
        async def wait_for_handoff() -> None:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",
                                         headers={"X-Local-Token": token}, trust_env=False) as client:
                await wait_for_workspace_plugin_handoff(
                    client, gateway_id=initial_data["gateway_id"], workspace_id=read_workspace_id(workspace_root),
                )

        asyncio.run(wait_for_handoff())
        initial_config = wait_for_gateway_json(
            workspace_config_url,
            token,
            process,
            lambda payload: payload.get("code") == 0,
        )
        initial_config_data = initial_config.get("data")
        if not isinstance(initial_config_data, dict):
            raise TypeError(f"初始 Workspace 配置 data 无效: {initial_config}")
        initial_metadata = initial_config_data.get("metadata")
        if not isinstance(initial_metadata, dict):
            raise TypeError(f"初始 Workspace 配置 metadata 无效: {initial_config}")
        initial_reload = initial_metadata.get("reload")
        if not isinstance(initial_reload, dict):
            raise TypeError(f"初始 Workspace 配置 reload 无效: {initial_config}")
        initial_sources = read_gateway_json(
            workspace_sources_url,
            token,
        ).get("data")
        if not isinstance(initial_sources, dict):
            raise TypeError("初始 Workspace 配置来源 data 无效")
        runtime_source = next(
            (
                source
                for source in initial_sources.get("sources", [])
                if isinstance(source, dict)
                and source.get("source_key") == "workspace_runtime_override"
            ),
            None,
        )
        if runtime_source is not None and not isinstance(runtime_source, dict):
            raise TypeError("runtime override source 摘要无效")
        api_config = _request_json(
            workspace_config_url,
            token,
            method="PATCH",
            payload={
                "config_layer": "runtime_override",
                "scope": "workspace",
                "base_layer_revision": (
                    runtime_source.get("layer_revision")
                    if runtime_source is not None
                    else None
                ),
                "base_layer_digest": (
                    runtime_source.get("layer_digest")
                    if runtime_source is not None
                    else None
                ),
                "expected_active_revision": initial_reload.get("active_revision"),
                "expected_active_digest": initial_metadata.get("revision"),
                "idempotency_key": "launcher-workspace-config-update",
                "auto_summarize": False,
            },
        )
        api_config_data = api_config.get("data")
        assert isinstance(api_config_data, dict)
        assert api_config_data["auto_summarize"] is False
        workspace_status = wait_for_gateway_json(
            workspace_status_url,
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and payload["data"].get("state") == "active"
            ),
        )
        workspace_status_data = workspace_status["data"]
        assert isinstance(workspace_status_data, dict)
        workspace_event_payload = wait_for_gateway_json(
            workspace_events_url,
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and any(
                    isinstance(event, dict)
                    and event.get("config_domain") == "workspace"
                    and event.get("source") == "workspace-config-service"
                    and "/ui/auto_summarize" in event.get("changed_paths", [])
                    for event in payload["data"].get("events", [])
                )
            ),
        )
        workspace_event_data = workspace_event_payload["data"]
        assert isinstance(workspace_event_data, dict)
        workspace_events = workspace_event_data["events"]
        assert isinstance(workspace_events, list)
        api_event_ids = {
            event["event_id"]
            for event in workspace_events
            if isinstance(event, dict)
            and event.get("source") == "workspace-config-service"
        }
        assert api_event_ids
        workspace_cursor = workspace_event_data["cursor"]
        assert isinstance(workspace_cursor, int)
        replayed_workspace_events = read_gateway_json(
            workspace_events_url,
            token,
        )
        replayed_data = replayed_workspace_events["data"]
        assert isinstance(replayed_data, dict)
        assert {
            event["event_id"]
            for event in replayed_data["events"]
            if isinstance(event, dict)
            and event.get("event_id") in api_event_ids
        } == api_event_ids
        after_workspace_cursor = read_gateway_json(
            f"{workspace_events_url}?after={workspace_cursor}",
            token,
        )
        after_workspace_data = after_workspace_cursor["data"]
        assert isinstance(after_workspace_data, dict)
        assert after_workspace_data["events"] == []

        workspace_config_path = workspace_root / ".boxteam" / "workspace.jsonc"
        workspace_document = commentjson.loads(workspace_config_path.read_text(encoding="utf-8"))
        workspace_document["settings"]["workspace"].setdefault("ui", {})["default_model"] = "integration-file-model"
        workspace_config_path.write_text(
            json.dumps(workspace_document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        file_config = wait_for_gateway_json(
            workspace_config_url,
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and payload["data"].get("default_model") == "integration-file-model"
            ),
        )
        file_config_data = file_config["data"]
        assert isinstance(file_config_data, dict)
        assert file_config_data["default_model"] == "integration-file-model"
        file_event_payload = wait_for_gateway_json(
            f"{workspace_events_url}?after={workspace_cursor}",
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and any(
                    isinstance(event, dict)
                    and event.get("config_domain") == "workspace"
                    and "/ui/default_model" in event.get("changed_paths", [])
                    for event in payload["data"].get("events", [])
                )
            ),
        )
        file_event_data = file_event_payload["data"]
        assert isinstance(file_event_data, dict)
        assert any(
            isinstance(event, dict)
            and event.get("config_domain") == "workspace"
            and "/ui/default_model" in event.get("changed_paths", [])
            for event in file_event_data["events"]
        )

        join_runtime_logging_workspaces(f"http://127.0.0.1:{port}", token, workspace_root, artifacts=artifacts)
        session_payload = _request_json(
            f"http://127.0.0.1:{port}/api/v1/sessions",
            token,
            method="POST",
            payload={"title": "Configuration handoff session"},
        )
        session_data = session_payload.get("data")
        assert isinstance(session_data, dict)
        session_id = session_data.get("session_id")
        assert isinstance(session_id, str)
        thread_id = session_data.get("thread_id")
        assert isinstance(thread_id, str)
        message_payload = _request_json(
            f"http://127.0.0.1:{port}/api/v1/sessions/{session_id}/messages",
            token,
            method="POST",
            payload=with_message_run_operation_id({
                "message": {"content": "请回复 LAUNCHER_HANDOFF_JOB_OK"},
                "run": {"mode": "single_agent", "agent_id": "default"},
            }),
        )
        message_data = message_payload.get("data")
        assert isinstance(message_data, dict)
        assert message_data["thread_id"] == thread_id
        job_id = message_data.get("job_id")
        assert isinstance(job_id, str)
        completed_job = wait_for_gateway_json(
            f"http://127.0.0.1:{port}/api/v1/jobs/{job_id}",
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and payload["data"].get("status") in {"completed", "succeeded"}
            ),
            timeout_seconds=60,
        )
        completed_job_data = completed_job["data"]
        assert isinstance(completed_job_data, dict)
        assert completed_job_data["status"] in {"completed", "succeeded"}
        assert completed_job_data["thread_id"] == thread_id
        messages = read_gateway_json(
            f"http://127.0.0.1:{port}/api/v1/sessions/{session_id}/messages",
            token,
        )["data"]
        assert isinstance(messages, dict)
        assert [
            (message["session_id"], message["thread_id"], message["content"])
            for message in messages["items"]
            if message["role"] == "assistant"
        ] == [(session_id, thread_id, "基础回放")]

        verify_runtime_logging_reload(f"http://127.0.0.1:{port}", token, boxteam_home, artifacts=artifacts)
        verify_runtime_logging_diagnostics_ui(f"http://127.0.0.1:{port}", artifacts=artifacts)
        before_restart_status = read_gateway_json(status_url, token)["data"]
        assert isinstance(before_restart_status, dict)
        active_before_restart = before_restart_status["active_revision"]
        assert isinstance(active_before_restart, int)
        config_path = boxteam_home / "config" / "gateway.jsonc"
        source_document = read_gateway_json(
            f"http://127.0.0.1:{port}/api/gateway/config/sources/gateway_mutable_override", token,
        )["data"]
        assert isinstance(source_document, dict)
        document = commentjson.loads(source_document["jsonc"])
        previous_poll_interval = float(source_document["effective"]["runtime"]["gateway"]["process"]["health"]["poll_interval_seconds"])
        next_poll_interval = previous_poll_interval + 0.25
        document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("runtime", {}).setdefault("gateway", {}).setdefault("process", {}).setdefault("health", {})["poll_interval_seconds"] = next_poll_interval
        config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending = wait_for_gateway_json(
            status_url,
            token,
            process,
            lambda payload: isinstance(payload.get("data"), dict)
            and payload["data"].get("state") == "pending_restart",
        )
        pending_data = pending["data"]
        assert isinstance(pending_data, dict)
        assert pending_data["active_revision"] == active_before_restart
        assert pending_data["pending_revision"] == active_before_restart + 1
        candidate_id = pending_data.get("candidate_id")
        assert isinstance(candidate_id, str)
        candidate_ref = pending_data.get("candidate_ref")
        assert isinstance(candidate_ref, str)
        gateway_event_payload = wait_for_gateway_json(
            gateway_events_url,
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and any(
                    isinstance(event, dict)
                    and event.get("candidate_id") == candidate_id
                    for event in payload["data"].get("events", [])
                )
            ),
        )
        gateway_event_data = gateway_event_payload["data"]
        assert isinstance(gateway_event_data, dict)
        gateway_events = gateway_event_data["events"]
        assert isinstance(gateway_events, list)
        gateway_candidate_event_ids = {
            event["event_id"]
            for event in gateway_events
            if isinstance(event, dict) and event.get("candidate_id") == candidate_id
        }
        assert gateway_candidate_event_ids
        gateway_event_cursor = gateway_event_data["cursor"]
        assert isinstance(gateway_event_cursor, int)

        log_contract = load_runtime_log_contract()
        log_root = log_contract.root_for(boxteam_home)
        gateway_log = log_contract.path_for(log_root, "gateway")
        launcher_log = log_contract.path_for(log_root, "launcher")
        gateway_log_identity = gateway_log.stat().st_ino
        assert launcher_log.is_file()
        logging_states = verify_runtime_logging_controls(
            f"http://127.0.0.1:{port}", token, boxteam_home,
            launcher_pid=process.pid, artifacts=artifacts,
        )
        # 第二个工作区在线挂载到原 Backend；Gateway 换代继续接管同一进程。
        backend_starts_before_handoff = gateway_log.read_text(
            encoding="utf-8",
        ).count("启动工作区后端:")
        assert backend_starts_before_handoff == 1
        captured_before_handoff = (
            stdout_path.read_text(encoding="utf-8")
            + stderr_path.read_text(encoding="utf-8")
        )
        assert captured_before_handoff.count("启动工作区后端:") == backend_starts_before_handoff

        restart_request = Request(
            f"http://127.0.0.1:{port}/api/gateway/runtime/restart-development",
            method="POST",
            headers={"X-Local-Token": token},
        )
        with urlopen(restart_request, timeout=10) as response:
            restart_payload = json.loads(response.read().decode("utf-8"))
        assert restart_payload["data"]["previous_process_id"] == initial_process_id

        final_health = wait_for_gateway_json(
            health_url,
            token,
            process,
            lambda payload: (
                isinstance(payload.get("data"), dict)
                and payload["data"].get("process_id") != initial_process_id
            ),
        )
        final_data = final_health["data"]
        assert isinstance(final_data, dict)
        new_process_id = final_data["process_id"]
        assert isinstance(new_process_id, int)
        final_status = wait_for_gateway_json(
            status_url,
            token,
            process,
            lambda payload: isinstance(payload.get("data"), dict)
            and payload["data"].get("state") == "active"
            and payload["data"].get("candidate_ref") is None,
        )
        final_status_data = final_status["data"]
        assert isinstance(final_status_data, dict)
        assert final_status_data["restart_required"] is False
        assert final_status_data["active_revision"] == pending_data["pending_revision"] + 1
        assert candidate_ref not in {final_status_data.get("candidate_ref")}
        replayed_gateway_events = read_gateway_json(gateway_events_url, token)
        replayed_gateway_data = replayed_gateway_events["data"]
        assert isinstance(replayed_gateway_data, dict)
        assert {
            event["event_id"]
            for event in replayed_gateway_data["events"]
            if isinstance(event, dict)
            and event.get("event_id") in gateway_candidate_event_ids
        } == gateway_candidate_event_ids
        promoted_gateway_events = read_gateway_json(
            f"{gateway_events_url}?after={gateway_event_cursor}",
            token,
        )
        promoted_gateway_data = promoted_gateway_events["data"]
        assert isinstance(promoted_gateway_data, dict)
        assert any(
            isinstance(event, dict)
            and event.get("candidate_id") == candidate_id
            and event.get("result") == "applied"
            for event in promoted_gateway_data["events"]
        )

        database = sqlite3.connect(
            boxteam_home / "state" / "gateway" / "gateway.sqlite"
        )
        try:
            snapshot = database.execute(
                "SELECT active_revision, promoted_generation "
                "FROM config_active_snapshot WHERE config_domain = 'gateway'"
            ).fetchone()
            pending_record = database.execute(
                "SELECT state FROM config_pending_candidate "
                "WHERE config_domain = 'gateway' AND candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            assert pending_record == ("active",)
            intent_record = database.execute(
                "SELECT state, target_generation FROM gateway_restart_intent "
                "WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            assert intent_record is not None
            assert intent_record[0] == "active"
            assert snapshot == (pending_data["pending_revision"] + 1, intent_record[1])
            registry_metadata_record = database.execute(
                "SELECT payload_json FROM gateway_config "
                "WHERE config_key = 'workspace_registry_meta'"
            ).fetchone()
            assert registry_metadata_record is not None
            registry_metadata = json.loads(str(registry_metadata_record[0]))
            assert registry_metadata["runtime_generation"] == intent_record[1]
            claim_count = database.execute(
                "SELECT COUNT(*) FROM config_apply_claim "
                "WHERE config_domain = 'gateway'"
            ).fetchone()
            assert claim_count == (0,)
            journal = database.execute(
                "SELECT state FROM config_apply_journal "
                "WHERE config_domain = 'gateway' AND candidate_id = ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (candidate_id,),
            ).fetchone()
            assert journal == ("committed",)
            generations = database.execute(
                "SELECT loaded_source, state, listener_state "
                "FROM gateway_runtime_generation"
            ).fetchall()
            assert ("pending", "active", "serving") in generations
        finally:
            database.close()

        # 新 generation 已接管监听时，旧进程仍可能处于连接排空阶段。
        # 沿用 Launcher 的 10 秒退出期限，等待真实完成记录而非固定睡眠。
        shutdown_deadline = time.monotonic() + 10
        while True:
            stdout_file.flush()
            stderr_file.flush()
            log_text = (
                stdout_path.read_text(encoding="utf-8")
                + stderr_path.read_text(encoding="utf-8")
            )
            if f"Finished server process [{initial_process_id}]" in log_text:
                break
            if time.monotonic() >= shutdown_deadline:
                raise TimeoutError(f"旧 Gateway 未在 Launcher 退出期限内结束: pid={initial_process_id}")
            time.sleep(0.05)
        assert f"Started server process [{initial_process_id}]" in log_text
        assert f"Started server process [{new_process_id}]" in log_text
        assert f"Finished server process [{initial_process_id}]" in log_text
        assert log_text.count("启动工作区后端:") == backend_starts_before_handoff
        persisted_gateway_log = gateway_log.read_text(encoding="utf-8")
        assert persisted_gateway_log.count(f"Started server process [{initial_process_id}]") == 1
        assert persisted_gateway_log.count(f"Started server process [{new_process_id}]") == 1
        assert persisted_gateway_log.count("启动工作区后端:") == backend_starts_before_handoff
        persisted_launcher_log = launcher_log.read_text(encoding="utf-8")
        assert "启动工作区后端:" not in persisted_launcher_log
        assert f"service=launcher pid={process.pid} runtime_instance_id=" in persisted_launcher_log
        gateway_instance_ids = []
        for gateway_pid in (initial_process_id, new_process_id):
            identities = set(re.findall(
                rf"service=gateway pid={gateway_pid} runtime_instance_id=([0-9a-f]+)",
                persisted_gateway_log,
            ))
            assert len(identities) == 1, (gateway_pid, identities)
            assert re.search(
                rf"service=gateway pid={gateway_pid} runtime_instance_id=[0-9a-f]+ logger=uvicorn.error Started server process \[{gateway_pid}\]",
                persisted_gateway_log,
            )
            gateway_instance_ids.append(identities.pop())
        assert gateway_instance_ids[0] != gateway_instance_ids[1]
        with httpx.Client(timeout=5, trust_env=False) as client:
            control_url = f"http://127.0.0.1:{port}/api/gateway/internal/runtime-logging"
            headers = {"X-Local-Token": token}
            current = client.get(control_url, headers=headers).json()["data"]
            assert current["pid"] == new_process_id
            assert current["runtime_instance_id"] != logging_states["gateway"]["runtime_instance_id"]
            stale = {"runtime_instance_id": logging_states["gateway"]["runtime_instance_id"],
                         "expected_revision": None, "revision": "stale-generation", "level": "critical", "pretty": False}
            assert client.post(control_url, headers=headers, json=stale).status_code == 409
            assert client.get(control_url, headers=headers).json()["data"] == current
            targets = client.get(f"http://127.0.0.1:{port}/api/gateway/workspaces", headers=headers).json()["data"]["items"]
            target = next(item for item in targets if item["active"])
            retained_logs = {}
            backend_url = f"{target['services']['workspace_api']['local_url'].rstrip('/')}/api/v1/internal/runtime-logging"
            state = client.get(backend_url, headers=headers).json()["data"]
            assert state == logging_states["backend"] | {"applied_revision": current["applied_revision"]}
            sink = state["log_sink"]
            path = Path(sink["path"])
            assert str(path.stat().st_ino) == sink["inode"]
            assert not path.with_name(path.name + ".1").exists()
            retained_logs["backend"] = state
            (artifacts / "retained-process-logs.json").write_text(json.dumps(retained_logs, indent=2) + "\n")
        assert "logger=uvicorn.error" in persisted_gateway_log
        assert gateway_log.stat().st_ino == gateway_log_identity
        assert not gateway_log.with_name(gateway_log.name + ".1").exists()
    finally:
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        stdout_file.close()
        stderr_file.close()
