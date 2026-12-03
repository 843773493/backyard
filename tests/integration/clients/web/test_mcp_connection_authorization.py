"""真实 Web→Gateway→Agent→OAuth/MCP；模型响应复用 model_stream。"""

from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.authorization import (
    discovery_plan as discovery_plan,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.http_endpoint import (
    http_schema_endpoint_factory as http_schema_endpoint_factory,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.oauth_server import (
    oauth_endpoint_factory as oauth_endpoint_factory,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.product_control import (
    product_case as product_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.product_control import (
    product_workspace as product_workspace,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import (
    mcp_browser_runner as mcp_browser_runner,  # noqa: PLC0414 - pytest fixture
)
from tests.support.mcp.web_authorization import verify_web_authorization


async def test_web_authorization_reaches_original_owner_then_discovers_and_executes(
    product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, web_workbench_assets,
):
    await verify_web_authorization(
        product_case, oauth_endpoint_factory, http_schema_endpoint_factory, discovery_plan, mcp_browser_runner, web_workbench_assets,
    )
