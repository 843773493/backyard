from __future__ import annotations

import argparse
import json
from pathlib import Path

import httpx
import psutil

from app.core.identifier import validate_gateway_id
from app.gateway.credentials import FederationCredentialStore, load_or_create_gateway_id


def _listens_on_gateway_port(process: psutil.Process, port: int) -> bool:
    return any(
        listener.status == psutil.CONN_LISTEN
        and listener.laddr.port == port
        and listener.laddr.ip in ("127.0.0.1", "0.0.0.0")
        for listener in process.net_connections(kind="tcp4")
    )


def _pairing_target(port: int) -> tuple[Path, str]:
    # 健康回执只指出进程。签发位置取同一系统用户有权读取的实际进程环境。
    with httpx.Client(trust_env=False, timeout=5) as client:
        response = client.get(f"http://127.0.0.1:{port}/api/gateway/health")
        response.raise_for_status()
        payload = response.json()
    health = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(health, dict):
        raise TypeError(f"端口 {port} 未返回 Gateway 健康回执")
    pid = health.get("process_id")
    if type(pid) is not int or pid <= 0:
        raise ValueError(f"端口 {port} 的 Gateway 健康回执缺少实际进程 ID")
    gateway_id = validate_gateway_id(health.get("gateway_id"))
    process = psutil.Process(pid)
    environment = process.environ()
    if not _listens_on_gateway_port(process, port):
        # Launcher 持有换代入口时，健康回执来自当前 Gateway 子进程。
        control = json.loads(environment.get("BACKYARD_LAUNCHER_CONTROL", "{}"))
        launcher_pid = control.get("pid")
        if not any(
            parent.pid == launcher_pid and _listens_on_gateway_port(parent, port)
            for parent in process.parents()
        ):
            raise ValueError(f"端口 {port} 不由目标 Gateway 或其 Launcher 监听，请填写 Gateway 端口")
    root = environment.get("BACKYARD_GATEWAY_ROOT")
    if root:
        gateway_root = Path(root)
    elif home := environment.get("BACKYARD_HOME"):
        gateway_root = Path(home) / "state" / "gateway"
    else:
        raise ValueError(f"端口 {port} 的 Gateway 进程未声明 Home")
    gateway_root = gateway_root.expanduser()
    if not gateway_root.is_absolute():
        gateway_root = Path(process.cwd()) / gateway_root
    if load_or_create_gateway_id(gateway_root / "identity.json", read_only=True) != gateway_id:
        raise ValueError(f"端口 {port} 的 Gateway 回执与本机进程身份不一致")
    return gateway_root, gateway_id


def issue_federation_token(
    *,
    gateway_port: int,
    connection_id: str,
    peer_gateway_id: str,
    expected_gateway_id: str | None = None,
) -> dict[str, str]:
    if not 1 <= gateway_port <= 65535:
        raise ValueError("Gateway 配对端口必须在 1 到 65535 之间")
    gateway_root, gateway_id = _pairing_target(gateway_port)
    if gateway_id == peer_gateway_id:
        raise ValueError(f"端口 {gateway_port} 指向发起配对的 Gateway 自身")
    if expected_gateway_id is not None and gateway_id != expected_gateway_id:
        raise ValueError(
            f"端口 {gateway_port} 的 Gateway 身份已变更：预期 {expected_gateway_id}，实际 {gateway_id}"
        )
    credential = FederationCredentialStore(
        storage_path=gateway_root / "credentials" / "federation.json"
    ).issue(
        connection_id=connection_id,
        peer_gateway_id=peer_gateway_id,
        issued_via_ssh_pairing=True,
    )
    # 签发来源只保存在被连 Gateway 的本地凭据记录，不随令牌返回给拨号端。
    return {
        "connection_id": credential.connection_id,
        "peer_gateway_id": credential.peer_gateway_id,
        "token": credential.token,
        "expires_at": credential.expires_at.isoformat(),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway-port", default=8014, type=int, help="目标 Gateway 端口（默认 8014）")
    parser.add_argument("--connection-id", required=True)
    parser.add_argument("--peer-gateway-id", required=True)
    parser.add_argument("--expected-gateway-id")
    parser.add_argument("--json", action="store_true")
    arguments = parser.parse_args()
    try:
        result = issue_federation_token(
            gateway_port=arguments.gateway_port,
            connection_id=arguments.connection_id,
            peer_gateway_id=arguments.peer_gateway_id,
            expected_gateway_id=arguments.expected_gateway_id,
        )
    except (TypeError, ValueError, httpx.HTTPError, psutil.Error) as error:
        parser.exit(1, f"Gateway 配对失败（端口 {arguments.gateway_port}）：{error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
