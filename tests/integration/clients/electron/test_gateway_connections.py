"""原生 Electron 连接管理，SSH 命令与隧道由原双 Gateway loopback 装具提供。"""

import json
import os
import shutil
from pathlib import Path

import pytest
from backyard_process_runtime import bounded_command_args

from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.target_gateway_network import TargetGatewayNetwork
from tests.support.workbench.electron_package import (
    electron_service_ports as electron_service_ports,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import (
    packaged_electron as packaged_electron,  # noqa: PLC0414
)
from tests.support.workbench.electron_package import run_electron_process


def test_native_gateway_connections(
    request: pytest.FixtureRequest, packaged_electron: Path, target_gateway_network: TargetGatewayNetwork,
) -> None:
    node = shutil.which("node")
    assert node
    context = target_gateway_network.context
    entry, _ = target_gateway_network.clients
    topology = json.loads((context.artifacts_dir / "topology.json").read_text())
    receipt = entry.post("/api/gateway/remote-gateways", json={
        "name": "配置连接 B", "host": "127.0.0.1", "port": 22, "username": "integration",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    }).raise_for_status()
    assert receipt.json()["request_id"] == receipt.headers["X-Request-ID"]
    runtime = context.runtime_root_for_node(request.node.nodeid)
    authority = runtime / "Xauthority"
    authority.touch(mode=0o600)
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304",
               "--timeout-seconds", "180", "--", "xvfb-run", "-a", "-f", str(authority), node,
               "tests/integration/clients/electron/gateway_connections.mjs"]
    with chromium_temporary_environment(runtime / "native-tmp") as temporary:
        status = run_electron_process(command, cwd=context.project_root,
            log=context.artifacts_dir / "native-gateway-driver.log", timeout=195, environment={
                **os.environ, **temporary,
                "BACKYARD_ELECTRON_EXECUTABLE": str(packaged_electron),
                "BACKYARD_ELECTRON_GATEWAY": str(entry.base_url).rstrip("/"),
                "BACKYARD_ELECTRON_RUNTIME": str(runtime), "BACKYARD_ELECTRON_ARTIFACTS": str(context.artifacts_dir),
                "BACKYARD_ELECTRON_CDP_PORT": str(integration_ports_for_file(context.test_file).port(62)),
            })
    assert status == 0, context.artifacts_dir
    result = json.loads((context.artifacts_dir / "native-gateway.json").read_text())
    assert result["phase"] == "complete" and result["errors"] == []
    close, = result["native"]["exits"]
    assert close["code"] == 0 and close["signal"] is None
