"""模型按真实 SessionThread/ModelCall 精确回放；关闭使用真实 Gateway、PTY 与 Chromium。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing
from pathlib import Path

import httpx
import pytest
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract

from app.core.workspace_identity import read_workspace_id
from app.testing.model_stream import ModelStreamCassette, load_cassette
from configs.runtime import read_jsonc_object, validate_config_document_payload
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
    wait_for_developer_tools_plugins,
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)


def _active_group_members(groups: set[int]) -> dict[int, tuple[int, str]]:
    """只观察已登记服务组的活进程，保留 PID 实例用于失败时精确回收。"""
    result: dict[int, tuple[int, str]] = {}
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
        except FileNotFoundError:
            continue
        group = int(fields[2])
        if group in groups and fields[0] not in {"Z", "X"}:
            pid = int(path.name)
            try:
                assert os.getpgid(pid) == group
            except ProcessLookupError:
                continue
            result[pid] = (group, fields[19])
    return result


@pytest.fixture(scope="module", params=["responses", "chat_completions"])
def model_protocol(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(scope="module")
def integration_workspace_root_path(
    integration_workspace_root_path: str, model_protocol: str,
) -> str:
    # 每种协议独立初始化业务状态，避免上个替身的 active 配置快照跨参数复用。
    workspace = Path(integration_workspace_root_path)
    reset_gateway_persistent_state(workspace_root=workspace)
    state = workspace / ".bkyd"
    if state.exists():
        shutil.rmtree(state)
    return str(workspace)


@pytest.fixture
def shutdown_cassette(model_protocol: str) -> ModelStreamCassette:
    directory = "openai_responses" if model_protocol == "responses" else "openai_chat"
    return load_cassette(
        Path.cwd() / "tests/fixtures/model_stream/handwritten" / directory / "basic-text.json"
    )


@pytest.fixture
def shutdown_replay(request: pytest.FixtureRequest) -> Iterator[ModelStreamReplay]:
    context = TestRunContext.from_test_file(Path(request.node.path))
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="gateway-shutdown-drains-real-resource-owners",
    ) as replay:
        yield replay


@pytest.fixture
def shutdown_environment(
    request: pytest.FixtureRequest, integration_workspace_config_path: str, integration_workspace_root_path: str,
    shutdown_cassette: ModelStreamCassette, model_protocol: str,
) -> Iterator[dict[str, str]]:
    config_path = Path(integration_workspace_config_path)
    before = config_path.read_bytes()
    config = read_jsonc_object(config_path)
    workspace_settings = config["settings"]["workspace"]
    primary = workspace_settings["llm"]["providers"]["primary"]
    target_profile = "provider.primary" if model_protocol == "chat_completions" else "provider.backup_3"
    target_options = config["profiles"][target_profile]["settings"]["model_options"]
    endpoint_suffix = "/responses" if model_protocol == "responses" else "/chat/completions"
    config["profiles"]["provider.primary"]["settings"]["model_options"].update({
        "endpoint": shutdown_cassette.interactions[0].request.url.removesuffix(endpoint_suffix),
        "api_key": "",
        "api_mode": target_options["api_mode"],
    })
    primary["models"] = {"default": {"model": shutdown_cassette.metadata["model"], "config_ref": "context:provider/primary"}}
    workspace_settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(21)}"
    validate_config_document_payload(config, schema=read_jsonc_object(Path.cwd() / "configs/workspace_schema.jsonc"))
    with ExitStack() as lifetime:
        lifetime.callback(config_path.write_bytes, before)
        config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2))
        temporary = Path(integration_workspace_root_path).parent / "runtime/tmp"
        temporary.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY)
        lifetime.callback(os.close, descriptor)
        short_path = f"/proc/{os.getpid()}/fd/{descriptor}"
        assert Path(short_path).resolve() == temporary
        yield {"TMPDIR": short_path, "TMP": short_path, "TEMP": short_path}


@pytest.mark.skipif(sys.platform != "linux", reason="该集成验收使用 Linux /proc 核实 PID 与目录 fd")
@pytest.mark.asyncio
async def test_non_preserve_gateway_shutdown_drains_resources_before_auxiliary_exit(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
    shutdown_environment: dict[str, str], shutdown_replay: ModelStreamReplay,
    shutdown_cassette: ModelStreamCassette, model_protocol: str,
    prepared_developer_tools_package: Path,
) -> None:
    workspace = Path(integration_workspace_root_path)
    output = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    output.mkdir(parents=True, exist_ok=True)
    ports = integration_ports_for_file(Path(request.node.path))
    backyard_home = Path(os.environ["BACKYARD_HOME"])
    seed_developer_tools_package(prepared_developer_tools_package, backyard_home)
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=ports.port(21),
        backyard_home=backyard_home, artifacts_dir=output,
        extra_env=shutdown_environment | shutdown_replay.environment | {
            "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port(10)),
        },
        asgi_app="tests.support.e2e_control.gateway_app:app",
    )
    before: list[dict[str, object]] = []
    pids: dict[str, int] = {}
    pid_instances: dict[int, str] = {}
    group_members: dict[int, tuple[int, str]] = {}
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=90, trust_env=False,
        ) as client:
            reply = await client.get("/api/gateway/workspaces")
            assert reply.status_code == 200, reply.text
            data = reply.json()["data"]
            gateway_health = await client.get("/api/gateway/health")
            assert gateway_health.status_code == 200, gateway_health.text
            owner = {
                "gateway_id": gateway_health.json()["data"]["gateway_id"],
                "workspace_id": read_workspace_id(workspace),
            }
            assert data["active_workspace"] == owner
            target, = (item for item in data["items"]
                       if (item["gateway_id"], item["workspace_id"]) == (owner["gateway_id"], owner["workspace_id"]))
            assert target["connection_kind"] == "local"
            plugins = await enable_developer_tools_plugins(
                client, gateway_id=owner["gateway_id"], workspace_id=owner["workspace_id"],
                package_version=prepared_developer_tools_package.name, plugin_ids=("terminal", "browser"),
            )
            assert set(plugins) == {"terminal", "browser"}
            assert all(plugin["state"] in {"sleeping", "ready"} for plugin in plugins.values())
            client.headers.update({
                "X-Backyard-Target-Gateway-Id": owner["gateway_id"],
                "X-Backyard-Workspace-Id": owner["workspace_id"],
            })
            health = await client.get("/api/v1/health")
            assert health.status_code == 200, health.text
            pids["workspace_api"] = health.json()["process_id"]
            pid = pids["workspace_api"]
            pid_instances[pid] = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            created = await client.post("/api/v1/sessions", json={"title": "整组关闭集成验收"})
            assert created.status_code == 200, created.text
            session = created.json()["data"]
            sid, thread_id = session["session_id"], session["thread_id"]
            [call_id] = shutdown_replay.control.plan_model_calls(
                sid, thread_id, [
                    {**entry, "protocol": shutdown_cassette.interactions[index].protocol}
                    for index, entry in enumerate(shutdown_cassette.raw["interactions"])
                ],
            )
            sent = await client.post(f"/api/v1/sessions/{sid}/messages", json=with_message_run_operation_id({
                "message": {"content": "只回复就绪"}, "run": {"async": True},
            }))
            assert sent.status_code == 200, sent.text
            job_id = sent.json()["data"]["job_id"]
            deadline = time.monotonic() + 60
            while True:
                job_reply = await client.get(f"/api/v1/jobs/{job_id}")
                assert job_reply.status_code == 200, job_reply.text
                job = job_reply.json()["data"]
                assert job["status"] not in {"failed", "cancelled", "timed_out"}, json.dumps(job, ensure_ascii=False)
                if job["status"] in {"completed", "succeeded"}:
                    break
                assert time.monotonic() < deadline, job
                await asyncio.sleep(0.05)
            observed = json.loads((shutdown_replay.artifacts / f"{call_id}.json").read_text(encoding="utf-8"))
            assert observed["identity"] == {
                "session_id": sid, "thread_id": thread_id, "model_call_id": call_id,
            }
            assert job["thread_id"] == thread_id
            history = await client.get(f"/api/v1/sessions/{sid}/messages")
            assert history.status_code == 200, history.text
            expected_text = "响应文本" if model_protocol == "responses" else "基础回放"
            assert [
                (item["session_id"], item["thread_id"], item["content"])
                for item in history.json()["data"]["items"]
                if item["role"] == "assistant"
            ] == [(sid, thread_id, expected_text)]
            for kind in ("terminal", "browser"):
                for scope in ("thread", "workspace"):
                    reply = await client.post(f"/api/v1/resources/{kind}s", json={
                        "retention_scope": scope,
                        **({"session_id": sid, "thread_id": thread_id} if scope == "thread" else {}),
                    })
                    assert reply.status_code == 200, reply.text
                    resource = reply.json()["data"]
                    assert resource["source_thread"] == ({"session_id": sid, "thread_id": thread_id} if scope == "thread" else None)
                    assert resource["reconciliation_status"] == "verified"
                    before.append(resource)
                ready = await wait_for_developer_tools_plugins(
                    client, gateway_id=owner["gateway_id"], workspace_id=owner["workspace_id"],
                    package_version=prepared_developer_tools_package.name, plugin_ids=(kind,),
                )
                pid = int(ready[kind]["instance"]["process_id"])
                pids[kind] = pid
                pid_instances[pid] = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
            group_members = _active_group_members(set(pids.values()))
            assert set(pids.values()) <= set(group_members)
            (output / "before-shutdown.json").write_text(json.dumps({
                "resources": before, "pids": pids, "group_members": group_members,
            }, indent=2))
        # 默认 lifespan 关闭，不调用 restart-safe 或 preserve，也不主动删除资源。
        await asyncio.to_thread(close_gateway_process, gateway)
        assert gateway.process.returncode == 0
        after = []
        for kind in ("terminal", "browser"):
            records = json.loads((workspace / ".bkyd" / f"{kind}-resources.json").read_text())["records"]
            for original in (item for item in before if item["kind"] == kind):
                record = next(item for item in records if item["resource_id"] == original["resource_id"])
                assert record["reconciliation_status"] == "verified", record
                assert record["source_thread"] == original["source_thread"], record
                assert record["owner_revision"] == original["owner_revision"] + int(original["retention_scope"] == "thread"), record
                assert record["status"] == ("deleted" if original["retention_scope"] == "thread" else "running"), record
                if original["retention_scope"] == "workspace":
                    if kind == "terminal":
                        database = workspace / ".bkyd/terminal-manager/terminals.sqlite"
                        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as connection:
                            row = connection.execute(
                                "SELECT payload FROM terminal_records WHERE terminal_id = ?",
                                (record["resource_id"],),
                            ).fetchone()
                        assert row is not None, record
                        observed = json.loads(row[0])
                    else:
                        node_state = json.loads((workspace / ".bkyd/browser-manager/browsers.json").read_text())
                        observed = next(item for item in node_state["browsers"] if item["browser_id"] == record["resource_id"])
                    assert observed["transport_owner_revision"] == record["owner_revision"], observed
                after.append(record)
        log_root = load_runtime_log_contract().root_for(backyard_home)
        runtime_logs = sorted(log_root.rglob("*.log"))
        assert runtime_logs, f"缺少本次受管进程日志: {log_root}"
        combined = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in [
            output / "gateway.stdout.log", output / "gateway.stderr.log", *runtime_logs,
        ])
        assert "Application shutdown failed" not in combined
        assert "ConnectionRefusedError" not in combined
        for pid in pids.values():
            assert not Path(f"/proc/{pid}").exists(), f"关闭后 owned PID 仍存在: {pid}"
        survivors = _active_group_members(set(pids.values()))
        assert survivors == {}, f"关闭后 owned process group 仍有活进程: {survivors}"
        (output / "after-shutdown.json").write_text(json.dumps({
            "resources": after, "pids": pids, "group_members": survivors,
        }, indent=2))
    finally:
        # 优雅关闭只测一次。失败后即使 Gateway 已非零退出，也收回已登记的进程并保留原失败。
        with ExitStack() as cleanup:
            if gateway.process.poll() != 0:
                cleanup.callback(close_gateway_process, gateway, force=True)
            for pid, started in pid_instances.items():
                try:
                    actual = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
                except FileNotFoundError:
                    continue
                assert actual == started, f"owned group leader 已被替换，拒绝清理: {pid}"
            group_members.update(_active_group_members(set(pids.values())))
            # 只回收健康握手登记的同一 PID 实例。
            for pid, (group, started) in group_members.items():
                try:
                    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
                except FileNotFoundError:
                    continue
                if fields[19] == started and fields[0] not in {"Z", "X"} and os.getpgid(pid) == group:
                    os.killpg(group, 9)
