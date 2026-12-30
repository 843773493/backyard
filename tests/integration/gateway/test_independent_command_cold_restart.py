"""用真实 Launcher、Workspace、插件和隔离模型回放核对独立命令冷重启。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import commentjson
import httpx
import psutil
import pytest

from app.core.filesystem import atomic_write_private
from app.testing.model_stream import chat_completion_frames, get_protocol_codec
from tests.harness.performance.report import distribution
from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import with_message_run_operation_id
from tests.support.developer_tools import seed_developer_tools_package
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.processes.gateway import wait_for_gateway_json
from tests.support.processes.scope import register_test_process, unregister_test_process
from tests.support.processes.workspace import (
    resolve_workspace_python_executable,
    terminate_process,
)


@contextmanager
def _model_endpoint():
    """真实 Launcher 使用产品 ASGI 入口，通过回环接收标准模型流。"""
    pending = deque()
    requests = []
    encode = get_protocol_codec("openai_chat_sse").encode

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if (
                self.path != "/v1/chat/completions"
                or request.get("model") != "e2e-stub-model"
                or not pending
            ):
                self.send_error(400, "Unexpected model request")
                return
            requests.append((time.perf_counter(), request))
            response = pending.popleft()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", pending, requests, encode
        finally:
            server.shutdown()
            thread.join()


def test_independent_full_launcher(
    request,
    integration_workspace_root_path,
    unused_tcp_port,
):
    systemctl = shutil.which("systemctl")
    if sys.platform != "linux" or systemctl is None:
        pytest.skip("独立后台命令需要 Linux systemd 用户管理器")
    version = subprocess.run(
        [systemctl, "--user", "show", "--property=Version", "--value"],
        check=False,
        capture_output=True,
        text=True,
        timeout=4,
    )
    major = re.match(r"\d+", version.stdout)
    if version.returncode or major is None or int(major[0]) < 254:
        pytest.skip("独立后台命令需要可用的 systemd 254 或更新版本的用户管理器")
    root = Path.cwd()
    workspace = Path(integration_workspace_root_path)
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    runtime = context.runtime_root_for_node(request.node.nodeid)
    home = context.backyard_home_for_node(request.node.nodeid)
    prepare_test_home(home, workspace_root=workspace)
    npm_case = os.environ.get("BACKYARD_TEST_NPM_RUNTIME_SWITCH")
    upgrade = (
        json.loads(Path(npm_case).read_text(encoding="utf-8")) if npm_case else None
    )
    installed_runtime = (
        upgrade["before"]["runtime"]
        if upgrade
        else os.environ.get("BACKYARD_TEST_INSTALLED_RUNTIME")
    )
    if installed_runtime:
        root = Path(installed_runtime).resolve(strict=True)
        manifest = root / "runtime-manifest.json"
        packaged = json.loads(manifest.read_text(encoding="utf-8"))
        assert packaged["distribution"] == "npm"
        application_root = root / packaged["application_root"]
        node = str(root / packaged["node"]["executable"])
        package_version = next(
            item["package_version"]
            for item in packaged["bundled_plugins"]
            if item["package_id"] == "backyard.developer-tools"
        )
        # 安装版使用固定端口，复用打包验收的隔离网络。
        port = 8014
    else:
        application_root = root
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("Launcher 集成测试需要 Node")
        manifest = write_source_launcher_manifest(
            runtime / "runtime-manifest.json",
            python_executable=resolve_workspace_python_executable(root),
        )
        prepared = request.getfixturevalue("prepared_developer_tools_package")
        seed_developer_tools_package(prepared, home)
        package_version = prepared.name
        port = unused_tcp_port
    token = "full-launcher-lifecycle-fixture"
    credential = home / "state/gateway/credentials/local-token"
    credential.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(credential, token + "\n", sync_directory=False)
    gateway_url = f"http://127.0.0.1:{port}"
    file = workspace / ".bkyd/workspace.jsonc"
    config = commentjson.loads(file.read_text(encoding="utf-8"))
    settings = config["settings"]["workspace"]
    settings["llm"]["providers"]["primary"]["models"]["default"]["model"] = (
        "e2e-stub-model"
    )
    config["profiles"]["provider.primary"]["settings"]["model_options"].update(
        {
            "custom_llm_provider": "openai",
            "api_key": "${BACKYARD_LIFECYCLE_TEST_MODEL_KEY}",
        }
    )
    settings["llm"]["model_plans"]["default"]["fallbacks"] = []
    settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault(
        "connection", {}
    )["url"] = gateway_url
    settings.setdefault("plugins", {}).setdefault("runtime", {})["entries"] = [
        {
            "package_id": "backyard.developer-tools",
            "package_version": package_version,
            "plugin_id": "terminal",
            "enabled": True,
        }
    ]

    def check_running(service):
        if isinstance(service, psutil.Process):
            if not service.is_running() or service.status() == psutil.STATUS_ZOMBIE:
                raise RuntimeError(f"换代后的 Launcher 已退出: pid={service.pid}")
        elif service.poll() is not None:
            raise RuntimeError(
                f"Launcher 提前退出: pid={service.pid}, exit={service.returncode}"
            )

    def wait(read, predicate, *, service, limit=40):
        end = time.monotonic() + limit
        last = None
        while time.monotonic() < end:
            check_running(service)
            try:
                last = read()
                if predicate(last):
                    return last
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 503:
                    raise
                last = error
            except httpx.TransportError as error:
                last = error
            time.sleep(0.2)
        raise TimeoutError(f"等待工作区操作超时: {last}")

    processes = []
    independent_id = None
    with _model_endpoint() as (endpoint, pending, requests, encode):
        config["profiles"]["provider.primary"]["settings"]["model_options"][
            "endpoint"
        ] = endpoint
        file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        env = {
            **os.environ,
            "BACKYARD_HOME": str(home),
            "BACKYARD_PROJECT_ROOT": str(application_root),
            "BACKYARD_RUNTIME_MANIFEST": str(manifest),
            "BACKYARD_GATEWAY_PORT": str(port),
            "BACKYARD_DEFAULT_USER_WORKSPACE_ROOT": str(workspace),
            "BACKYARD_LIFECYCLE_TEST_MODEL_KEY": "isolated-model-replay",
            "WORKSPACE_ROOT": str(workspace),
        }
        launcher_entry = (
            "launcher/bin/bkyd.mjs"
            if installed_runtime
            else "packages/launcher/bin/bkyd.mjs"
        )
        base = [node, str(root / launcher_entry)]
        if upgrade:
            del env["BACKYARD_RUNTIME_MANIFEST"]
            prefix = runtime / "npm"
            base = [node, str(prefix / "node_modules/backyard/bin/bkyd.mjs")]

            def install_npm(candidate):
                subprocess.run(
                    [
                        "npm",
                        "install",
                        "--offline",
                        "--no-audit",
                        "--no-fund",
                        "--ignore-scripts",
                        "--prefix",
                        str(prefix),
                        *candidate["packages"],
                    ],
                    env=env,
                    check=True,
                    timeout=60,
                )

            install_npm(upgrade["before"])

        with httpx.Client(
            base_url=gateway_url,
            headers={"X-Local-Token": token},
            trust_env=False,
            timeout=10,
        ) as client:

            def get(path):
                return client.get(path).raise_for_status().json()["data"]

            def post(path, payload):
                response = client.post(path, json=payload).raise_for_status()
                envelope = response.json()
                assert envelope["request_id"] == response.headers["X-Request-ID"]
                return envelope["data"]

            def start(label):
                with (context.artifacts_dir / f"{label}.log").open("w") as logfile:
                    service = subprocess.Popen(
                        [*base, "start", "--no-open"],
                        env=env,
                        stdout=logfile,
                        stderr=logfile,
                    )
                processes.append(service)
                register_test_process(service, service.terminate)
                health = wait_for_gateway_json(
                    f"{gateway_url}/api/gateway/health",
                    token,
                    service,
                    lambda response: response.get("code") == 0,
                    timeout_seconds=240 if upgrade else 90,
                )
                backend = wait(
                    lambda: client.get("/api/v1/health").raise_for_status().json(),
                    lambda response: response.get("status") == "ok",
                    service=service,
                    limit=90,
                )
                return service, health["data"]["process_id"], backend["process_id"]

            def stop(service):
                result = subprocess.run(
                    [*base, "stop"],
                    env=env,
                    timeout=45,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                if isinstance(service, psutil.Process):
                    service.wait(timeout=12)
                else:
                    assert service.wait(timeout=12) == 0, result.stderr
                    unregister_test_process(service)

            def switch_npm():
                install_npm(upgrade["after"])
                with (context.artifacts_dir / "npm-runtime-switch.log").open(
                    "w"
                ) as logfile:
                    subprocess.run(
                        [*base, "restart", "--no-open"],
                        env=env,
                        check=True,
                        timeout=220,
                        stdout=logfile,
                        stderr=subprocess.STDOUT,
                    )
                owner = json.loads(
                    (home / "state/launcher.lock").read_text(encoding="utf-8")
                )
                assert (
                    Path(owner["manifest_path"]).parent.name
                    == upgrade["after"]["generation"]
                )
                service = psutil.Process(owner["pid"])
                gateway = get("/api/gateway/health")
                backend = wait(
                    lambda: client.get("/api/v1/health").raise_for_status().json(),
                    lambda response: response.get("status") == "ok",
                    service=service,
                    limit=90,
                )
                return service, gateway["process_id"], backend["process_id"]

            def tool(session, arguments, name, service, *, samples=None):
                session_id = session["session_id"]
                call_name = f"test-{name.replace('_', '-')}-{time.monotonic_ns()}"
                first_request = len(requests)
                replies = [
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_name,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments),
                                },
                            }
                        ]
                    },
                    {"content": "Tool receipt recorded"},
                ]
                pending.extend(
                    b"".join(
                        encode(frame)
                        for frame in chat_completion_frames(
                            response_id=f"chatcmpl-{call_name}-{index}",
                            model="e2e-stub-model",
                            deltas=({"role": "assistant", **reply},),
                            finish_reason="tool_calls" if index == 0 else "stop",
                        )
                    )
                    for index, reply in enumerate(replies)
                )
                started_at = time.perf_counter()
                response = client.post(
                    f"/api/v1/sessions/{session_id}/messages",
                    json=with_message_run_operation_id(
                        {
                            "message": {"content": f"Run {name} for local validation."},
                            "run": {"mode": "single_agent", "agent_id": "default"},
                        }
                    ),
                ).raise_for_status()
                envelope = response.json()
                request_id = response.headers["X-Request-ID"]
                assert envelope["request_id"] == request_id
                accepted = envelope["data"]
                job = wait(
                    lambda: get(f"/api/v1/jobs/{accepted['job_id']}"),
                    lambda item: (
                        item["status"]
                        in {
                            "completed",
                            "succeeded",
                            "failed",
                            "cancelled",
                            "timed_out",
                        }
                    ),
                    service=service,
                )
                assert job["status"] in {"completed", "succeeded"}, job
                assert len(requests) == first_request + 2
                first_model_at, _ = requests[first_request]
                receipt_at, receipt_request = requests[-1]
                (result,) = [
                    message["content"]
                    for message in receipt_request["messages"]
                    if message["role"] == "tool"
                    and message["tool_call_id"] == call_name
                ]
                receipt = json.loads(result)
                if samples is not None:
                    tool_ms = receipt["wall_time_seconds"] * 1000
                    samples.append(
                        {
                            "request_id": request_id,
                            "job_id": accepted["job_id"],
                            "response_bytes": len(result.encode("utf-8")),
                            "elapsed_ms": (receipt_at - started_at) * 1000,
                            "prepare_ms": (first_model_at - started_at) * 1000,
                            "tool_ms": tool_ms,
                            "other_between_model_requests_ms": (
                                receipt_at - first_model_at
                            )
                            * 1000
                            - tool_ms,
                        }
                    )
                return receipt

            try:
                before, previous_gateway, backend_before = start("before")
                if upgrade:
                    owner = json.loads(
                        (home / "state/launcher.lock").read_text(encoding="utf-8")
                    )
                    assert (
                        Path(owner["manifest_path"]).parent.name
                        == upgrade["before"]["generation"]
                    )
                session = post(
                    "/api/v1/sessions", {"title": "Cold launcher terminal test"}
                )
                independent = tool(
                    session,
                    {
                        "cmd": "echo $$ > independent.pid; echo 1 >> launches; printf 'before\\n'; "
                        "until [ -f resume ]; do sleep .1; done; printf 'after\\n'; sleep 180",
                        "lifetime": "independent",
                        "login": False,
                        "yield_time_ms": 600,
                    },
                    "exec_command",
                    before,
                )
                independent_id = independent["terminal_id"]
                independent_pid = int((workspace / "independent.pid").read_text())
                assert independent["output"].strip() == "before", independent
                managed = tool(
                    session,
                    {
                        "cmd": "echo $$ > managed.pid; sleep 180",
                        "retention_scope": "workspace",
                        "yield_time_ms": 600,
                    },
                    "exec_command",
                    before,
                )
                assert (
                    managed["terminal_id"] != independent_id and "session_id" in managed
                )
                managed_pid = int((workspace / "managed.pid").read_text())
                assert psutil.pid_exists(independent_pid) and psutil.pid_exists(
                    managed_pid
                )
                if upgrade:
                    after, current_gateway, backend_after = switch_npm()
                    assert before.wait(timeout=12) == 0
                    unregister_test_process(before)
                else:
                    stop(before)
                assert not psutil.pid_exists(managed_pid) and psutil.pid_exists(
                    independent_pid
                )
                assert not psutil.pid_exists(
                    previous_gateway
                ) and not psutil.pid_exists(backend_before)
                if not upgrade:
                    after, current_gateway, backend_after = start("after")
                assert current_gateway != previous_gateway
                assert backend_after != backend_before
                resource_path = f"/api/v1/resources/{independent_id}"
                resource = get(resource_path)
                assert resource["status"] == "running", resource
                # 整组停机会释放 Thread 关联。用户从工作区资源重新关联后，工具才能操作。
                assert resource["thread_associations"] == []
                thread = {key: session[key] for key in ("session_id", "thread_id")}
                attached = post(
                    f"{resource_path}/attach",
                    {"thread": thread, "expected_revision": resource["owner_revision"]},
                )
                assert attached["thread_associations"] == [thread], attached
                (workspace / "resume").touch()
                reread = tool(
                    session,
                    {"session_id": independent_id, "chars": "", "yield_time_ms": 700},
                    "write_stdin",
                    after,
                )
                assert (
                    reread.get("terminal_id") == independent_id
                    # 整组关闭已释放 Thread 阅读游标。重绑后用冷快照明确报告重放窗口缺口。
                    and reread.get("output", "").strip().splitlines() == [
                        "[... 早期终端输出已超出重放窗口，以下为当前缓冲区快照 ...]", "before", "after",
                    ]
                ), reread
                assert (
                    workspace / "launches"
                ).read_text() == "1\n" and psutil.pid_exists(independent_pid)
                resource = get(resource_path)
                stopped = post(
                    f"{resource_path}/stop",
                    {"expected_revision": resource["owner_revision"]},
                )
                assert stopped["resource_id"] == independent_id, stopped
                assert stopped["status"] == "terminated", stopped
                assert stopped["reconciliation_status"] == "verified", stopped
                assert not psutil.pid_exists(independent_pid), stopped
                terminal = get(resource_path)
                assert terminal["status"] == "terminated", terminal
                assert terminal["reconciliation_status"] == "verified", terminal
                result = {
                    "runtime_manifest": str(manifest),
                    "npm_switch": upgrade,
                    "terminal_id": independent_id,
                    "independent_pid": independent_pid,
                    "before": {
                        "launcher": before.pid,
                        "gateway": previous_gateway,
                        "backend": backend_before,
                        "managed": managed_pid,
                    },
                    "after": {
                        "launcher": after.pid,
                        "gateway": current_gateway,
                        "backend": backend_after,
                    },
                    "stop_receipt": stopped,
                }
                (context.artifacts_dir / "independent-full-launcher.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                if os.environ.get("BACKYARD_TEST_MEASURE_TERMINAL_RECEIPTS") == "1":
                    samples = []
                    for index in range(21):
                        receipt = tool(
                            session,
                            {"cmd": f"printf 'receipt-{index}\\n'", "login": False},
                            "exec_command",
                            after,
                            samples=samples,
                        )
                        assert receipt["exit_code"] == 0, receipt
                        assert receipt["output"].strip() == f"receipt-{index}", receipt
                    measurements = {
                        "first": samples[0],
                        "samples": samples[1:],
                        "distribution": distribution(
                            [sample["elapsed_ms"] for sample in samples[1:]]
                        ),
                    }
                    (
                        context.artifacts_dir / "terminal-command-receipts.json"
                    ).write_text(
                        json.dumps(measurements, indent=2),
                        encoding="utf-8",
                    )
                stop(after)
            finally:
                if independent_id is not None:
                    subprocess.run(
                        [
                            systemctl,
                            "--user",
                            "stop",
                            f"backyard-{independent_id}.service",
                        ],
                        capture_output=True,
                        check=False,
                        timeout=8,
                    )
                if upgrade and (home / "state/launcher.lock").exists():
                    subprocess.run([*base, "stop"], env=env, timeout=45, check=True)
                for service in processes:
                    if service.poll() is None:
                        terminate_process(service)
                    unregister_test_process(service)
