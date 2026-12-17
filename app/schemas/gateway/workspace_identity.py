"""Gateway 与 Workspace 共同构成的稳定工作区身份。"""

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId


# 类名参与公开 OpenAPI 组件命名。
class GatewaySearchWorkspaceOwnerDTO(BaseModel, frozen=True):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: CanonicalGatewayId = Field(min_length=1)
    workspace_id: CanonicalWorkspaceId = Field(min_length=1, description="目标后端的稳定 workspace UUID，不是任一 Gateway 的路由别名")
