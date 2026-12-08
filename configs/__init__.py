"""BoxTeam 配置默认值、安装器和开发资产。"""

from typing import Annotated

GATEWAY_CONFIG_VERSION: Annotated[
    int, "boxteam.version:gateway.config",
    "boxteam.contract-files:gateway_schema.jsonc", "boxteam.contract-files:gateway_inline.jsonc",
    "boxteam.contract-files:migrations/gateway/*.py",
    "boxteam.contract-files:/app/gateway/config/loader.py",
] = 6
WORKSPACE_CONFIG_VERSION: Annotated[
    int, "boxteam.version:workspace.config",
    "boxteam.contract-files:workspace_schema.jsonc", "boxteam.contract-files:workspace_inline.jsonc",
    "boxteam.contract-files:migrations/workspace/*.py",
    "boxteam.contract-files:runtime.py",
] = 6
