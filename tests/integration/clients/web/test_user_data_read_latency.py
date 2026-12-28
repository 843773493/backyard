"""按正式设置入口计时，远端文件读取在真实来源响应前增加 350 ms。"""

import asyncio
import json

import pytest

from app.gateway.control.user_data import OWN_FILES
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_configuration_entities import (
    _run_browser,
)
from tests.integration.clients.web.test_configuration_entities import (
    entity_assets as entity_assets,  # noqa: PLC0414
)
from tests.integration.gateway.test_memory_observation import _write
from tests.integration.gateway.test_user_data_import import _skill
from tests.support import target_gateway_network as network_support
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS


def delayed_files():
    app = network_support.create_gateway_app()

    async def delayed(scope, receive, send):
        if scope.get("path") == OWN_FILES:
            await asyncio.sleep(.35)
        await app(scope, receive, send)

    return delayed


@pytest.fixture
def read_network(request, monkeypatch, entity_assets):
    launch = network_support.start_gateway_process

    def start(**options):
        if options["artifacts_dir"].name == "gateway-b":
            options["asgi_app"] = __name__ + ":delayed_files"
        return launch(**options)

    monkeypatch.setenv("BACKYARD_RUNTIME_CONTROL_TOKEN", LOCAL_TOKEN_HEADERS["X-Local-Token"])
    monkeypatch.setattr(network_support, "start_gateway_process", start)
    return request.getfixturevalue("target_gateway_network")


@pytest.mark.asyncio
async def test_user_data_read_latency(read_network):
    network = read_network
    for client, home, gateway in zip(network.clients, network.gateway_homes, network.gateway_ids, strict=True):
        (home / "AGENTS.md").write_text("instructions-" + gateway)
        _skill(home, "bench-example", "skill-" + gateway)
        for i in range(32):
            _write(client, gateway, f"memory-{gateway}-{i:02d}")
    result = await _run_browser(network, "user_data_read_latency.mjs")
    rows = result["samples"]
    assert len({row["request_id"] for row in rows}) == len(rows) == 126
    remote = [json.loads(line) for line in network.observation_paths["gateway-b"].read_text().splitlines()]
    assert sum(item["path"] == OWN_FILES for item in remote) == 63
    # 暖读计至完整响应，单次硬上限不能被分位数掩盖。高延迟组包含装具施加的等待。
    for key, stats in result["stats"].items():
        assert stats["cold"]["bytes"] <= 512 * 1024 and stats["cold"]["api"] <= 3000, key
        assert stats["api"]["p95"] <= 500 and stats["api"]["max"] <= 1500, (key, stats)
