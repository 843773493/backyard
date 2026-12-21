"""Backyard 配置默认值、安装器和开发资产。"""

from typing import Annotated

GATEWAY_CONFIG_VERSION: Annotated[
    int, "backyard.version:gateway.config",
    "backyard.contract-files:gateway_schema.jsonc", "backyard.contract-files:gateway_inline.jsonc",
    "backyard.contract-files:migrations/gateway/*.py",
    "backyard.contract-files:/app/gateway/config/loader.py",
] = 6
WORKSPACE_CONFIG_VERSION: Annotated[
    int, "backyard.version:workspace.config",
    "backyard.contract-files:workspace_schema.jsonc", "backyard.contract-files:workspace_inline.jsonc",
    "backyard.contract-files:migrations/workspace/*.py",
    "backyard.contract-files:runtime.py",
] = 7
