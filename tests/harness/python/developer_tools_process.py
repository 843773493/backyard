"""按正式插件管理合同启动开发工具插件进程的测试装具。"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.core.workspace_identity import (
    load_or_create_workspace_id,
    plugin_workspace_paths,
)
from configs.runtime import read_jsonc_object
from tests.harness.python.process_output import spawn_logged_process
from tests.support.processes.workspace import (
    ensure_local_port_available,
    terminate_process,
)


@dataclass(slots=True)
class DeveloperToolsPluginProcess:
    process: subprocess.Popen[str]
    root_url: str
    http_url: str
    token: str
    gateway_id: str
    workspace_id: str
    instance_id: str
    plugin_id: str

    @property
    def port(self) -> int:
        port = urlsplit(self.root_url).port
        assert port is not None
        return port

    @property
    def websocket_url(self) -> str:
        return f"{self.root_url.replace('http://', 'ws://', 1)}/services/socket/{self.plugin_id}"

    @property
    def headers(self) -> dict[str, str]:
        return {
            "X-Local-Token": self.token,
            "X-Backyard-Workspace-Id": self.workspace_id,
            "X-Backyard-Resource-Owner": f"workspace-{self.plugin_id}",
        }


def start_developer_tools_plugin(
    *,
    plugin_id: str,
    backend_port: int,
    workspace_root: str,
    artifacts_dir: Path,
    prepared_package_root: Path,
) -> DeveloperToolsPluginProcess:
    """以 Gateway 提供的插件环境、身份和服务清单启动真实 Node 包入口。"""

    ensure_local_port_available(backend_port, service_name=f"{plugin_id} 插件测试服务")
    project_root = Path.cwd().resolve()
    node_bin = shutil.which("node")
    if node_bin is None:
        raise RuntimeError("未找到 node，无法启动开发工具插件进程")

    workspace = Path(workspace_root).resolve(strict=True)
    workspace_id = load_or_create_workspace_id(workspace)
    gateway_id = f"test-gateway-{secrets.token_hex(8)}"
    instance_id = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    manifest = read_jsonc_object(prepared_package_root / "plugin.jsonc")
    plugin = next(item for item in manifest["plugins"] if item["id"] == plugin_id)
    entrypoint, *arguments = plugin["entrypoint"]
    services = [
        {field: service[field] for field in ("service_id", "service_type", "protocol")}
        for service in plugin["contributes"]["services"]
    ]
    working_directory = artifacts_dir / f"{plugin_id}-plugin-{instance_id}"
    working_directory.mkdir(parents=True)
    identity = {
        "gateway_id": gateway_id,
        "package_id": manifest["package_id"],
        "package_version": manifest["version"],
        "plugin_id": plugin_id,
        "workspace_id": workspace_id,
        "instance_scope": plugin["instance_scope"],
        "instance_id": instance_id,
        "management_protocol_version": plugin["management_protocol_version"],
        "extension_contract_version": manifest["extension_contract_version"],
        "services": services,
    }
    env = {
        **os.environ,
        "BACKYARD_PROJECT_ROOT": str(project_root),
        "WORKSPACE_ROOT": str(workspace),
        "BACKYARD_WORKSPACE_ID": workspace_id,
        "BACKYARD_RUNTIME_CONTROL_TOKEN": token,
        "BACKYARD_PLUGIN_PORT": str(backend_port),
        "BACKYARD_PLUGIN_INSTANCE": json.dumps(identity),
        "BACKYARD_RUNTIME_OBSERVATION": json.dumps({"instance_id": instance_id, "revision": "test-startup",
            "telemetry": {"enabled": False, "sample_ratio": 1, "sample_buffer_limit": 256},
            "statistics": {"enabled": False, "collection_interval_ms": 5000}}),
    }
    if plugin_id in {"terminal", "browser"}:
        env["BACKYARD_PLUGIN_WORKSPACE"] = plugin_workspace_paths(
            workspace, workspace_id=workspace_id, plugin_id=plugin_id, instance_id=instance_id,
        )
    process, logs = spawn_logged_process(
        [node_bin, str(prepared_package_root.resolve() / entrypoint), *arguments],
        cwd=working_directory,
        env=env,
        artifacts_dir=artifacts_dir,
        log_name=f"{plugin_id}-plugin",
    )
    root_url = f"http://127.0.0.1:{backend_port}"
    http_url = f"{root_url}/services/http"
    try:
        deadline = time.monotonic() + 30
        with httpx.Client(timeout=1, trust_env=False) as client:
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"{plugin_id} 插件在 ready 前退出: exit_code={process.returncode}")
                try:
                    response = client.get(
                        f"{root_url}/internal/plugin/status",
                        headers={"X-Local-Token": token},
                    )
                    response.raise_for_status()
                    receipt = response.json()
                    break
                except httpx.ConnectError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{plugin_id} 插件未在期限内 ready") from None
                    time.sleep(0.025)
        expected = {
            **identity,
            "status": "ready",
            "capabilities": ["status", "shutdown", "observation"],
        }
        for field, value in expected.items():
            if receipt.get(field) != value:
                raise RuntimeError(
                    f"{plugin_id} 插件 ready 身份不匹配: field={field}, expected={value!r}, actual={receipt.get(field)!r}"
                )
        return DeveloperToolsPluginProcess(process, root_url, http_url, token, gateway_id, workspace_id, instance_id, plugin_id)
    except BaseException as startup_error:
        try:
            terminate_process(process)
        except BaseException as cleanup_error:  # noqa: BLE001 — 保留启动与清理两个原始失败。
            raise BaseExceptionGroup(f"{plugin_id} 插件启动与进程清理均失败", [startup_error, cleanup_error]) from None
        for path in logs:
            startup_error.add_note(f"{plugin_id} 插件日志：{path}")
        raise


def stop_developer_tools_plugin(service: DeveloperToolsPluginProcess) -> None:
    """经插件管理合同请求关闭，等待同一 owner 的真实 Node 进程退出。"""

    process = service.process
    if process.poll() is not None:
        return
    with httpx.Client(timeout=10, trust_env=False) as client:
        response = client.post(
            f"{service.root_url}/internal/plugin/shutdown",
            headers={"X-Local-Token": service.token},
            json={},
        )
        response.raise_for_status()
        receipt = response.json()
    if receipt != {"accepted": True, "process_id": process.pid, "instance_id": service.instance_id}:
        raise RuntimeError(f"{service.plugin_id} 插件 shutdown 回执与持有进程不匹配: {receipt}")
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{service.plugin_id} 插件收到 shutdown 后未退出: pid={process.pid}") from None
