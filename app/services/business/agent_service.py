from __future__ import annotations

import asyncio

from app.schemas.internal_v2.agent import AgentDTO
from app.services.infrastructure.config_service import ConfigService


class AgentService:
    def __init__(self, *, config_service: ConfigService):
        self._config_service = config_service

    async def list(self) -> list[AgentDTO]:
        return await asyncio.to_thread(self._list)

    def _list(self) -> list[AgentDTO]:
        config = self._config_service
        with config.publication_lock:
            snapshot = config.get_snapshot()
            agents = config.list_agents()
            agent_override = config.get_workspace_default_agent_override()
            default_agent_id = agent_override or config.get_default_agent_id()
            overrides = config.get_workspace_model_plan_overrides()
        with config.use_snapshot(snapshot):
            return [
                AgentDTO(
                    agent_id=agent_id,
                    name=agent["name"],
                    description=agent.get("description"),
                    default_model_plan_id=overrides.get(agent_id, agent.get("model_plan_id", "")),
                    workspace_default_model_plan_id=overrides.get(agent_id),
                    tools=sorted(config.resolve_agent_tool_policy(agent_id).enabled_names),
                    capabilities=list(agent.get("tags", [])),
                    workspace_default=agent_id == default_agent_id,
                    workspace_default_override=agent_id == agent_override,
                )
                for agent_id, agent in agents.items()
            ]

    async def set_workspace_default_agent(self, agent_id: str | None) -> list[AgentDTO]:
        await asyncio.to_thread(self._config_service.set_workspace_default_agent, agent_id)
        return await self.list()

    async def set_workspace_default_model_plan(
        self,
        agent_id: str,
        model_plan_id: str | None,
    ) -> list[AgentDTO]:
        await asyncio.to_thread(self._config_service.set_workspace_default_model_plan, agent_id, model_plan_id)
        return await self.list()

    async def get(self, agent_id: str) -> AgentDTO:
        agent_dtos_by_id = {agent.agent_id: agent for agent in await self.list()}
        if agent_id not in agent_dtos_by_id:
            raise ValueError(f"Agent {agent_id} not found")
        return agent_dtos_by_id[agent_id]
