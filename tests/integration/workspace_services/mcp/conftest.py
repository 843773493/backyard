"""MCP 协议测试的正式插件桥与真实 Gateway HTTP 路由。"""

from unittest.mock import Mock

import pytest

from tests.support.mcp.bridge_endpoint import (
    bridge_endpoint_factory as bridge_endpoint_factory,  # noqa: PLC0414 - 同目录测试共用
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - 同目录测试共用真实 HTTP MCP 服务
)
from tests.support.mcp.http_endpoint import (
    mcp_gateway_url as mcp_gateway_url,  # noqa: PLC0414 - 同目录测试共用正式 Gateway 路由
)


@pytest.fixture
def mcp_gateway_config(mcp_gateway_url: str) -> Mock:
    config = Mock()
    config.get_gateway_connection_url.return_value = mcp_gateway_url
    return config
