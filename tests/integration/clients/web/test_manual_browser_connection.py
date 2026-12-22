from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args
from PIL import Image

from app.gateway.federation.ports import principal_ref_for_gateway
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.communication.federation import open_communication_triad
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.http_server import running_http_server
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)


@pytest.fixture
def browser_workbench_assets(request: pytest.FixtureRequest) -> Path:
    """默认验证当前源码；也可单独验证指定的原生发行包 Workbench 资产。"""
    packaged = os.getenv("BACKYARD_TEST_BROWSER_PACKAGED_WEB_ASSETS")
    if packaged is None:
        return source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    path = Path(packaged).resolve(strict=True)
    assert (path / "index.html").is_file() and (path / "version.json").is_file()
    assert (path / "out/main.js").is_file()
    return path


def _prepare_html_preview(workspace_root: Path, redirect_port: int | None = None) -> None:
    preview_directory = workspace_root / "browser-preview-test"
    preview_directory.mkdir(exist_ok=True)
    redirect = "" if redirect_port is None else (
        '<button id="redirect-probe" style="position:fixed;left:20px;top:200px;padding:12px" '
        f'''onclick="location.href='http://127.0.0.1:{redirect_port}/redirect?document='+encodeURIComponent('''
        '''new window.URL('./other-document.html',location.href).href)">尝试重定向</button>'''
    )
    document = "browser-preview-fixture.html" if redirect_port is None else "browser-ssh-preview-fixture.html"
    (preview_directory / document).write_text(
        '<link rel="stylesheet" href="./theme.css"><script src="./page.js" defer></script>'
        '<h1 id="ready">Pending</h1><img src="./icon.svg"><img src="../outside-preview.svg">'
        '<div id="scroll-probe"></div><a href="./other-document.html">其他预览文档</a>' + redirect,
        encoding="utf-8",
    )
    (preview_directory / "theme.css").write_text(
        "body {background:rgb(190,20,20);min-height:1800px} img {width:20px}"
        "#scroll-probe {position:fixed;left:20px;top:80px;width:40px;height:40px;background:rgb(190,20,20)}"
        "a {position:fixed;left:20px;top:140px;padding:12px;background:white}",
        encoding="utf-8",
    )
    (preview_directory / "other-document.html").write_text(
        "<title>未明确打开的预览文件</title><style>body {background:blue}</style>", encoding="utf-8",
    )
    (preview_directory / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="lime"/></svg>',
        encoding="utf-8",
    )
    (workspace_root / "outside-preview.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>', encoding="utf-8",
    )
    (preview_directory / "page.js").write_text(
        'window.addEventListener("load",()=>{const [inside,outside]=document.images;'
        'document.title=inside.naturalWidth===20&&!outside.naturalWidth&&document.characterSet==="UTF-8"'
        '?"HTML scoped resources":"HTML wrong scope or charset"});'
        'window.addEventListener("scroll",()=>{'
        'document.querySelector("#scroll-probe").style.background=scrollY>100?"rgb(10,160,30)":""});',
        encoding="utf-8",
    )


def _steady_owner_requests(logs: list[Path], window: dict[str, int]) -> dict[str, list[str]]:
    access_line = re.compile(
        r'^(\S+) .*logger=uvicorn\.access .*"GET (/api/\S+) HTTP/',
    )
    checked = {
        "/api/v1/health", "/api/gateway/health", "/api/gateway/diagnostics",
        "/api/v1/session-catalog/version", "/api/v1/session-catalog/snapshot",
        "/api/v1/session-catalog/export", "/api/v1/resources",
    }
    result: dict[str, list[str]] = {path: [] for path in sorted(checked)}
    started = window["startedAt"]
    for log in logs:
        for line in log.read_text(encoding="utf-8").splitlines():
            match = access_line.match(line)
            if not match:
                continue
            timestamp, path = match.groups()
            path = path.split("?", 1)[0]
            if path in result and started <= datetime.fromisoformat(timestamp).timestamp() * 1000 < started + window["durationMs"]:
                result[path].append(line)
    return result


