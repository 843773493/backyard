"""真实 C 工作台经配对连接配置 A，A 的共享来源 B 已停机。SSH 走原回环装具。"""

import json
from pathlib import Path
from uuid import uuid4

import commentjson
import pytest

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_configuration_entities import (
    _pair_user_data,
    _run_browser,
)
from tests.integration.clients.web.test_configuration_entities import (
    entity_assets as entity_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_configuration_entities import (
    user_data_network as user_data_network,  # noqa: PLC0414
)
from tests.integration.gateway.test_gateway_config_source_network import _edit_request
from tests.integration.gateway.test_user_data_import import _select
from tests.integration.gateway.test_user_data_routing import (
    third_gateway as third_gateway,  # noqa: PLC0414
)
from tests.support.target_gateway_network import (
    TargetGatewayNetwork,
    read_http_observations,
)


@pytest.fixture(scope="module", autouse=True)
def workspace_with_shared_defaults(integration_workspace_config_path: str) -> None:
    # 本场景需要可选的后端共享层与工作区层。只改本文件的隔离工作区模板副本。
    path = Path(integration_workspace_config_path)
    config = commentjson.loads(path.read_text())
    config["extends"] = "user:workspace_local"
    path.write_text(json.dumps(config, ensure_ascii=False))


async def test_user_data_other_categories_keep_configured_gateway(
    user_data_network: TargetGatewayNetwork, third_gateway,
) -> None:
    network = user_data_network
    entry, entry_home = third_gateway
    owner = network.clients[0]
    target = _pair_user_data(network, entry, 0, "配置目标 A", "settings-a")
    remote = _pair_user_data(network, owner, 1, "离线来源 B", "settings-b")
    _select(owner, {"shared_source": remote})
    # 子层保存为本机，但同一次提交含需重启项。实际选择仍是父层 B。
    source = "/api/gateway/config/sources/gateway_local_mutable_override"
    current = owner.get(source).raise_for_status().json()["data"]
    candidate = commentjson.loads(current["jsonc"])
    candidate["settings"]["gateway"] = {
        "user_data": {"shared_source": {"gateway_id": None, "connection_id": None}},
        "runtime": {"gateway": {"process": {"health": {"request_timeout_seconds": 3}}}},
    }
    saved = owner.put(source, json=_edit_request(current, json.dumps(candidate), uuid4().hex)).raise_for_status().json()["data"]
    assert saved["edit"]["state"] == "pending_restart" and saved["effective"]["user_data"]["shared_source"] == remote
    network.stop_gateway(1)
    paths = [home / "config" / name for home in (*network.gateway_homes, entry_home)
             for name in ("gateway.jsonc", "gateway_local.jsonc", "workspace.jsonc", "workspace_local.jsonc")]
    paths.append(network.workspace_roots[0] / ".bkyd/workspace.jsonc")
    before = [path.read_bytes() for path in paths]
    active = entry.get("/api/gateway/workspaces").raise_for_status().json()["data"]["active_workspace"]
    result = await _run_browser(network, "configuration_user_navigation.mjs",
                                baseUrl=str(entry.base_url), target=target, remote=remote)
    assert [path.read_bytes() for path in paths] == before
    assert entry.get("/api/gateway/workspaces").raise_for_status().json()["data"]["active_workspace"] == active
    for receipt in result["receipts"]:
        identity = receipt["requestId"]
        assert not read_http_observations(network.observation_paths["gateway-b"], identity)
        key = "backend-a" if receipt["path"].startswith("/api/v1/") else "gateway-a"
        observations = read_http_observations(network.observation_paths[key], identity)
        assert any(row["status"] == 200 and row["response_request_id"] == identity for row in observations), observations
