"""由 Gateway 向目标 Workspace 交付记忆操作。"""

from typing import Annotated

from fastapi import Depends, Header

from app.agent_memory_http import MemoryEndpoint, memory_router
from app.api.deps import get_agent_memory_service, verify_local_token
from app.protocol.gateway_http import MEMORY_ACTOR_HEADER
from app.services.business.agent_memory_service import AgentMemoryService


def _workspace_memory(
    _: Annotated[str, Depends(verify_local_token)],
    actor: Annotated[str, Header(alias=MEMORY_ACTOR_HEADER, min_length=1)],
    service: Annotated[AgentMemoryService, Depends(get_agent_memory_service)],
) -> MemoryEndpoint:
    return service, actor


router = memory_router(_workspace_memory, prefix="/agent-memory")