@pytest.mark.asyncio
async def test_manual_browser_creation_attaches_and_accepts_first_navigation(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    prepared_developer_tools_package: Path,
) -> None:
    project_root = Path.cwd().resolve()
    workspace_root = Path(integration_workspace_root_path).resolve()
    _prepare_html_preview(workspace_root)
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    result_path = artifacts / "manual-browser-connection-result.json"
    screenshot_path = artifacts / "manual-browser-connection-failure.png"
    result_path.unlink(missing_ok=True)
    screenshot_path.unlink(missing_ok=True)

    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("手动浏览器连接 Web Integration 需要 Chromium")

    port_block = integration_ports_for_file(Path(request.node.fspath))
    gateway_port = port_block.port(20)
    gateway_home = context.backyard_home_for_node(request.node.nodeid)
    workspace_config_path = workspace_root / ".bkyd" / "workspace.jsonc"
    workspace_config = commentjson.loads(workspace_config_path.read_text(encoding="utf-8"))
    workspace_config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{gateway_port}"
    workspace_config_path.write_text(
        json.dumps(workspace_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
    executable = os.environ.get("BACKYARD_TEST_MANUAL_BROWSER_ELECTRON")
    web_assets = request.getfixturevalue("browser_workbench_assets") if executable is None else None
    with ExitStack() as lifetime:
        gateway = start_gateway_process(
            workspace_root=workspace_root,
            default_backend_url=None,
            port=gateway_port,
            artifacts_dir=artifacts / "gateway",
            backyard_home=gateway_home,
            extra_env={"BACKYARD_WEB_ASSETS": str(web_assets)} if web_assets else None,
        )
        lifetime.callback(close_gateway_process, gateway)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=30,
        ) as client:
            # Gateway 本身最多等待 120 秒恢复托管工作区；这不是暖 API 或页面交互的计时样本。
            workspaces_response = await client.get("/api/gateway/workspaces", timeout=135)
            assert workspaces_response.status_code == 200, workspaces_response.text
            owner = workspaces_response.json()["data"]["active_workspace"]
            workspace_id = owner["workspace_id"]
            gateway_id = owner["gateway_id"]
            await enable_developer_tools_plugins(
                client, gateway_id=gateway_id, workspace_id=workspace_id,
                package_version=prepared_developer_tools_package.name, plugin_ids=("browser",),
            )
            client.headers.update({"X-Backyard-Workspace-Id": workspace_id,
                                   "X-Backyard-Target-Gateway-Id": gateway_id})
            session_title = "手动浏览器首航 E2E"
            session_response = await client.post(
                "/api/v1/sessions",
                json={"title": session_title},
            )
            assert session_response.status_code == 200, session_response.text
            session = session_response.json()["data"]
            assert session["workspace_id"] == workspace_id
            main = await client.get(f"/api/v1/sessions/{session['session_id']}/main-thread")
            assert main.status_code == 200, main.text
            other = None if executable else (
                await client.post("/api/v1/sessions", json={"title": "独立草稿 E2E"})
            ).raise_for_status().json()["data"]

        environment = os.environ.copy()
        environment.update(
            {
                "BACKYARD_E2E_BASE_URL": f"http://127.0.0.1:{gateway_port}",
                "BACKYARD_E2E_FIXTURE": json.dumps(
                    {
                        "sessionTitle": session_title,
                        "workspaceId": workspace_id,
                        "sessionId": session["session_id"],
                        "gatewayId": gateway_id,
                        "threadId": main.json()["data"]["thread_id"],
                        "native": executable is not None,
                        "otherThread": None if other is None else {
                            "sessionId": other["session_id"], "threadId": other["thread_id"],
                        },
                    },
                    ensure_ascii=False,
                ),
                "BACKYARD_E2E_RESULT_PATH": str(result_path),
                "BACKYARD_E2E_SCREENSHOT_PATH": str(screenshot_path),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
            }
        )
        temporary = context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp"
        command = ["bun", "tests/integration/clients/web/manual_browser_connection.mjs"]
        if executable is not None:
            native = Path(executable).resolve(strict=True)
            assert (native.parent / "resources/app.asar").is_file()
            command = ["xvfb-run", "-a", "node", command[1]]
            environment.update({
                "BACKYARD_ELECTRON_EXECUTABLE": str(native),
                "BACKYARD_ELECTRON_GATEWAY": environment["BACKYARD_E2E_BASE_URL"],
                "BACKYARD_ELECTRON_RUNTIME": str(context.runtime_root_for_node(request.node.nodeid) / "native"),
                "BACKYARD_ELECTRON_ARTIFACTS": str(artifacts),
            })
        with chromium_temporary_environment(temporary) as temporary_environment:
            playwright_result = await asyncio.to_thread(
                subprocess.run,
                [*bounded_command_args(project_root),
                 "--memory-limit-kb", "4194304", "--timeout-seconds", "330", "--", *command],
                cwd=project_root, env={**environment, **temporary_environment},
                capture_output=True, text=True, timeout=345, check=False,
            )
        (artifacts / "browser.stdout.raw").write_text(playwright_result.stdout)
        (artifacts / "browser.stderr.raw").write_text(playwright_result.stderr)
        (artifacts / "browser-process.json").write_text(json.dumps({"exit_code": playwright_result.returncode}) + "\n")
        assert playwright_result.returncode == 0, (
            "手动浏览器连接 Web Integration 失败:\n"
            f"stdout:\n{playwright_result.stdout}\n"
            f"stderr:\n{playwright_result.stderr}\n"
            f"结果: {result_path}\n截图: {screenshot_path}"
        )
        browser_result = json.loads(result_path.read_text(encoding="utf-8"))
        assert browser_result["preview_owner"] == {
            "workspaceId": session["workspace_id"], "sessionId": session["session_id"],
            "threadId": main.json()["data"]["thread_id"],
        }
        assert browser_result["popup_count"] == 0
        assert browser_result["creation_owner"] == {
            "gatewayId": gateway_id, "workspaceId": workspace_id, "sessionId": session["session_id"],
            "threadId": main.json()["data"]["thread_id"],
        }
        assert browser_result["final"]["attached"] is True
        assert (artifacts / "browser-in-session.png").is_file()
        assert browser_result["final"]["focusedElement"] == "address-input"
        assert browser_result["final"]["submittedDuringInitialization"] is True
        assert browser_result["final"]["firstNavigationTitle"] == "Manual Ready"
        assert browser_result["navigationFrameKept"] is True
        assert browser_result["final"]["delayedInitialSnapshot"] is True
        assert browser_result["final"]["delayedClientModule"] is True
        assert browser_result["final"]["clientModuleCacheControl"] == "no-store"
        if executable is not None:
            assert browser_result["nativeCaptureSaved"] is True
            assert len(browser_result["native"]["launches"]) == len(browser_result["native"]["exits"]) == 1
            directory = workspace_root / ".bkyd/browser-manager/captures"
            captures = list(directory.glob("*.jpg"))
            assert len(captures) == 1, "原生按键长按应只发布一份截图"
            with Image.open(captures[0]) as image:
                red, green, blue = image.convert("RGB").getpixel((20, 20))
            assert red > 190 and green > 130 and blue < 100, "Electron 快捷截图未保留远端悬停"
            shutil.copyfile(captures[0], artifacts / "native-browser-hover-capture.jpg")
            return
        assert browser_result["random_uuid_unavailable"]["randomUuidType"] == "undefined"
        assert browser_result["random_uuid_unavailable"]["ready"] is True
        assert browser_result["random_uuid_unavailable"]["attached"] is True
        assert "点击画面区域重新加载" in browser_result["recovery"]["failedStatus"]
        assert browser_result["recovery"]["reattached"] is True
        assert "ERR_" in browser_result["tab_and_navigation_failure"]["failedStatus"]
        assert "ERR_" in browser_result["tab_and_navigation_failure"]["failedOverlay"]
        assert "null/" not in browser_result["tab_and_navigation_failure"]["failedStatus"]
        assert "\x1b" not in browser_result["tab_and_navigation_failure"]["failedStatus"]
        assert "\x1b" not in browser_result["tab_and_navigation_failure"]["failedOverlay"]
        assert browser_result["tab_and_navigation_failure"]["recoveredTitle"] == "RECOVERED_BLUE"
        assert "ERR_" not in browser_result["tab_and_navigation_failure"]["recoveredStatus"]
        assert browser_result["shared"]["independentClients"] == 2
        windows = {key: browser_result[key] for key in ("singleIdle", "idle", "splitIdle")}
        assert all(window["durationMs"] >= 60_000 and not window["requests"] for window in windows.values())
        backend_logs = list((gateway_home / "state/logs/backend").glob("local-backend-*.log"))
        assert backend_logs
        logs = [artifacts / "gateway/gateway.stderr.log", *backend_logs]
        owner_requests = {key: _steady_owner_requests(logs, window) for key, window in windows.items()}
        (artifacts / "browser-idle-owner-requests.json").write_text(
            json.dumps(owner_requests, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
        single = owner_requests["singleIdle"]
        for key in ("idle", "splitIdle"):
            for route, samples in owner_requests[key].items():
                assert len(samples) <= len(single[route]) + int(route == "/api/v1/session-catalog/version"), (key, route)
        for route in ("/api/gateway/diagnostics", "/api/v1/session-catalog/snapshot",
                      "/api/v1/session-catalog/export", "/api/v1/resources"):
            assert all(not requests[route] for requests in owner_requests.values()), route
        samples = []
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", headers={
            **LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Target-Gateway-Id": gateway_id,
        }, timeout=20) as client:
            for _ in range(21):
                started = time.perf_counter()
                response = await client.get(f"/api/v1/resources/{browser_result['browser_id']}")
                duration_ms = (time.perf_counter() - started) * 1000
                response.raise_for_status()
                request_id = response.headers["X-Request-ID"]
                assert request_id == response.json()["request_id"]
                assert len(response.content) <= 512 * 1024
                samples.append({"duration_ms": duration_ms, "request_id": request_id, "response_bytes": len(response.content)})
        first, *samples = samples
        durations = sorted(sample["duration_ms"] for sample in samples)
        assert durations[18] <= 500 and durations[-1] <= 1500
        assert web_assets is not None
        (artifacts / "browser-resource-api.json").write_text(json.dumps({
            "asset_sha256": hashlib.sha256((web_assets / "out/main.js").read_bytes()).hexdigest(),
            "first": first, "resource_count": 1, "http_requests_per_sample": 1,
            "samples": samples, "p50_ms": durations[9], "p95_ms": durations[18], "max_ms": durations[-1],
        }, indent=2) + "\n", encoding="utf-8")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway_port}", headers={
            **LOCAL_TOKEN_HEADERS, "X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Target-Gateway-Id": gateway_id,
        }, timeout=20) as client:
            resource_url = f"/api/v1/resources/{browser_result['browser_id']}"
            resource = (await client.get(resource_url)).raise_for_status().json()["data"]
            stopped = await client.post(f"{resource_url}/stop", json={"expected_revision": resource["owner_revision"]})
            stopped.raise_for_status()
            captures_url = "/api/v1/resources/browser-captures"
            page = (await client.get(captures_url)).raise_for_status().json()["data"]
            captures = {item["id"]: item["uri"] for item in page["items"]}
            recording_id = next(event["capture"]["id"] for event in browser_result["recordingStates"]
                                if event["phase"] == "saved" and event["capture"]["reason"] == "stopped")
            retained = {
                browser_result["capture"]["id"]: ("image/jpeg", artifacts / "browser-hover-capture.jpg"),
                recording_id: ("video/webm", artifacts / "browser-recording.webm"),
            }
            assert retained.keys() <= captures.keys()
            for capture_id, (media_type, original) in retained.items():
                params = {"uri": captures[capture_id]}
                downloaded = (await client.get(f"{captures_url}/download", params=params)).raise_for_status()
                assert downloaded.headers["content-type"] == media_type
                assert downloaded.content == original.read_bytes()
                deleted = await client.delete(captures_url, params=params)
                assert deleted.status_code == 204, deleted.text
                assert (await client.get(f"{captures_url}/download", params=params)).status_code == 404


