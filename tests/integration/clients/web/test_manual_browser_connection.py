from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import commentjson
import httpx
import pytest
from PIL import Image

from app.gateway.federation.ports import principal_ref_for_gateway
from tests.harness.python.run_context import TestRunContext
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
    packaged = os.getenv("BOXTEAM_TEST_BROWSER_PACKAGED_WEB_ASSETS")
    if packaged is None:
        return request.getfixturevalue("web_workbench_assets")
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
    gateway_home = context.boxteam_home_for_node(request.node.nodeid)
    workspace_config_path = workspace_root / ".boxteam" / "workspace.jsonc"
    workspace_config = commentjson.loads(workspace_config_path.read_text(encoding="utf-8"))
    workspace_config["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})[
        "url"
    ] = f"http://127.0.0.1:{gateway_port}"
    workspace_config_path.write_text(
        json.dumps(workspace_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    seed_developer_tools_package(prepared_developer_tools_package, gateway_home)
    executable = os.environ.get("BOXTEAM_TEST_MANUAL_BROWSER_ELECTRON")
    web_assets = request.getfixturevalue("browser_workbench_assets") if executable is None else None
    with ExitStack() as lifetime:
        gateway = start_gateway_process(
            workspace_root=workspace_root,
            default_backend_url=None,
            port=gateway_port,
            artifacts_dir=artifacts / "gateway",
            boxteam_home=gateway_home,
            extra_env={"BOXTEAM_WEB_ASSETS": str(web_assets)} if web_assets else None,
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
            client.headers.update({"X-BoxTeam-Workspace-Id": workspace_id,
                                   "X-BoxTeam-Target-Gateway-Id": gateway_id})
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
                "BOXTEAM_E2E_BASE_URL": f"http://127.0.0.1:{gateway_port}",
                "BOXTEAM_E2E_FIXTURE": json.dumps(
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
                "BOXTEAM_E2E_RESULT_PATH": str(result_path),
                "BOXTEAM_E2E_SCREENSHOT_PATH": str(screenshot_path),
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
                "BOXTEAM_ELECTRON_EXECUTABLE": str(native),
                "BOXTEAM_ELECTRON_GATEWAY": environment["BOXTEAM_E2E_BASE_URL"],
                "BOXTEAM_ELECTRON_RUNTIME": str(context.runtime_root_for_node(request.node.nodeid) / "native"),
                "BOXTEAM_ELECTRON_ARTIFACTS": str(artifacts),
            })
        with chromium_temporary_environment(temporary) as temporary_environment:
            playwright_result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(project_root / "app/runtime/posix_job.py"),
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
            directory = workspace_root / ".boxteam/browser-manager/captures"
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
            **LOCAL_TOKEN_HEADERS, "X-BoxTeam-Workspace-Id": workspace_id, "X-BoxTeam-Target-Gateway-Id": gateway_id,
        }, timeout=20) as client:
            for _ in range(20):
                started = time.perf_counter()
                response = await client.get(f"/api/v1/resources/{browser_result['browser_id']}")
                duration_ms = (time.perf_counter() - started) * 1000
                response.raise_for_status()
                request_id = response.headers["X-Request-ID"]
                assert request_id == response.json()["request_id"]
                assert len(response.content) <= 512 * 1024
                samples.append({"duration_ms": duration_ms, "request_id": request_id, "response_bytes": len(response.content)})
        durations = sorted(sample["duration_ms"] for sample in samples)
        assert durations[18] <= 500 and durations[-1] <= 1500
        assert web_assets is not None
        (artifacts / "browser-resource-api.json").write_text(json.dumps({
            "asset_sha256": hashlib.sha256((web_assets / "out/main.js").read_bytes()).hexdigest(),
            "samples": samples, "p50_ms": durations[9], "p95_ms": durations[18], "max_ms": durations[-1],
        }, indent=2) + "\n", encoding="utf-8")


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
                r"https://[a-f0-9-]+\.boxteam-preview\.invalid/workspace-document/other-document\.html", destination,
            ):
                self.send_error(404)
                return
            redirects.append(destination)
            self.send_response(302)
            self.send_header("Location", destination)
            self.end_headers()

    def prepare(context: TestRunContext, model_port: int, gateway_port: int) -> Path:
        workspace = prepare_communication_workspace(context, model_port, gateway_port)
        path = workspace / ".boxteam" / "workspace.jsonc"
        config = commentjson.loads(path.read_text(encoding="utf-8"))
        config["settings"]["workspace"].setdefault("runtime", {}).setdefault("browser", {})["recording_max_bytes"] = recording_limit
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        return workspace

    async with open_communication_triad(
        context, prepare, ports=ports, browser_plugin_nodes=("b",),
        prepared_developer_tools_package=prepared_developer_tools_package,
        gateway_environment={"BOXTEAM_WEB_ASSETS": str(browser_workbench_assets)},
    ) as nodes:
        source, target = nodes["a"], nodes["b"]
        # 只在目标侧放文件，避免误读入口 Gateway 或第三个工作区时仍因同名装具通过。
        _prepare_html_preview(target.workspace, redirect_port)
        session = (await target.client.post("/api/v1/sessions", json={"title": "SSH Browser 验收"})).raise_for_status().json()["data"]
        chromium_path = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("google-chrome")
        assert chromium_path, "SSH Browser 验收需要 Chromium"
        result_path = artifacts / "manual-browser-connection-result.json"
        env = {
            "BOXTEAM_E2E_BASE_URL": str(source.client.base_url),
            "BOXTEAM_E2E_FIXTURE": json.dumps({
                "sessionId": session["session_id"], "threadId": session["thread_id"],
                "gatewayId": target.gateway_id, "workspaceId": target.workspace_id, "sshTarget": True,
                "recordingLimit": recording_limit,
            }),
            "BOXTEAM_E2E_RESULT_PATH": str(result_path),
            "BOXTEAM_E2E_SCREENSHOT_PATH": str(artifacts / "ssh-browser-failure.png"),
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
        }
        command = [
            sys.executable, str(context.project_root / "app/runtime/posix_job.py"), "--memory-limit-kb", "4194304",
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
        headers = {"X-BoxTeam-Target-Gateway-Id": target.gateway_id, "X-BoxTeam-Workspace-Id": target.workspace_id}
        url = "/api/v1/workspace/files/browser-captures"
        capture_ids = (await source.client.get(url, headers=headers)).raise_for_status().json()["data"]
        published = target.workspace / ".boxteam/browser-manager/captures"
        assert set(capture_ids) == {path.name for path in published.iterdir() if path.is_file()}
        assert not list((published / ".pending").iterdir())
        assert not (source.workspace / ".boxteam/browser-manager/captures").exists()
        assert not (nodes["c"].workspace / ".boxteam/browser-manager/captures").exists()
        recordings = [event["capture"] for event in result["recordingStates"] if event["phase"] == "saved"]
        assert [record["reason"] for record in recordings] == ["stopped", "limit", "authorization_changed"]
        assert len(capture_ids) == 4
        assert set(capture_ids) == {result["capture"]["id"], *(record["id"] for record in recordings)}
        download_url = "/api/v1/workspace/files/download"
        pending_id = "2000-01-01-00000000-0000-0000-0000-000000000001.webm"
        pending_file = published / ".pending" / pending_id
        pending_file.write_bytes(b"private staging fixture")
        for path in (f"browser-capture:{pending_id}", f".boxteam/browser-manager/captures/.pending/{pending_id}"):
            pending_response = await source.client.get(download_url, headers=headers, params={"path": path})
            assert pending_response.status_code in {403, 404}
        assert pending_id not in (await source.client.get(url, headers=headers)).raise_for_status().json()["data"]
        pending_file.unlink()
        async with httpx.AsyncClient(base_url=source.client.base_url, timeout=15) as revoked:
            denied = await revoked.get(download_url, headers=headers, params={"path": f"browser-capture:{capture_ids[0]}"})
            assert denied.status_code == 401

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
                params={"path": f"browser-capture:{capture_id}"})
            assert response.is_success and response.content == (published / capture_id).read_bytes()
            not_source = await source.client.get(download_url, params={"path": f"browser-capture:{capture_id}"})
            assert not_source.status_code == 404

        source_key = "gateway_mutable_override"
        source_path = f"/api/gateway/config/sources/{source_key}"
        config = (await target.client.get(source_path)).raise_for_status().json()["data"]
        document = commentjson.loads(config["jsonc"])
        document.setdefault("settings", {}).setdefault("gateway", {}).setdefault("permissions", {})["federation"] = {
            "default_effect": "allow", "rules": [{
                "capability": "read", "effect": "deny", "principal_ref": principal_ref_for_gateway(source.gateway_id),
            }],
        }
        edited = (await target.client.put(source_path, json={
            "gateway_id": target.gateway_id, "source_key": source_key, "jsonc": json.dumps(document),
            "base_file_digest": config["file_digest"], "base_layer_revision": config["layer_revision"],
            "base_layer_digest": config["layer_digest"], "expected_active_revision": config["active_revision"],
            "expected_active_digest": config["active_digest"], "idempotency_key": "revoke-browser-capture-read",
        })).raise_for_status().json()["data"]
        assert edited["edit"]["state"] == "active", edited
        async with asyncio.timeout(15):
            while True:
                status = (await target.client.get("/api/gateway/config/reload-status")).raise_for_status().json()["data"]
                if status["healthy"] and status["revision"] != config["active_revision"]:
                    break
                await asyncio.sleep(0.05)
        params = {"path": f"browser-capture:{capture_ids[0]}"}
        denied = await source.client.get(download_url, headers=headers, params=params)
        assert denied.status_code == 403, denied.text
        trusted = (await target.client.get(download_url, params=params)).raise_for_status()
        assert trusted.content == (published / capture_ids[0]).read_bytes()
