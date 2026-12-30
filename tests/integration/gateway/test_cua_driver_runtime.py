"""在独立 X11 环境中经 Gateway、原工作区注册及真实 Thread 观察测试窗口。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import select
import shutil
import subprocess
import sys
import time
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import commentjson
import httpx
import psutil
import pytest

from app.gateway.runtime.ssh_process import start_ssh_tunnel_process
from app.gateway.service_types import LocalForwardSpec
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式构建装具
)
from tests.integration.gateway.test_cua_driver_package import _BUILD, _PACKAGE
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.api_waiters import wait_for_job_done, wait_for_workspace_ready
from tests.support.communication.federation import open_local_ssh
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.mcp.approvals import (
    approval_plan as approval_plan,  # noqa: PLC0414 - 注册回放
)
from tests.support.mcp.approvals import (
    read_approvals as read_approvals,  # noqa: PLC0414 - 真实工具审批入口
)
from tests.support.mcp.approvals import (
    registration_invoker as registration_invoker,  # noqa: PLC0414 - 同一执行预检与提交
)
from tests.support.mcp.gateway_scope import sibling_mcp_workspace
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 真实 HTTP MCP 装具
)
from tests.support.mcp.plugin_lifecycle import _publish
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import install_plugin_async, native_plugin_target
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="首版桌面装具仅核验 X11")


@pytest.fixture
def workbench(request, monkeypatch, mcp_plugin_vision):
    if not mcp_plugin_vision:
        return None
    assets = source_workbench_assets(request, os.getenv("BACKYARD_MCP_UI_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "CUA 工作台验收需要 Chromium"

    async def run(case, step, **details):
        context = case.context
        fixture = {"step": step, "baseUrl": str(case.client.base_url), "gatewayId": case.gateway_id,
                   "workspaceId": case.workspace_id, **details}
        with chromium_temporary_environment(context.runtime_root_for_node("cua-browser") / step) as temp:
            result = await asyncio.to_thread(subprocess.run, ["node", "tests/integration/clients/web/cua_driver.mjs"],
                # 观察端无须访问目标桌面总线，避免 Chromium 在目标侧启动 Portal 和 FUSE 挂载。
                env={**os.environ, **temp, "DBUS_SESSION_BUS_ADDRESS": "disabled:",
                     "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
                     "BACKYARD_BROWSER_ARTIFACTS": str(context.artifacts_dir),
                     "BACKYARD_BROWSER_FIXTURE": json.dumps(fixture)}, text=True, capture_output=True, timeout=100)
        log = result.stdout + result.stderr
        (context.artifacts_dir / f"{step}.log").write_text(log, encoding="utf-8")
        assert result.returncode == 0, log

    return run


@pytest.fixture
def isolated_desktop(tmp_path: Path, monkeypatch, mcp_plugin_vision, request):
    """只把新建显示、认证文件与会话总线交给这次 Gateway 进程树。"""
    with ExitStack() as stack:
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "AT_SPI_BUS_ADDRESS", "DBUS_SESSION_BUS_ADDRESS"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("XAUTHORITY", str(tmp_path / "xauth"))
        runtime = os.open(tmp_path, os.O_DIRECTORY)
        stack.callback(os.close, runtime)
        monkeypatch.setenv("XDG_RUNTIME_DIR", f"/proc/{os.getpid()}/fd/{runtime}")
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        log = stack.enter_context((tmp_path / "display.log").open("wb"))

        def start(*cmd, stdout=subprocess.PIPE):
            process = stack.enter_context(subprocess.Popen(cmd, stdout=stdout, stderr=log,
                env={**os.environ, "HOME": str(tmp_path)}))
            stack.callback(process.terminate)
            return process

        def first_line(process):
            assert select.select([process.stdout], [], [], 5)[0]
            answer = process.stdout.readline().decode().strip()
            assert answer, (tmp_path / "display.log").read_text()
            return answer

        def run(*cmd):
            return subprocess.check_output(cmd, text=True, timeout=8).strip()

        cookie = secrets.token_hex(16)
        run("xauth", "add", ":65534", "MIT-MAGIC-COOKIE-1", cookie)
        display = start("Xvfb", "-displayfd", "1", "-noreset", "-nolisten", "tcp", "-auth", os.environ["XAUTHORITY"])
        monkeypatch.setenv("DISPLAY", f":{int(first_line(display))}")
        run("xauth", "add", os.environ["DISPLAY"], "MIT-MAGIC-COOKIE-1", cookie)
        bus = start("dbus-daemon", "--session", "--nofork", "--print-address=1")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", first_line(bus))
        run("gdbus", "call", "--session", "--dest", "org.a11y.Bus", "--object-path", "/org/a11y/bus",
            "--method", "org.a11y.Bus.GetAddress")
        wm = start("openbox", "--sm-disable")
        for _ in range(100):
            if "window id #" in run("xprop", "-root", "_NET_SUPPORTING_WM_CHECK"):
                break
            assert wm.poll() is None, (tmp_path / "display.log").read_text()
            time.sleep(0.05)
        else:
            pytest.fail("独立 Xvfb 的窗口管理器未就绪")
        targets = []
        for y in ([100] if mcp_plugin_vision else [100, 400]):
            title = "Cua-" + secrets.token_hex(8)
            receipts = tmp_path / f"receipts-{y}.txt"
            limit = [str(request.param)] if hasattr(request, "param") else []
            window = start(sys.executable, "tests/integration/gateway/cua_window.py", title, str(receipts), *limit)
            wid = run("xdotool", "search", "--sync", "--onlyvisible", "--name", title)
            run("xdotool", "windowmove", wid, "40", str(y))
            targets.append((title, {"pid": window.pid, "window_id": int(wid)}, receipts))
        user_title = "Foreground-" + secrets.token_hex(8)
        user = start(sys.executable, "tests/integration/gateway/cua_window.py", user_title, str(tmp_path / "user.txt"))
        user_id = run("xdotool", "search", "--sync", "--onlyvisible", "--name", user_title)
        run("xdotool", "windowmove", user_id, "650", "100", "windowactivate", "--sync", user_id)
        assert first_line(user) == "focus-in"
        events = tmp_path / "input.log"
        watcher = start("stdbuf", "-oL", "xinput", "test-xi2", "--root",
                        stdout=stack.enter_context(events.open("wb")))
        core = {run("xinput", "list", "--id-only", "Virtual core " + kind) for kind in ("pointer", "keyboard")}
        # 先在隔离显示的根窗口主动移动一次，以实际事件确认观察已经开始。
        for i in range(100):
            assert watcher.poll() is None
            run("xdotool", "mousemove", str(8 + i % 2), "8")
            time.sleep(0.03)
            if "(Motion)" in events.read_text():
                break
        else:
            pytest.fail("XInput 未观测到隔离桌面的校准事件")
        offset = events.stat().st_size
        pointer = run("xdotool", "getmouselocation")

        def verify_background(artifacts):
            assert watcher.poll() is None and user.poll() is None
            assert run("xdotool", "getactivewindow") == user_id
            assert run("xdotool", "getmouselocation") == pointer
            assert not select.select([user.stdout], [], [], 0)[0], "前台窗口收到按键或丢失焦点"
            trace = events.read_bytes()
            (artifacts / "input.log").write_bytes(trace)
            changes = re.findall(r"EVENT type \d+ \((\w+)\)\s+device: (\d+)", trace[offset:].decode())
            assert not [(event, source) for event, source in changes
                        if source in core and event.endswith(("Motion", "Press", "Release"))]

        yield targets, verify_background


async def _install_desktop(case, tmp_path, kind="archive"):
    archive = tmp_path / f"cua-{kind}.zip"
    await asyncio.to_thread(subprocess.run, ["bun", "--no-env-file", "-e", _BUILD, kind, sys.executable,
                    json.dumps(native_plugin_target("python")), str(archive)], check=True, timeout=300)
    return await install_plugin_async(lambda path, body: case.client.post(path, json=body),
                                      gateway_id=case.gateway_id, path=str(archive))


async def _enable(case, tmp_path, workbench=None):
    client = case.client
    package = await _install_desktop(case, tmp_path)
    target = {"gateway_id": case.gateway_id}
    identity = {"package_id": _PACKAGE, "plugin_id": "desktop", "package_version": package.artifact.package_version}
    path = "/api/gateway/config/sources/gateway_mutable_override"

    async def preview_setting(key: str, allow: bool | None, binding=identity):
        doc = (await client.get(path)).raise_for_status().json()["data"]
        source = commentjson.loads(doc["jsonc"])
        plugins = source.setdefault("settings", {}).setdefault("gateway", {}).setdefault("plugins", {})
        plugins["runtime"] = {"entries": [{**binding, "enabled": True}]}
        if allow is not None:
            plugins["configuration"] = {"values": {_PACKAGE: {"desktop": {"allow_foreground_control": allow}}}}
        intent = {**target, "source_key": "gateway_mutable_override", "jsonc": json.dumps(source),
                  "base_file_digest": doc["file_digest"], "base_layer_revision": doc["layer_revision"],
                  "base_layer_digest": doc["layer_digest"], "expected_active_revision": doc["active_revision"],
                  "expected_active_digest": doc["active_digest"], "idempotency_key": key}
        (await client.post(path + "/preflight", json=intent)).raise_for_status()
        return intent

    async def activate(key, allow, binding=identity):
        if workbench and allow is not None:
            await workbench(case, key, allow=allow)
        else:
            intent = await preview_setting(key, allow, binding)
            assert (await client.put(path, json=intent)).raise_for_status().json()["data"]["edit"]["state"] == "active"
        status = (await client.post("/api/gateway/service-plugins/status", json=target)).raise_for_status().json()["data"]
        slot, = [s for s in status["plugins"] if s["binding"]["package_id"] == _PACKAGE]
        assert slot["state"] == "ready", slot
        return psutil.Process(slot["instance"]["process_id"])

    process = await activate("enable-cua", None)
    assert not process.children(recursive=True)
    return package, identity, process, preview_setting, activate


def _reply(key: str, tool: str | None = None, arguments=None):
    if tool:
        args = {"tool_ids": ["mcp__desktop__" + key]} if tool == "search_tools" else {
            "tool_name": "mcp__desktop__" + tool, "arguments": arguments,
        }
        delta = {"tool_calls": [{"id": key, "type": "function", "function": {
            "name": "search_tools" if tool == "search_tools" else "invoke_extension_tool",
            "arguments": json.dumps(args)}}]}
    else:
        delta = {"content": "核验完成"}
    return build_cassette(asset_id=key.replace("_", "-"), model="mcp-plugin-model",
        url="https://provider.invalid/v1/chat/completions", frames=chat_completion_frames(
            response_id=f"chatcmpl-{key}", model="mcp-plugin-model", deltas=({"role": "assistant", **delta},),
            finish_reason="tool_calls" if tool else "stop")).raw["interactions"][0]


def _control_reference(tree, window, role):
    assert f'window_id={window["window_id"]} pid={window["pid"]}' in tree
    index, = re.findall(r"\[(\d+)\] " + re.escape(role), tree)
    revision, = re.findall(r"ui_tree_revision=(\d+)", tree)
    token, = re.findall(r"\bs[0-9a-f]+:" + index + r"\b", tree)
    return {**window, "element_token": token, "ui_tree_revision": int(revision)}


def _request_messages(case, call):
    return json.loads((case.replay.artifacts / f"{call}.json").read_bytes())["request"]["messages"]


def _tool_text(messages, key):
    response, = [m for m in messages if m.get("tool_call_id") == key]
    return "\n".join(block["text"] for block in response["content"] if block["type"] == "text")


async def _exercise(case, target_window, mcp_plugin_vision, paired=None, *, loss=None, revoke=False,
                    foreground=False, partial=False):
    client = case.client
    title, window, receipts = target_window
    session = await create_session(client, "桌面核验")
    thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    control = case.replay.control
    text = "CuaInput-" + secrets.token_hex(6)

    def plan(*steps):
        return control.plan_model_calls(session, thread, list(steps))[-1]

    if foreground:
        final = plan(_reply("click", "search_tools"), _reply("foreground", "click", {
            "scope": "desktop", "button": "none", "delivery_mode": "foreground", "x": 10, "y": 20,
        }), _reply("done"))
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "请求目标电脑将系统指针移动到 10,20。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        job_id = response.raise_for_status().json()["data"]["job_id"]
        await wait_for_job_done(client, job_id)
        assert (await client.get(f"/api/v1/jobs/{job_id}/approvals")).raise_for_status().json()["data"] == []
        reason = _tool_text(_request_messages(case, final), "foreground")
        assert "目标电脑已关闭「允许控制系统鼠标及前台窗口」" in reason, reason
        return {"session": session, "thread": thread, "job": job_id, "reason": reason}

    phase = "model.response_ready"
    checkpoint = plan(_reply("list_windows", "search_tools"), _reply("list", "list_windows", {}),
                      _reply("get_window_state", "search_tools"), _reply("before", "get_window_state", window),
                      _reply("set_value", "search_tools"))
    control.arm(checkpoint, phase)
    start = time.perf_counter()
    instruction = "只复查，不提交" if partial else "点击一次提交并复查"
    response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
        "message": {"content": f"读取 {title}，输入 {text} 后{instruction}。"},
        "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    job = response.raise_for_status().json()["data"]["job_id"]
    # 在原模型回放的阶段屏障读取当次请求，只为未来调用安排结果，旧响应与真实工具参数不改写。
    for key, action, role in (("before", "set_value", 'text "Message"'), ("typed", "click", 'push button "Submit"')):
        current = checkpoint
        try:
            await asyncio.to_thread(control.acknowledged, current, phase, 45)
            messages = _request_messages(case, current)
            assert title in _tool_text(messages, "list")
            tree = _tool_text(messages, key)
            params = _control_reference(tree, window, role)
            if paired:
                async with asyncio.timeout(45):
                    await paired.wait()
            if action == "set_value":
                checkpoint = plan(_reply("input", action, {**params, "value": text}),
                                  _reply("typed", "get_window_state", window),
                                  _reply("done") if partial else _reply("click", "search_tools"))
                if partial:
                    break
                control.arm(checkpoint, phase)
            else:
                assert text in tree and "confirmed" in _tool_text(messages, "input")
                if revoke:
                    (case.context.artifacts_dir / "gateway-b/revoke-image").touch()
                    checkpoint = plan(_reply("protected", "get_window_state", window),
                                      _reply("submit", action, params), _reply("done"))
                elif loss:
                    checkpoint = plan(_reply("submit", action, params), _reply("done"))
                    stage, plugin = loss
                    if stage == "transport":
                        (case.context.artifacts_dir / "gateway-b/drop-click").touch()
                    else:
                        victim, = [proc for proc in plugin.children(recursive=True)
                                   if proc.name() == "cua-driver" and stage in proc.cmdline()]
                else:
                    checkpoint = plan(_reply("submit", action, params), _reply("after", "get_window_state", window), _reply("done"))
        finally:
            control.release(current, phase)
    if loss and stage != "transport":
        async with asyncio.timeout(20):
            while not receipts.exists() or not receipts.stat().st_size:
                await asyncio.sleep(0.001)
        victim.kill()
    await wait_for_job_done(client, job)
    assert (await client.get(f"/api/v1/jobs/{job}/approvals")).raise_for_status().json()["data"] == []
    messages = _request_messages(case, checkpoint)
    if partial:
        actual, = receipts.with_suffix(".changes").read_text().splitlines()
        assert actual == text[:2] and not receipts.exists()
        receipt = _tool_text(messages, "input")
        assert "effect: suspected_noop" in receipt and f"Read back '{actual}'" in receipt, receipt
        assert f'value="{actual}"' in _tool_text(messages, "typed")
        return {"session": session, "thread": thread, "job": job, "receipt": receipt, "actual": actual}
    if revoke:
        observation, = [m for m in messages if m.get("tool_call_id") == "protected"]
        command, = [m for m in messages if m.get("tool_call_id") == "submit"]
        assert json.loads(observation["content"])["result"]["code"] == "mcp_outcome_unknown"
        assert not receipts.exists() and "Clicked" not in str(command)
        return {"session": session, "thread": thread, "observation": observation, "command": command}
    submitted, = receipts.read_text().splitlines()
    value, receipt = submitted.split()
    assert value == text
    if loss:
        submitted_tool, = [m for m in messages if m.get("tool_call_id") == "submit"]
        failure = json.loads(submitted_tool["content"])["result"]
        assert failure["code"] == "mcp_outcome_unknown" and failure["effect"] == "unknown"
        assert failure["retryable"] is False and failure["tool_name"] == "mcp__desktop__click"
        assert failure["recovery"] == "verify_remote_state_before_new_action"
        return {"session": session, "thread": thread, "input": text, "receipt": receipt, "stage": stage, "failure": failure}
    assert receipt in _tool_text(messages, "after")
    assert "Clicked" in _tool_text(messages, "submit")
    images = [block for message in messages if isinstance(message.get("content"), list)
              for block in message["content"] if block.get("type") == "image_url"]
    if mcp_plugin_vision:
        assert images and "after" in str(messages[-1]["content"][0])
        prefix, payload = images[-1]["image_url"]["url"].split(",", 1)
        assert prefix == "data:image/png;base64"
        (case.context.artifacts_dir / "window.png").write_bytes(base64.b64decode(payload, validate=True))
    else:
        assert not images
    return {"workspace": case.workspace_id, "session": session, "thread": thread, "receipt": receipt,
            "window": window, "turn_seconds": time.perf_counter() - start}


async def _connected(client, catalog):
    operations = "/api/v1/mcp/connection-operations"
    operation, = (await client.get(operations)).raise_for_status().json()["data"]
    async with asyncio.timeout(12):
        while operation["status"] in ("pending", "verifying"):
            operation = (await client.get(f"{operations}/{operation['operation_id']}",
                                          params={"wait_timeout_ms": 500})).raise_for_status().json()["data"]
    assert operation["status"] == "succeeded", json.dumps(operation, ensure_ascii=False)
    row, = (await client.get(catalog)).raise_for_status().json()["data"]
    assert row["status"] == "ready", json.dumps(row, ensure_ascii=False)
    return row


@pytest.mark.parametrize("mcp_plugin_vision,mcp_plugin_custom_tools", [
    pytest.param(True, [], id="vision"), pytest.param(False, ["connections.manage"], id="text"),
])
async def test_gateway_cua_observation(
    workbench, isolated_desktop, mcp_plugin_case, mcp_plugin_vision, registration_invoker, tmp_path: Path,
):
    case = mcp_plugin_case
    client = case.client
    targets, verify_background = isolated_desktop
    package, identity, process, preview_setting, activate = await _enable(case, tmp_path, workbench)
    target = {"gateway_id": case.gateway_id}
    path = "/api/gateway/config/sources/gateway_mutable_override"
    catalog = "/api/v1/mcp/servers?refresh=false"
    assert (await client.get(catalog)).raise_for_status().json()["data"] == []
    foreground = None
    start = time.perf_counter()
    if workbench:
        await workbench(case, "register", version=package.artifact.package_version)
    else:
        definition = {"transport": "plugin", "enabled": True, "service": {**target, **identity, "service_id": "mcp"}}
        invoke = registration_invoker(client, case.replay, model="mcp-plugin-model")
        session = await create_session(client, "登记已启用的电脑操作服务")
        start = time.perf_counter()
        registered = await invoke(session, 1, {
            "operation": "preview", "action": "register", "server_id": "desktop", "definition": definition,
        }, submit=True)
    row = await _connected(client, catalog)
    assert row["persistent"] is bool(workbench)
    cold = time.perf_counter() - start
    assert {t["remote_name"] for t in row["tools"]} == {"list_windows", "get_window_state", "set_value", "type_text", "click"}
    driver, = [child for child in process.children(recursive=True) if child.name() == "cua-driver"]
    assert "serve" in driver.cmdline()
    assert not any(key.startswith("BACKYARD_") for key in driver.environ())
    if workbench:
        turns = [await _exercise(case, targets[0], mcp_plugin_vision)]
        turn = turns[0]
        await workbench(case, "history", sessionId=turn["session"], threadId=turn["thread"], receipt=turn["receipt"])
    else:
        assert row["created_by"] == "agent" and row["registration_id"] == registered["registration"]["registration_id"]
        assert row["service"] == {**definition["service"], "workspace_id": None}
        foreground = await _exercise(case, targets[0], mcp_plugin_vision, foreground=True)
        assert not targets[0][2].exists()
        async with sibling_mcp_workspace(case) as sibling:
            await _publish(sibling, {"mcp": {"servers": {"desktop": definition}}}, "sibling-desktop")
            second, = (await sibling.client.get(catalog)).raise_for_status().json()["data"]
            assert second["status"] == "ready" and second["connection_ref"] != row["connection_ref"]
            assert second["tools"] == row["tools"]
            paired = asyncio.Barrier(2)
            async with asyncio.TaskGroup() as tasks:
                calls = [tasks.create_task(_exercise(owner, target_window, mcp_plugin_vision, paired))
                         for owner, target_window in zip((case, sibling), targets, strict=True)]
            turns = [call.result() for call in calls]
            assert turns[0]["receipt"] != turns[1]["receipt"]
            assert [p.pid for p in process.children(recursive=True)
                    if p.name() == "cua-driver" and "serve" in p.cmdline()] == [driver.pid]
    verify_background(case.context.artifacts_dir)
    (case.context.artifacts_dir / "desktop.json").write_text(json.dumps({
        "display": os.environ["DISPLAY"], "plugin": process.pid, "driver": driver.pid, "registration_seconds": cold,
        "turns": turns, "vision": mcp_plugin_vision, "digest": package.artifact.digest,
        "registration_id": row["registration_id"], "created_by": row["created_by"], "foreground": foreground,
    }, ensure_ascii=False))
    endpoint = Path(driver.cmdline()[driver.cmdline().index("--socket") + 1])
    assert endpoint.is_socket()
    enabled = await activate("settings-on", True)
    assert not process.is_running() and not driver.is_running() and not endpoint.exists()
    assert not enabled.children(recursive=True)
    assert json.loads(enabled.environ()["BACKYARD_PLUGIN_PARAMETERS"])["allow_foreground_control"] is True
    if not workbench:
        await asyncio.to_thread(case.restart_gateway)
        await wait_for_workspace_ready(client, case.workspace_id)
        assert not enabled.is_running()
        slots = (await client.post("/api/gateway/service-plugins/status", json=target)).raise_for_status().json()["data"]
        current, = [item for item in slots["plugins"] if item["binding"]["package_id"] == _PACKAGE]
        assert current["state"] == "ready"
        enabled = psutil.Process(current["instance"]["process_id"])
        assert json.loads(enabled.environ()["BACKYARD_PLUGIN_PARAMETERS"])["allow_foreground_control"] is True
    stale = await preview_setting("foreground-stale", True)
    disabled = await activate("settings-off", False)
    assert not enabled.is_running() and not disabled.children(recursive=True)
    assert json.loads(disabled.environ()["BACKYARD_PLUGIN_PARAMETERS"])["allow_foreground_control"] is False
    assert (await client.put(path, json=stale)).status_code == 409
    document = (await client.get(path)).raise_for_status().json()["data"]
    values = document["source_effective"]["plugins"]["configuration"]["values"]
    assert values[_PACKAGE]["desktop"]["allow_foreground_control"] is False


@pytest.fixture
async def independent_server(http_schema_endpoint_factory):
    # 先建立外部服务，让工作区完成 MCP session 关闭后再释放它的 HTTP 监听。
    async with http_schema_endpoint_factory("independent") as endpoint:
        yield endpoint


async def test_desktop_absence_does_not_block_other_servers(
    isolated_desktop, independent_server, mcp_plugin_case, monkeypatch, tmp_path: Path,
):
    case = mcp_plugin_case
    client = case.client
    package, identity, plugin, *_ = await _enable(case, tmp_path)
    await _publish(case, {"mcp": {"servers": {
        "desktop": {"enabled": True, "transport": "plugin",
                    "service": {**identity, "gateway_id": case.gateway_id, "service_id": "mcp"}},
        "other": {"enabled": True, "transport": "streamable_http", "url": independent_server.url},
    }}}, "persist-desktop-and-http")

    async def snapshot(phase):
        data = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
        (case.context.artifacts_dir / f"{phase}.json").write_text(json.dumps(data, ensure_ascii=False))
        rows = {server["server_id"]: server for server in data}
        assert rows["other"]["status"] == "ready" and rows["other"]["tools"]
        assert rows["desktop"]["service"]["package_version"] == package.artifact.package_version
        return rows["desktop"]

    initial = await snapshot("initial")
    assert initial["status"] == "ready" and initial["connection_ref"]
    driver, = [proc for proc in plugin.children(recursive=True)
               if proc.name() == "cua-driver" and "serve" in proc.cmdline()]
    endpoint = Path(driver.cmdline()[driver.cmdline().index("--socket") + 1])
    assert endpoint.is_socket()
    driver.kill()
    await asyncio.to_thread(plugin.wait, timeout=15)
    assert not endpoint.exists()
    async with asyncio.timeout(15):
        while (await snapshot("driver-exit"))["connection_ref"] is not None:
            await asyncio.sleep(0.2)
    lost = await snapshot("driver-exit")
    assert lost["status"] == "unavailable" and lost["unavailable_reason"]
    assert not lost["tools"] and "connect" in lost["available_actions"]
    with monkeypatch.context() as env:
        env.delenv("DISPLAY")
        await asyncio.to_thread(case.restart_gateway)
        await wait_for_workspace_ready(client, case.workspace_id)
        offline = await snapshot("offline")
        assert offline["status"] == "unavailable" and "交互桌面" in offline["unavailable_reason"]
        assert "connect" in offline["available_actions"]
        assert not offline["connection_ref"] and not offline["tools"] and offline["persistent"]
        assert await create_session(client, "无桌面普通会话")
    await asyncio.to_thread(case.restart_gateway)
    await wait_for_workspace_ready(client, case.workspace_id)
    restored = await snapshot("restored")
    assert restored["status"] == "ready" and restored["tools"] == initial["tools"]
    assert restored["connection_ref"] and restored["connection_ref"] != initial["connection_ref"]


@pytest.fixture
async def desktop_gateway(isolated_desktop, mcp_plugin_case, tmp_path):
    case = mcp_plugin_case
    workspace = tmp_path / "other"
    workspace.mkdir()
    artifacts = case.context.artifacts_dir / "gateway-b"
    port = integration_ports_for_file(case.context.test_file).port("cua-target")
    gateway = await asyncio.to_thread(start_gateway_process,
        workspace_root=workspace, default_backend_url=None, port=port, bootstrap_workspace=False,
        backyard_home=tmp_path / "target-home", artifacts_dir=artifacts,
        asgi_app="tests.integration.gateway.cua_gateway:desktop_target",
        extra_env={"BACKYARD_TEST_TARGET_HTTP_LOG": str(artifacts / "http.jsonl")})
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
                                     timeout=60, trust_env=False) as client:
            target = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
            assert not (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["items"]
            yield replace(case, client=client, gateway_id=target, workspace_root=workspace)
    finally:
        await asyncio.to_thread(close_gateway_process, gateway)


@pytest.fixture
async def remote_desktop(mcp_plugin_case, desktop_gateway, tmp_path):
    case = mcp_plugin_case
    client = case.client
    remote = desktop_gateway
    _, identity, process, *_ = await _enable(remote, tmp_path)
    slots = (await remote.client.post("/api/gateway/service-plugins/status",
             json={"gateway_id": remote.gateway_id})).raise_for_status().json()["data"]["plugins"]
    slot, = [item for item in slots if item["binding"]["package_id"] == _PACKAGE]
    private = tmp_path / "pairing-key"
    shutil.copyfile(Path.cwd() / "asset/gateway_ssh/backyard_gateway_e2e_ed25519", private)
    private.chmod(0o600)
    for name in ("first", "second"):
        response = await client.post("/api/gateway/remote-gateways", json={
            "name": name, "host": "127.0.0.1", "port": 22, "username": "cua-" + name,
            "private_key_path": str(private), "remote_gateway_port": remote.client.base_url.port,
        })
        assert response.status_code == 200, response.text
    directory = (await client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]
    choices = {item["name"]: item for item in directory["items"] if item["gateway_id"] == remote.gateway_id}
    assert set(choices) == {"first", "second"}
    route = {k: choices["second"][k] for k in ("gateway_connection_id", "registration_id")}
    route["instance_id"] = slot["instance"]["instance_id"]
    base = "/api/v1/mcp/registrations"
    catalog = "/api/v1/mcp/servers?refresh=false"
    service = {**identity, "gateway_id": remote.gateway_id, "service_id": "mcp"}
    intent = {"action": "register", "persistent": True, "server_id": "desktop", "operation_id": "remote-desktop",
              "target": (await client.get(catalog)).raise_for_status().json()["target"],
              "definition": {"transport": "plugin", "enabled": True, "service": service}}
    missing = await client.post(base + "/preview", json=intent)
    assert missing.status_code == 409 and "跨端 MCP 登记需要明确" in missing.text, missing.text
    intent["service_route"] = route
    preview = await client.post(base + "/preview", json=intent)
    assert preview.status_code == 200, preview.text
    intent["preview_id"] = preview.json()["data"]["preview_id"]
    wrong = {**route, "registration_id": choices["first"]["registration_id"]}
    assert (await client.post(base, json={**intent, "service_route": wrong})).status_code == 409
    assert not process.children(recursive=True)
    return process, choices, route, service, intent


@pytest.mark.parametrize("mcp_gateway_app", ["tests.integration.gateway.cua_gateway:app"])
async def test_remote_desktop_uses_selected_registration(
    workbench, isolated_desktop, mcp_plugin_case, desktop_gateway, remote_desktop, mcp_plugin_vision,
):
    case, remote = mcp_plugin_case, desktop_gateway
    client = case.client
    catalog = "/api/v1/mcp/servers?refresh=false"
    process, choices, route, service, _ = remote_desktop
    await workbench(case, "register", remote=route, cdp=integration_ports_for_file(case.context.test_file).port("cua-cdp"))
    row = await _connected(client, catalog)
    assert row["service"] == {**service, "workspace_id": None}
    targets, verify = isolated_desktop
    turn = await _exercise(case, targets[0], mcp_plugin_vision)
    verify(case.context.artifacts_dir)
    driver, = [p for p in process.children(recursive=True) if p.name() == "cua-driver" and "serve" in p.cmdline()]
    (case.context.artifacts_dir / "remote.json").write_text(json.dumps({
        "source": case.gateway_id, "destination": remote.gateway_id, "turn": turn, "route": route,
        "driver": driver.pid, "connection_ref": row["connection_ref"],
    }))
    # 断开后固定原路重连。移除原登记时，另一条可用连接不得接手。
    operations = "/api/v1/mcp/connection-operations"

    async def operate(key, action, **kwargs):
        intent = {"operation_id": key, "server_id": "desktop", "action": action, **kwargs}
        current = (await client.post(operations, json=intent)).raise_for_status().json()["data"]
        async with asyncio.timeout(20):
            while current["status"] in ("pending", "verifying"):
                current = (await client.get(f"{operations}/{key}",
                    params={"wait_timeout_ms": 500})).raise_for_status().json()["data"]
        return current

    assert (await operate("close-desktop", "disconnect"))["status"] == "succeeded"
    assert (await operate("resume-desktop", "connect", service_route=route))["status"] == "succeeded"
    resumed = await _connected(client, catalog)
    assert resumed["connection_ref"] != row["connection_ref"] and resumed["tools"] == row["tools"]
    assert (await operate("close-resumed", "disconnect"))["status"] == "succeeded"
    (await client.delete("/api/gateway/remote-gateways/" + route["gateway_connection_id"])).raise_for_status()
    stale = await operate("revoked-desktop", "connect", service_route=route)
    assert stale["status"] == "failed" and stale["error_message"], stale
    disconnected, = (await client.get(catalog)).raise_for_status().json()["data"]
    assert disconnected["connection_ref"] is None and disconnected["tools"] == []
    alternate = {**route, **{k: choices["first"][k] for k in ("gateway_connection_id", "registration_id")}}
    assert (await operate("select-alternate", "connect", service_route=alternate))["status"] == "succeeded"
    assert (await _connected(client, catalog))["tools"] == row["tools"]


@pytest.mark.parametrize("mcp_gateway_app", ["tests.integration.gateway.cua_gateway:app"])
@pytest.mark.parametrize("stage", ["serve", "mcp", "transport"])
async def test_clicked_receipt_loss(isolated_desktop, mcp_plugin_case, remote_desktop, mcp_plugin_vision, stage):
    case = mcp_plugin_case
    process, _, route, _, intent = remote_desktop
    client = case.client
    (await client.post("/api/v1/mcp/registrations", json=intent)).raise_for_status()
    row = await _connected(client, "/api/v1/mcp/servers?refresh=false")
    targets, verify = isolated_desktop
    turn = await _exercise(case, targets[0], mcp_plugin_vision, loss=(stage, process))
    verify(case.context.artifacts_dir)
    if stage == "transport":
        assert (case.context.artifacts_dir / "gateway-b/drop-click.dropped").exists()
    ledger = ExternalResourceLeaseLedger(state_path=case.workspace_root / ".bkyd/resources.sqlite")
    lease, = ledger.leases_for_resource(row["connection_ref"])
    assert lease.status == "reconcile_required"
    assert (lease.holder_session_id, lease.holder_thread_id) == (turn["session"], turn["thread"])
    marker = case.context.artifacts_dir / "gateway-b/drop-click.restart"
    marker.touch()
    await asyncio.to_thread(case.restart_gateway)
    await wait_for_workspace_ready(client, case.workspace_id)
    restored, = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
    assert restored["status"] == "unavailable" and "重新选择" in restored["unavailable_reason"], restored
    assert restored["connection_ref"] is None and not restored["tools"]
    reopened = ExternalResourceLeaseLedger(state_path=case.workspace_root / ".bkyd/resources.sqlite")
    pending, = reopened.leases_for_resource(row["connection_ref"])
    assert (pending.lease_id, pending.operation_id, pending.status) == (lease.lease_id, lease.operation_id, lease.status)
    assert not marker.with_suffix(".redispatched").exists()
    assert targets[0][2].read_text().splitlines() == [f"{turn['input']} {turn['receipt']}"]
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "unknown.json").write_text(json.dumps({
        **turn, "route": route, "operation": lease.operation_id, "connection": row["connection_ref"],
        "status": lease.status, "submissions": 1, "after_restart": restored["unavailable_reason"],
    }))


@pytest.mark.parametrize("mcp_gateway_app", ["tests.integration.gateway.cua_gateway:app"])
async def test_revoke_before_desktop_image(isolated_desktop, mcp_plugin_case, remote_desktop, mcp_plugin_vision):
    case = mcp_plugin_case
    _, _, _, _, intent = remote_desktop
    (await case.client.post("/api/v1/mcp/registrations", json=intent)).raise_for_status()
    await _connected(case.client, "/api/v1/mcp/servers?refresh=false")
    targets, verify = isolated_desktop
    turn = await _exercise(case, targets[0], mcp_plugin_vision, revoke=True)
    verify(case.context.artifacts_dir)
    target = case.context.artifacts_dir / "gateway-b"
    assert (target / "revoke-image.revoked").exists()
    assert not (target / "revoke-image.leaked").exists()
    assert not (target / "revoke-image.dispatched").exists()
    (case.context.artifacts_dir / "revoke.json").write_text(json.dumps(turn, ensure_ascii=False))


@pytest.fixture
async def reverse_gateway(isolated_desktop, mcp_plugin_case, tmp_path):
    from tests.support.gateway_config import prepare_test_home
    from tests.support.processes.gateway_ssh import build_remote_pair_command

    case = mcp_plugin_case
    ports = integration_ports_for_file(case.context.test_file)
    port = ports.port("cua-target")
    tunnels = ports.port_range("cua-tunnels", count=5)
    home = tmp_path / "desktop-home"
    artifacts = case.context.artifacts_dir / "gateway-b"
    # 两端均使用只读模板的同一 UUID，目标不得把来源请求转交给自己的同名工作区。
    workspace = prepare_communication_workspace(replace(case.context, workspace_root=tmp_path / "desktop"),
                                                ports.port("cua-model"), port)
    async with open_local_ssh(case.context, ports) as ssh:
        config = prepare_test_home(home)
        settings = commentjson.loads(config.read_text())
        settings["settings"]["gateway"]["workspaces"] = [{
            "kind": "remote_gateway", "connection_id": "rgw_cua_test", "name": "CUA",
            "host": ssh.host, "port": ssh.ssh_port, "username": ssh.username, "private_key_path": str(ssh.private_key),
            "remote_gateway_port": case.client.base_url.port, "activate": False,
            "remote_pair_command": build_remote_pair_command(ssh),
        }]
        config.write_text(json.dumps(settings))
        gateway = await asyncio.to_thread(start_gateway_process,
            workspace_root=workspace, default_backend_url=None, port=port, backyard_home=home, artifacts_dir=artifacts,
            asgi_app="tests.integration.gateway.cua_gateway:desktop_target", ssh_tunnel_port_range=(tunnels[0], tunnels[-1]),
            extra_env={"BACKYARD_TEST_TARGET_HTTP_LOG": str(artifacts / "http.jsonl"),
                       "BACKYARD_DEFAULT_BACKEND_PORT": str(ports.port("cua-backend")),
                       "BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE": str(ssh.known_hosts_path)})
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
                                         timeout=60, trust_env=False) as client:
                target = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
                client.headers.update({"X-Backyard-Target-Gateway-Id": target, "X-Backyard-Gateway-Id": target,
                                       "X-Backyard-Workspace-Id": case.workspace_id})
                await wait_for_workspace_ready(client, case.workspace_id)
                yield replace(case, client=client, gateway_id=target, workspace_root=workspace)
        finally:
            await asyncio.to_thread(close_gateway_process, gateway)


async def test_reverse_desktop(workbench, isolated_desktop, mcp_plugin_case, reverse_gateway, mcp_plugin_vision, tmp_path):
    case, remote = mcp_plugin_case, reverse_gateway
    client = case.client
    _, _, process, *_ = await _enable(remote, tmp_path)
    _, _, _, _, activate = await _enable(case, remote.workspace_root)
    source = await activate("source-foreground-on", True)
    assert json.loads(source.environ()["BACKYARD_PLUGIN_PARAMETERS"])["allow_foreground_control"] is True
    assert json.loads(process.environ()["BACKYARD_PLUGIN_PARAMETERS"]).get("allow_foreground_control") in (None, False)
    path = "/api/gateway/service-plugins/reverse-desktop"
    channels = (await client.get(path + "s")).raise_for_status().json()["data"]["items"]
    channel, = [item for item in channels if item["gateway_id"] == remote.gateway_id]
    assert (await client.post(path, json=channel)).status_code == 409
    assert (await client.post(path, json={**channel, "reverse_channel_id": "chan_" + "0" * 24})).status_code == 409

    async def update(allowed):
        choices = (await remote.client.get("/api/gateway/management/gateways")).raise_for_status().json()["data"]["items"]
        entry, = [item for item in choices if item["gateway_id"] == case.gateway_id]
        (await remote.client.put("/api/gateway/remote-gateways/" + entry["gateway_connection_id"] + "/reverse-access",
            json={"expected_revision": entry["reverse_access_revision"], "allowed": allowed})).raise_for_status()

    await update(True)
    binding = (await client.post(path, json=channel)).raise_for_status().json()["data"]
    assert binding["channel"] == channel
    route = {k: channel[k] for k in ("gateway_connection_id", "reverse_channel_id")}
    route.update({k: binding[k] for k in ("instance_id", "registration_id")})
    catalog = "/api/v1/mcp/servers?refresh=false"
    service = {"gateway_id": remote.gateway_id, "package_id": _PACKAGE, "package_version": binding["package_version"],
               "plugin_id": "desktop", "service_id": "mcp"}
    for field in ("instance_id", "registration_id"):
        stale = await client.post("/api/v1/mcp/registrations/preview", json={
            "action": "register", "persistent": False, "server_id": "desktop", "operation_id": "wrong-" + field,
            "target": (await client.get(catalog)).raise_for_status().json()["target"],
            "definition": {"transport": "plugin", "enabled": True, "service": service},
            "service_route": {**route, field: "0" * 32},
        })
        assert stale.status_code == 409 and "原插件实例" in stale.text, stale.text
    assert not process.children(recursive=True)
    await workbench(case, "register", remote=route, cdp=integration_ports_for_file(case.context.test_file).port("cua-cdp"))
    row = await _connected(client, catalog)
    assert row["service"] == {**service, "workspace_id": None}
    targets, verify = isolated_desktop
    turn = await _exercise(case, targets[0], mcp_plugin_vision)
    verify(case.context.artifacts_dir)
    driver, = [p for p in process.children(recursive=True) if p.name() == "cua-driver" and "serve" in p.cmdline()]
    assert not source.children(recursive=True)
    assert (await remote.client.get(catalog)).raise_for_status().json()["data"] == []
    foreground = await _exercise(case, targets[0], mcp_plugin_vision, foreground=True)
    verify(case.context.artifacts_dir)
    targets[0][2].rename(case.context.artifacts_dir / "submitted.txt")
    marker = case.context.artifacts_dir / "gateway-b/revoke-image"

    async def revoke():
        async with asyncio.timeout(90):
            while not marker.with_suffix(".produced").exists():
                await asyncio.sleep(0.02)
            await update(False)
            marker.with_suffix(".revoked").touch()

    async with asyncio.TaskGroup() as group:
        group.create_task(revoke())
        denied = await _exercise(case, targets[0], mcp_plugin_vision, revoke=True)
    assert "原连接" in denied["command"]["content"]
    assert marker.with_suffix(".cancelled").exists()
    assert not marker.with_suffix(".leaked").exists()
    assert not marker.with_suffix(".dispatched").exists()
    assert (await client.post(path, json=channel)).status_code == 409
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "reverse.json").write_text(json.dumps({
        "source": case.gateway_id, "target": remote.gateway_id, "route": route, "driver": driver.pid,
        "turn": turn, "foreground": foreground, "denied": denied,
    }, ensure_ascii=False))


async def test_ssh_backend_cannot_borrow_gateway_desktop(request, tmp_path, isolated_desktop, monkeypatch):
    """SSH 只作测试隧道，产品沿外接 Backend 入口访问，远端没有任何 Gateway。"""
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    ports = integration_ports_for_file(context.test_file)
    entry = ports.port("desktop-entry")
    workspace = prepare_communication_workspace(replace(context, workspace_root=tmp_path / "ssh-workspace"),
                                                ports.port("ssh-model"), entry, fresh_identity=True)
    home = tmp_path / "entry-home"
    forward = LocalForwardSpec("workspace_api", ports.port("ssh-forward"), "127.0.0.1", ports.port("ssh-backend"))
    tunnels = ports.port_range("ssh-gateway-test", count=3)
    async with open_local_ssh(context, ports) as ssh, AsyncExitStack() as stack:
        monkeypatch.setenv("BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE", str(ssh.known_hosts_path))
        tunnel = start_ssh_tunnel_process(host=ssh.host, port=ssh.ssh_port, username=ssh.username,
            private_key_path=ssh.private_key, ssh_config_host=None, forwards=(forward,), log_dir=context.artifacts_dir / "ssh")
        stack.push_async_callback(asyncio.to_thread, tunnel.close)
        gateway = await asyncio.to_thread(start_gateway_process,
            workspace_root=workspace, default_backend_url=forward.local_url, port=entry, backyard_home=home,
            ssh_tunnel_port_range=(tunnels[0], tunnels[-1]), artifacts_dir=context.artifacts_dir / "gateway")
        stack.push_async_callback(asyncio.to_thread, close_gateway_process, gateway)
        client = await stack.enter_async_context(httpx.AsyncClient(base_url=f"http://127.0.0.1:{entry}",
            headers=LOCAL_TOKEN_HEADERS, timeout=60, trust_env=False))
        gateway_id = (await client.get("/api/gateway/health")).raise_for_status().json()["data"]["gateway_id"]
        _, identity, plugin, *_ = await _enable(SimpleNamespace(client=client, gateway_id=gateway_id), tmp_path)
        # 在外接 Backend 首次启动前写入真实桌面服务引用，验证已有绑定不阻断普通会话。
        config = workspace / ".bkyd/workspace.jsonc"
        settings = commentjson.loads(config.read_text())
        settings["settings"]["workspace"]["mcp"] = {"servers": {"desktop": {
            "transport": "plugin", "enabled": True,
            "service": {**identity, "gateway_id": gateway_id, "service_id": "mcp"},
        }}}
        config.write_text(json.dumps(settings))
        backend = await asyncio.to_thread(start_backend_process, workspace_root=str(workspace),
            port=forward.remote_port, log_name="ssh-backend", backyard_home=home, refresh_user_configuration=False,
            artifacts_dir=context.artifacts_dir, env_overrides={"BACKYARD_GATEWAY_URL": str(client.base_url)},
            env_unset=("BACKYARD_GATEWAY_ID", "DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS"))
        stack.push_async_callback(asyncio.to_thread, close_backend_process, backend)
        client.headers.update({"X-Backyard-Workspace-Id": backend.workspace_id, "X-Backyard-Gateway-Id": gateway_id})
        await wait_for_workspace_ready(client, backend.workspace_id)
        target, = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["items"]
        assert target["managed"] is False and target["runtime_action"] == "probe_external_backend"
        legacy = await client.post("/api/gateway/workspaces/ssh", json={})
        assert legacy.status_code == 410 and "SSH 直连" in legacy.text
        checked = await client.post("/api/gateway/remote-gateways/test", json={"connection": {
            "host": ssh.host, "port": ssh.ssh_port, "username": ssh.username, "private_key_path": str(ssh.private_key),
            "remote_gateway_port": forward.remote_port,
        }})
        stages = checked.raise_for_status().json()["data"]["stages"]
        assert [(stage["stage"], stage["status"]) for stage in stages] == [("ssh", "passed"), ("gateway", "failed")], stages
        desktop, = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
        assert desktop["status"] == "unavailable" and "外接" in desktop["unavailable_reason"], desktop
        assert not desktop["connection_ref"] and not desktop["tools"]
        session = await create_session(client, "SSH 外接后端普通会话")
        assert session and tunnel.process.poll() is None and plugin.is_running() and not plugin.children(recursive=True)
        _, verify = isolated_desktop
        verify(context.artifacts_dir)
        (context.artifacts_dir / "ssh-only.json").write_text(json.dumps({
            "gateway": gateway_id, "workspace": backend.workspace_id, "session": session, "stages": stages,
            "legacy": legacy.status_code, "desktop": desktop, "tunnel_pid": tunnel.process.pid, "backend_pid": backend.process.pid,
        }, ensure_ascii=False))


def _observed_button(case, final, window):
    tree = _tool_text(_request_messages(case, final), "observe")
    return _control_reference(tree, window, 'push button "Submit"')


async def test_fork_cannot_reuse_window_observation(isolated_desktop, mcp_plugin_case, tmp_path):
    case = mcp_plugin_case
    client = case.client
    targets, verify = isolated_desktop
    title, window, receipts = targets[0]
    _, identity, *_ = await _enable(case, tmp_path)
    await _publish(case, {"mcp": {"servers": {"desktop": {
        "enabled": True, "transport": "plugin",
        "service": {**identity, "gateway_id": case.gateway_id, "service_id": "mcp"},
    }}}}, "fork-desktop")
    session = await create_session(client, "桌面观察归属")
    path = f"/api/v1/sessions/{session}"
    main = (await client.get(path + "/main-thread")).raise_for_status().json()["data"]["thread_id"]

    async def send(thread, message, *calls):
        planned = case.replay.control.plan_model_calls(session, thread, list(calls))
        response = await client.post(path + f"/threads/{thread}/messages", json=with_message_run_operation_id({
            "message": {"content": message}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        return response.raise_for_status().json()["data"]["job_id"], planned[-1]

    job, final = await send(main, f"只观察 {title}，不要提交。", _reply("get_window_state", "search_tools"),
                            _reply("observe", "get_window_state", window), _reply("done"))
    await wait_for_job_done(client, job)
    params = _observed_button(case, final, window)
    mode = "full_rollout_copy"
    point = (await client.get(path + "/fork-source-point", params={"mode": mode})).raise_for_status().json()["data"]
    created = (await client.post(path + "/fork-context", json={
        "idempotency_key": "fork-desktop", "mode": mode, "target_container_uri": point["child_container_uri"],
        "creation_kind": "new_child_thread", "relationship": "detached", "title": "复制观察历史",
        **{key: point[key] for key in ("source_uri", "source_view_id", "source_view_revision")},
    })).raise_for_status().json()["data"]
    child = created["thread_id"]
    assert created["session"]["session_id"] == session and child != main
    denied = {}
    for name, thread in (("child", child), ("parent", main)):
        job, final = await send(thread, "尝试沿用历史中的提交按钮引用。",
                                _reply("click", "search_tools"), _reply(name, "click", params), _reply("done"))
        await wait_for_job_done(client, job)
        messages = _request_messages(case, final)
        denied[thread] = _tool_text(messages, name)
        assert "控件不属于本次执行的最新观察" in denied[thread]
        assert params["element_token"] in _tool_text(messages, "observe")
        assert not receipts.exists()
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "fork.json").write_text(json.dumps({
        "session": session, "main": main, "child": child, "denied": denied, "submissions": 0,
    }, ensure_ascii=False))


@asynccontextmanager
async def _pending_click(case, target):
    client = case.client
    title, window, _ = target
    session = await create_session(client, "旧桌面执行资格")
    thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
    control = case.replay.control
    phase = "model.response_ready"
    checkpoint = control.plan_model_calls(session, thread, [
        _reply("get_window_state", "search_tools"), _reply("observe", "get_window_state", window),
        _reply("click", "search_tools"),
    ])[-1]
    control.arm(checkpoint, phase)
    try:
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": f"观察 {title} 后点击提交。"}, "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        job = response.raise_for_status().json()["data"]["job_id"]
        await asyncio.to_thread(control.acknowledged, checkpoint, phase, 45)
        params = _observed_button(case, checkpoint, window)
        click, final = control.plan_model_calls(session, thread, [_reply("submit", "click", params), _reply("done")])
        control.arm(click, phase)
    finally:
        control.release(checkpoint, phase)
    try:
        await asyncio.to_thread(control.acknowledged, click, phase, 45)
        yield job, final, params
    finally:
        control.release(click, phase)


@pytest.mark.parametrize("mcp_gateway_app", ["tests.integration.gateway.cua_gateway:app"])
async def test_frozen_click_cannot_follow_restarted_desktop(
    isolated_desktop, mcp_plugin_case, desktop_gateway, remote_desktop, mcp_plugin_vision, tmp_path,
):
    case, remote = mcp_plugin_case, desktop_gateway
    client = case.client
    previous, _, route, service, intent = remote_desktop
    catalog = "/api/v1/mcp/servers?refresh=false"
    base = "/api/v1/mcp/registrations"
    old = (await client.post(base, json=intent)).raise_for_status().json()["data"]
    bound = await _connected(client, catalog)
    edit = {**intent, "action": "edit", "operation_id": "rename-desktop", "registration_id": old["registration_id"],
            "definition": {**intent["definition"], "display_name": "远端桌面"}}
    del edit["preview_id"]
    preview = (await client.post(base + "/preview", json=edit)).raise_for_status().json()["data"]
    edited = (await client.post(base, json={**edit, "preview_id": preview["preview_id"]})).raise_for_status().json()["data"]
    assert edited == preview and edited["registration_id"] == old["registration_id"]
    assert edited["server_id"] == old["server_id"] == "desktop" and edited["display_name"] == "远端桌面"

    async def connected():
        async with asyncio.timeout(30):
            while True:
                row, = (await client.get(catalog)).raise_for_status().json()["data"]
                if row["status"] == "ready" and row["display_name"] == "远端桌面":
                    assert row["tools"] == bound["tools"] and row["registration_id"] == old["registration_id"]
                    return row
                await asyncio.sleep(0.2)

    renamed = await connected()
    local = tmp_path / "local"
    local.mkdir()
    _, _, fallback, *_ = await _enable(case, local)
    targets, verify = isolated_desktop
    receipts = targets[0][2]
    async with _pending_click(case, targets[0]) as (job, final, _):
        status = (await remote.client.post("/api/gateway/service-plugins/status",
                  json={"gateway_id": remote.gateway_id})).raise_for_status().json()["data"]
        slot, = [s for s in status["plugins"] if s["binding"]["package_id"] == _PACKAGE]
        assert slot["instance"]["instance_id"] == route["instance_id"]
        current = (await remote.client.post("/api/gateway/service-plugins/restart", json={
            **{key: value for key, value in service.items() if key != "service_id"}, "revision": slot["revision"],
            "expected_instance_id": slot["instance"]["instance_id"], "operation_id": "restart-frozen-desktop-route",
        })).raise_for_status().json()["data"]
        new = current["instance"]["instance_id"]
        replacement = psutil.Process(current["instance"]["process_id"])
        assert new != route["instance_id"] and not previous.is_running()
        async with asyncio.timeout(20):
            while True:
                row, = (await client.get(catalog)).raise_for_status().json()["data"]
                if row["connection_ref"] is None:
                    break
                await asyncio.sleep(0.2)
    await wait_for_job_done(client, job)
    messages = json.loads((case.replay.artifacts / f"{final}.json").read_bytes())["request"]["messages"]
    refusal, = [m for m in messages if m.get("tool_call_id") == "submit"]
    assert "原连接" in refusal["content"] and not receipts.exists()
    assert not replacement.children(recursive=True) and not fallback.children(recursive=True)
    (await client.post("/api/v1/mcp/connection-operations", json={
        "operation_id": "select-new-desktop", "server_id": "desktop", "action": "connect",
        "service_route": {**route, "instance_id": new},
    })).raise_for_status()
    restored = await connected()
    assert restored["connection_ref"] != renamed["connection_ref"]
    turn = await _exercise(case, targets[0], mcp_plugin_vision)
    assert not fallback.children(recursive=True)
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "replaced.json").write_text(json.dumps({
        "old_instance": route["instance_id"], "new_instance": new, "refusal": refusal, "turn": turn,
        "old_connection": renamed["connection_ref"], "new_connection": restored["connection_ref"],
    }, ensure_ascii=False))


async def test_stale_window_cannot_reenable_foreground(workbench, isolated_desktop, mcp_plugin_case, tmp_path):
    case = mcp_plugin_case
    _, _, initial, *_ = await _enable(case, tmp_path)
    await workbench(case, "settings-conflict")
    target = {"gateway_id": case.gateway_id}
    slots = (await case.client.post("/api/gateway/service-plugins/status", json=target)).raise_for_status().json()["data"]
    current, = [item for item in slots["plugins"] if item["binding"]["package_id"] == _PACKAGE]
    assert current["state"] == "ready" and not initial.is_running()
    actual = psutil.Process(current["instance"]["process_id"])
    assert json.loads(actual.environ()["BACKYARD_PLUGIN_PARAMETERS"])["allow_foreground_control"] is False
    assert not actual.children(recursive=True)
    _, verify = isolated_desktop
    verify(case.context.artifacts_dir)


@pytest.mark.parametrize("mcp_plugin_tool_restrictions", [{
    "execution_disabled": ["mcp__desktop__click"], "model_hidden": ["mcp__desktop__type_text"],
}])
async def test_desktop_version_switch_preserves_tool_policy(isolated_desktop, mcp_plugin_case, tmp_path):
    case = mcp_plugin_case
    client = case.client
    _, original, first, _, activate = await _enable(case, tmp_path)
    # 同一份锁定的官方 CLI，第二次走正式打包入口，只改变测试插件的发行版本。
    package = await _install_desktop(case, tmp_path, kind="switch-version")
    updated = {**original, "package_version": package.artifact.package_version}
    assert updated != original

    async def bind(identity, key):
        await _publish(case, {"mcp": {"servers": {"desktop": {
            "enabled": True, "transport": "plugin",
            "service": {**identity, "gateway_id": case.gateway_id, "service_id": "mcp"},
        }}}}, key)
        row, = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
        assert row["status"] == "ready" and row["service"]["package_version"] == identity["package_version"]
        return row

    async def check_policy():
        session = await create_session(client, "桌面工具策略")
        thread = (await client.get(f"/api/v1/sessions/{session}/main-thread")).raise_for_status().json()["data"]["thread_id"]
        final = case.replay.control.plan_model_calls(session, thread, [
            _reply("click", "search_tools"), _reply("type_text", "search_tools"),
            _reply("list_windows", "search_tools"), _reply("done"),
        ])[-1]
        response = await client.post(f"/api/v1/sessions/{session}/messages", json=with_message_run_operation_id({
            "message": {"content": "查询桌面点击、输入和窗口列表的定义。"},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }))
        await wait_for_job_done(client, response.raise_for_status().json()["data"]["job_id"])
        messages = json.loads((case.replay.artifacts / f"{final}.json").read_bytes())["request"]["messages"]
        results = {m["tool_call_id"]: str(m["content"]) for m in messages if m.get("tool_call_id")}
        assert "tool-disabled" in results["click"] and "input_schema" not in results["click"]
        assert "tool-model-hidden" in results["type_text"] and "input_schema" not in results["type_text"]
        assert "input_schema" in results["list_windows"]
        return final

    previous = await bind(original, "desktop-old")
    before = await check_policy()
    second = await activate("desktop-switch", None, updated)
    assert not first.is_running() and not second.children(recursive=True)
    async with asyncio.timeout(20):
        while True:
            stale, = (await client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
            if stale["connection_ref"] is None:
                break
            await asyncio.sleep(0.2)
    assert not second.children(recursive=True)
    current = await bind(updated, "desktop-new")
    assert current["connection_ref"] != previous["connection_ref"] and current["tools"] == previous["tools"]
    assert json.loads(second.environ()["BACKYARD_PLUGIN_PARAMETERS"]).get("allow_foreground_control", False) is False
    after = await check_policy()
    targets, verify = isolated_desktop
    assert not targets[0][2].exists()
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "versions.json").write_text(json.dumps({
        "before": original, "after": updated, "model_calls": [before, after],
    }))


@pytest.mark.parametrize("mcp_plugin_tool_restrictions", [{"confirmation_required": ["mcp__desktop__click"]}])
async def test_expired_desktop_observation_during_approval(isolated_desktop, mcp_plugin_case, read_approvals, tmp_path):
    case = mcp_plugin_case
    client = case.client
    targets, verify = isolated_desktop
    _, identity, plugin, *_ = await _enable(case, tmp_path)
    await _publish(case, {"mcp": {"servers": {"desktop": {
        "enabled": True, "transport": "plugin",
        "service": {**identity, "gateway_id": case.gateway_id, "service_id": "mcp"},
    }}}}, "expiry-desktop")
    async with _pending_click(case, targets[0]) as (job, final, params):
        driver, = [p for p in plugin.children(recursive=True) if p.name() == "cua-driver" and "serve" in p.cmdline()]
    approval, = await read_approvals(client, job)
    action, = approval["actions"]
    assert action["tool_call_id"] == "submit" and action["args"] == params, action
    # 等待超过 0.86.0 隐式会话声明的 300 秒空闲期限，不推进产品时钟。
    start = time.monotonic()
    await asyncio.sleep(305)
    elapsed = time.monotonic() - start
    assert driver.is_running() and not targets[0][2].exists()
    response = await client.post(f"/api/v1/jobs/{job}/approvals", json={
        "command_id": "approve-expired-observation", "checkpoint_id": approval["checkpoint_id"],
        "responses": [{"approval_id": approval["approval_id"], "decisions": [
            {"tool_call_id": "submit", "type": "approve"},
        ]}],
    })
    assert response.raise_for_status().json()["data"]["status"] == "accepted"
    await wait_for_job_done(client, job)
    refusal = _tool_text(_request_messages(case, final), "submit")
    assert "控件观察已过期" in refusal, refusal
    assert not targets[0][2].exists()
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "expiry.json").write_text(json.dumps({
        "driver": driver.pid, "elapsed": elapsed, "job": job, "submission_count": 0, "refusal": refusal,
    }, ensure_ascii=False))


@pytest.mark.parametrize("isolated_desktop", [2], indirect=True)
async def test_desktop_partial_write_is_not_retried(isolated_desktop, mcp_plugin_case, tmp_path):
    case = mcp_plugin_case
    targets, verify = isolated_desktop
    _, identity, *_ = await _enable(case, tmp_path)
    await _publish(case, {"mcp": {"servers": {"desktop": {
        "enabled": True, "transport": "plugin",
        "service": {**identity, "gateway_id": case.gateway_id, "service_id": "mcp"},
    }}}}, "partial-desktop")
    row, = (await case.client.get("/api/v1/mcp/servers?refresh=false")).raise_for_status().json()["data"]
    assert row["status"] == "ready" and row["connection_ref"]
    turn = await _exercise(case, targets[0], False, partial=True)
    ledger = ExternalResourceLeaseLedger(state_path=case.workspace_root / ".bkyd/resources.sqlite")
    assert not ledger.leases_for_resource(row["connection_ref"])
    await asyncio.to_thread(case.restart_gateway)
    await wait_for_workspace_ready(case.client, case.workspace_id)
    assert targets[0][2].with_suffix(".changes").read_text().splitlines() == [turn["actual"]]
    assert not targets[0][2].exists()
    verify(case.context.artifacts_dir)
    (case.context.artifacts_dir / "partial.json").write_text(json.dumps(turn, ensure_ascii=False))