@pytest.mark.asyncio
async def test_browser_html_and_bounded_recording_through_real_ssh(
    request: pytest.FixtureRequest,
    browser_workbench_assets: Path,
    prepared_developer_tools_package: Path,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.artifacts_dir
    recording_limit = 262_144
    ports = integration_ports_for_file(Path(request.node.path))
    redirect_port = ports.port("browser-preview-redirect")
    redirects: list[str] = []

    class PreviewRedirect(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            request_url = urlsplit(self.path)
            destination, = parse_qs(request_url.query).get("document", [""])
            if request_url.path != "/redirect" or not re.fullmatch(
                r"https://[a-f0-9-]+\.backyard-preview\.invalid/workspace-document/other-document\.html", destination,
            ):
                self.send_error(404)
                return
            redirects.append(destination)
            self.send_response(302)
            self.send_header("Location", destination)
            self.end_headers()

    def prepare(context: TestRunContext, model_port: int, gateway_port: int) -> Path:
        workspace = prepare_communication_workspace(context, model_port, gateway_port)
        path = workspace / ".bkyd" / "workspace.jsonc"
        config = commentjson.loads(path.read_text(encoding="utf-8"))
        config["settings"]["workspace"].setdefault("runtime", {}).setdefault("browser", {})["recording_max_bytes"] = recording_limit
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        return workspace

    async with open_communication_triad(
        context, prepare, ports=ports, browser_plugin_nodes=("b",),
        prepared_developer_tools_package=prepared_developer_tools_package,
        gateway_environment={"BACKYARD_WEB_ASSETS": str(browser_workbench_assets)},
    ) as nodes:
        source, target = nodes["a"], nodes["b"]
        # 只在目标侧放文件，避免误读入口 Gateway 或第三个工作区时仍因同名装具通过。
        _prepare_html_preview(target.workspace, redirect_port)
        session = (await target.client.post("/api/v1/sessions", json={"title": "SSH Browser 验收"})).raise_for_status().json()["data"]
        chromium_path = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("google-chrome")
        assert chromium_path, "SSH Browser 验收需要 Chromium"
        result_path = artifacts / "manual-browser-connection-result.json"
        env = {
            "BACKYARD_E2E_BASE_URL": str(source.client.base_url),
            "BACKYARD_E2E_FIXTURE": json.dumps({
                "sessionId": session["session_id"], "threadId": session["thread_id"],
                "gatewayId": target.gateway_id, "workspaceId": target.workspace_id, "sshTarget": True,
                "recordingLimit": recording_limit,
            }),
            "BACKYARD_E2E_RESULT_PATH": str(result_path),
            "BACKYARD_E2E_SCREENSHOT_PATH": str(artifacts / "ssh-browser-failure.png"),
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
        }
        command = [
            *bounded_command_args(context.project_root), "--memory-limit-kb", "4194304",
            "--timeout-seconds", "160", "--", "bun", "tests/integration/clients/web/manual_browser_connection.mjs",
        ]
        temporary = context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp"
        with (
            chromium_temporary_environment(temporary) as temporary_environment,
            running_http_server(HTTPServer(("127.0.0.1", redirect_port), PreviewRedirect)),
        ):
            process = await asyncio.to_thread(subprocess.run, command, cwd=context.project_root,
                env={**os.environ, **env, **temporary_environment}, capture_output=True, text=True, timeout=175, check=False)
        (artifacts / "ssh-browser.stdout.raw").write_text(process.stdout, encoding="utf-8")
        (artifacts / "ssh-browser.stderr.raw").write_text(process.stderr, encoding="utf-8")
        (artifacts / "ssh-browser-process.json").write_text(json.dumps({
            "command": command, "exit_code": process.returncode, "recording_limit": recording_limit,
        }, indent=2) + "\n", encoding="utf-8")
        (artifacts / "preview-redirect.json").write_text(json.dumps(redirects, indent=2) + "\n", encoding="utf-8")
        assert process.returncode == 0, f"SSH Browser Workbench 验收失败: {artifacts}\n{process.stderr}"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["html"]["scopedCssAndScript"] is True
        assert result["html"]["elementSelected"] is True
        assert result["html"]["ownerRevisionRevoked"] is True
        assert result["html"]["otherDocumentNavigationDenied"] is True
        assert result["html"]["redirectDenied"] is True
        assert len(redirects) == 1, redirects
        target_access = (artifacts / "backend-b/c3-backend.stderr.log").read_text(encoding="utf-8")
        preview_reads = [line for line in target_access.splitlines() if "browser-preview?path=" in line]
        assert any("browser-ssh-preview-fixture.html" in line for line in preview_reads)
        assert all("other-document.html" not in line for line in preview_reads)
        assert result["capture"]["hoverPreserved"] is True
        assert 0 < result["limitedRecordingBytes"] <= recording_limit
        session_download = result["sessionDownload"]
        headers = {
            "X-Backyard-Target-Gateway-Id": target.gateway_id,
            "X-Backyard-Workspace-Id": target.workspace_id,
            "X-Backyard-Gateway-Connection-Id": session_download["originalConnectionId"],
        }
        url = "/api/v1/resources/browser-captures"
        page = (await source.client.get(url, headers=headers)).raise_for_status().json()["data"]
        captures = {item["id"]: item for item in page["items"]}
        capture_ids = list(captures)
        def capture_uri(capture_id: str) -> str:
            return f"backyard://{target.gateway_id}/workspace/{target.workspace_id}/resources/browser-captures/{capture_id}"
        assert all(item["uri"] == capture_uri(capture_id) for capture_id, item in captures.items())
        first = (await source.client.get(url, headers=headers, params={"limit": 2})).raise_for_status().json()["data"]
        second = (await source.client.get(url, headers=headers, params={
            "limit": 2, "before": first["before"],
        })).raise_for_status().json()["data"]
        assert first["items"] + second["items"] == page["items"] and second["before"] is None
        published = target.workspace / ".bkyd/browser-manager/captures"
        assert set(capture_ids) == {path.name for path in published.iterdir() if path.is_file()}
        assert not list((published / ".pending").iterdir())
        assert not (source.workspace / ".bkyd/browser-manager/captures").exists()
        assert not (nodes["c"].workspace / ".bkyd/browser-manager/captures").exists()
        recordings = [event["capture"] for event in result["recordingStates"] if event["phase"] == "saved"]
        assert [record["reason"] for record in recordings] == ["stopped", "limit", "authorization_changed"]
        assert len(capture_ids) == 4
        assert set(capture_ids) == {result["capture"]["id"], *(record["id"] for record in recordings)}
        download_url = url + "/download"
        pending_id = "2000-01-01-00000000-0000-0000-0000-000000000001.webm"
        pending_file = published / ".pending" / pending_id
        pending_file.write_bytes(b"private staging fixture")
        pending_response = await source.client.get(download_url, headers=headers, params={"uri": capture_uri(pending_id)})
        assert pending_response.status_code == 404
        ordinary_path = "browser-preview-test/browser-ssh-preview-fixture.html"
        ordinary = (await source.client.get("/api/v1/workspace/files/download", headers=headers,
            params={"path": ordinary_path})).raise_for_status()
        assert ordinary.content == (target.workspace / ordinary_path).read_bytes()
        assert pending_id not in {item["id"] for item in
            (await source.client.get(url, headers=headers)).raise_for_status().json()["data"]["items"]}
        pending_file.unlink()
        async with httpx.AsyncClient(base_url=source.client.base_url, timeout=15) as revoked:
            denied = await revoked.get(download_url, headers=headers, params={"uri": capture_uri(capture_ids[0])})
            assert denied.status_code == 401

        source_key = "gateway_mutable_override"
        source_path = f"/api/gateway/config/sources/{source_key}"
        async def deny_capture_capabilities(*capabilities: str) -> None:
            config = (await target.client.get(source_path)).raise_for_status().json()["data"]
            document = commentjson.loads(config["jsonc"])
            document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})["federation"] = {
                "default_effect": "allow", "rules": [{
                    "capability": capability, "effect": "deny", "principal_ref": principal_ref_for_gateway(source.gateway_id),
                } for capability in capabilities],
            }
            edited = (await target.client.put(source_path, json={
                "gateway_id": target.gateway_id, "source_key": source_key, "jsonc": json.dumps(document),
                "base_file_digest": config["file_digest"], "base_layer_revision": config["layer_revision"],
                "base_layer_digest": config["layer_digest"], "expected_active_revision": config["active_revision"],
                "expected_active_digest": config["active_digest"], "idempotency_key": f"browser-read-policy-{config['layer_revision']}",
            })).raise_for_status().json()["data"]
            assert edited["edit"]["state"] == "active", edited

        assert session_download["requestId"]
        assert session_download["bytes"] == len(b"backyard-browser-session-download")
        assert all(item.get("title") != "session-download.txt" for item in captures.values())
        session_path = session_download["path"]
        selected_headers = {**headers, "X-Backyard-Gateway-Connection-Id": session_download["connectionId"]}
        session_bytes = (await source.client.get(session_path, headers=selected_headers)).raise_for_status().content
        assert session_bytes == b"backyard-browser-session-download"
        target_resource_url = f"/api/v1/workspaces/{target.workspace_id}/resources/{result['browser_id']}"
        owner_resource = (await source.client.get(target_resource_url, headers=selected_headers)).raise_for_status().json()["data"]
        operation_url = f"{target_resource_url}/browser-operation"
        browser_command = {"expected_revision": owner_resource["owner_revision"]}
        preview_uri = f"backyard://workspace/{target.workspace_id}/resources/files/root/{ordinary_path}"
        await deny_capture_capabilities("read")
        ordinary_browser = await source.client.post(
            operation_url, headers=selected_headers, json={**browser_command, "action": "read"},
        )
        assert ordinary_browser.status_code == 200, ordinary_browser.text
        denied_preview = await source.client.post(
            operation_url, headers={**selected_headers, "X-Request-ID": "req_browser_html_without_read"},
            json={**browser_command, "action": "open-html", "payload": {"uri": preview_uri}},
        )
        assert denied_preview.status_code == 403, denied_preview.text
        assert denied_preview.json()["detail"] == "目标 Gateway 未授权 read"
        assert "req_browser_html_without_read" not in (artifacts / "backend-b/c3-backend.stderr.log").read_text(encoding="utf-8")
        denied_session_file = await source.client.get(session_path, headers=selected_headers)
        assert denied_session_file.status_code == 403, denied_session_file.text
        await deny_capture_capabilities()
        for uri, expected_status in (
            ("broken-uri", 400),
            (preview_uri.replace(target.workspace_id, source.workspace_id), 403),
            (preview_uri.replace("/files/root/", "/files/unknown-root/"), 400),
            (preview_uri.replace("browser-ssh-preview-fixture.html", "absent.html"), 404),
        ):
            refused_preview = await source.client.post(
                operation_url, headers=selected_headers,
                json={**browser_command, "action": "open-html", "payload": {"uri": uri}},
            )
            assert refused_preview.status_code == expected_status, refused_preview.text
        accepted_preview = await source.client.post(
            operation_url, headers=selected_headers,
            json={**browser_command, "action": "open-html", "payload": {"uri": preview_uri}},
        )
        assert accepted_preview.status_code == 200, accepted_preview.text
        removed = await source.client.delete(f"/api/gateway/remote-gateways/{session_download['connectionId']}")
        removed.raise_for_status()
        disconnected = await source.client.get(session_path, headers=selected_headers)
        assert disconnected.status_code in (404, 409), disconnected.text
        assert (await source.client.get(session_path, headers=headers)).raise_for_status().content == session_bytes

        resource_url = f"/api/v1/resources/{result['browser_id']}"
        resource = (await source.client.get(resource_url, headers=headers)).raise_for_status().json()["data"]
        assert resource["retention_scope"] == "workspace"
        detached = (await source.client.post(f"{resource_url}/detach", headers=headers,
            json={"expected_revision": resource["owner_revision"], "thread": resource["source_thread"]})).raise_for_status().json()["data"]
        deleted = await source.client.post(f"{resource_url}/delete", headers=headers,
            json={"expected_revision": detached["owner_revision"]})
        assert deleted.is_success, deleted.text
        for capture_id in capture_ids:
            response = await source.client.get(download_url, headers=headers,
                params={"uri": capture_uri(capture_id)})
            assert response.is_success and response.content == (published / capture_id).read_bytes()
            not_source = await source.client.get(download_url, params={"uri": capture_uri(capture_id)})
            assert not_source.status_code == 403
            assert response.headers["content-type"] == captures[capture_id]["media_type"]

        recording = next(item for item in captures.values() if item["media_type"] == "video/webm")
        bound = (await source.client.get("/api/gateway/files/download-binding", headers=headers,
                                       params={"uri": recording["uri"]})).raise_for_status().json()["data"]["url"]
        handoff = (await source.client.get(bound)).raise_for_status()
        assert handoff.headers["content-type"] == "video/webm"
        assert handoff.content == (published / recording["id"]).read_bytes()

        screenshot_id = result["capture"]["id"]
        params = {"uri": capture_uri(screenshot_id)}
        await deny_capture_capabilities("file_write")
        denied_delete = await source.client.delete(url, headers=headers, params=params)
        assert denied_delete.status_code == 403, denied_delete.text
        allowed_download = (await source.client.get(download_url, headers=headers, params=params)).raise_for_status()
        assert allowed_download.content == (published / screenshot_id).read_bytes()
        await deny_capture_capabilities("file_write", "read")
        denied = await source.client.get(download_url, headers=headers, params=params)
        assert denied.status_code == 403, denied.text
        trusted = (await target.client.get(download_url, params=params)).raise_for_status()
        assert trusted.content == (published / screenshot_id).read_bytes()
        denied_handoff = await source.client.get(bound)
        assert denied_handoff.status_code == 403, denied_handoff.text
        denied_delete = await source.client.delete(url, headers=headers, params=params)
        assert denied_delete.status_code == 403, denied_delete.text
        deleted_capture = await target.client.delete(url, params=params)
        assert deleted_capture.status_code == 204, deleted_capture.text
        assert not (published / screenshot_id).exists()
        assert (await target.client.get(download_url, params=params)).status_code == 404
        await deny_capture_capabilities()

        workspaces = (await source.client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["items"]
        linked = next(item for item in workspaces if (item["gateway_id"], item["workspace_id"]) == (
            target.gateway_id, target.workspace_id,
        ))
        original, = linked["remote_gateways"]
        original_id = original["gateway_connection_id"]
        added = (await source.client.post("/api/gateway/remote-gateways", json={
            "name": "浏览器产物下载验收连接", "connection_id": original_id,
            "remote_gateway_port": original["remote_gateway_port"],
        })).raise_for_status().json()["data"]["items"]
        linked = next(item for item in added if (item["gateway_id"], item["workspace_id"]) == (
            target.gateway_id, target.workspace_id,
        ))
        alternate_id, = (link["gateway_connection_id"] for link in linked["remote_gateways"]
                         if link["gateway_connection_id"] != original_id)
        routed_headers = {**headers, "X-Backyard-Gateway-Connection-Id": alternate_id}
        params = {"uri": recording["uri"]}
        prepared = (await source.client.get("/api/gateway/files/download-binding", headers=routed_headers,
            params=params)).raise_for_status().json()["data"]["url"]
        forwarded = (await source.client.get(prepared)).raise_for_status()
        assert forwarded.content == (published / recording["id"]).read_bytes()
        (await source.client.delete(f"/api/gateway/remote-gateways/{alternate_id}")).raise_for_status()
        assert (await source.client.get(prepared)).status_code == 404
        still_available = (await source.client.get(download_url, headers=headers, params=params)).raise_for_status()
        assert still_available.content == forwarded.content

        remote_delete = await source.client.delete(url, headers=headers, params={"uri": recording["uri"]})
        assert remote_delete.status_code == 204, remote_delete.text
        assert not (published / recording["id"]).exists()
