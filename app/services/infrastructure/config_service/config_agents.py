"""ConfigAgentsMixin：ConfigService 的 agent 身份解析、默认值与 agent-runtime 配置方法族（纯搬迁）。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from app.domain.model_plan import (
    AgentBehavior,
    AgentRequestParameters,
    ExecutionModelPlanBinding,
    ModelPlan,
    agent_request_overrides,
)
from app.services.infrastructure.config.llm_resolution import LlmResolution
from app.services.infrastructure.config.snapshot import ConfigSnapshot
from app.services.infrastructure.config.state import new_config_id
from configs.inheritance import ConfigGraph

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


@dataclass(frozen=True, slots=True)
class SessionNamingSettings:
    mode: str
    model_plan_id: str | None
    instruction: str
    input_scope: str


class ConfigAgentsMixin:
    @staticmethod
    def _validate_session_naming(config: Mapping[str, Any], *, source: str | None) -> None:
        llm = config.get("llm", {})
        naming = llm.get("tasks", {}).get("session_naming", {})
        field = f"source={source}, field=/llm/tasks/session_naming"
        if len(naming.get("instruction", "").encode("utf-8")) > 2048:
            raise ValueError(f"会话命名提示词超过 2048 字节: {field}/instruction")
        if naming.get("mode", "off") != "off" and naming.get("model_plan_id") not in llm.get("model_plans", {}):
            raise ValueError(f"会话命名必须选择在当前来源可用的模型方案: {field}/model_plan_id")

    def get_session_naming_settings(self) -> SessionNamingSettings:
        service = cast("ConfigService", self)
        naming = service._require_snapshot().read_only["llm"].get("tasks", {}).get("session_naming", {})
        defaults = service._load_schema()["$defs"]["sessionNaming"]["properties"]
        return SessionNamingSettings(
            mode=naming.get("mode", defaults["mode"]["default"]),
            model_plan_id=naming.get("model_plan_id"),
            instruction=naming.get("instruction", defaults["instruction"]["default"]),
            input_scope=naming.get("input_scope", defaults["input_scope"]["default"]),
        )

    def _resolve_source_declarations(self, graph: ConfigGraph, *, validate: bool) -> None:
        service = cast("ConfigService", self)
        for node in graph.resolve_scope().chain:
            local = graph.local_settings(node).get("workspace", {})
            workspace = node.settings.get("workspace", {})
            llm = local.get("llm", {})
            source = graph.source_keys[node.origins.locate(("workspace",)).source_uri] if local else None
            if validate:
                if "tasks" in llm or "model_plans" in llm:
                    self._validate_session_naming(workspace, source=source)
                for agent_id, agent in local.get("agents", {}).items():
                    plan_id = agent.get("model_plan_id")
                    if plan_id is not None and plan_id not in workspace.get("llm", {}).get("model_plans", {}):
                        raise ValueError(f"Agent 引用了在声明来源不可用的模型方案: source={source}, field=/agents/{agent_id}/model_plan_id, model_plan_id={plan_id}")
            providers = workspace.get("llm", {}).get("providers", {})
            source_graph = None
            for plan_id, plan in llm.get("model_plans", {}).items():
                declarations = []
                if "primary" in plan:
                    declarations.append(("primary", plan["primary"]))
                declarations.extend((f"fallbacks/{index}", ref) for index, ref in enumerate(plan.get("fallbacks", ())))
                for member, value in declarations:
                    path = f"/llm/model_plans/{plan_id}/{member}"
                    try:
                        ref = LlmResolution.member_reference(value)
                        if ref.model_id not in providers.get(ref.provider_id, {}).get("models", {}):
                            if validate:
                                raise ValueError(f"模型引用在声明来源不可用: {ref.provider_id}/{ref.model_id}")
                            continue
                        if source_graph is None:
                            source_graph = graph.at_scope(node)
                        source_graph.resolve_provider(ref.provider_id)
                        if validate:
                            parameters = value.get("request_options", {}).get("parameters", {})
                            service._llm_resolution.resolve_plan_member(source_graph, ref, parameters)
                        else:
                            source_graph.resolve_model(ref.provider_id, ref.model_id)
                    except (ValueError, TypeError) as error:
                        raise ValueError(f"模型方案成员无效: source={source}, field={path}, {error}") from error

    def _validate_agent_definition_references(
        self, snapshot: ConfigSnapshot, *, models: Sequence[dict[str, Any]] = (),
    ) -> None:
        service = cast("ConfigService", self)
        graph = snapshot.graph
        config = snapshot.read_only
        if config["default_agent"] not in config["agents"]:
            raise ValueError("default_agent 引用了不存在的 Agent")
        scope = graph.resolve_scope()

        for agent_id, agent in config["agents"].items():
            plan_id = agent.get("model_plan_id")
            if plan_id is not None and plan_id not in config["llm"]["model_plans"]:
                origin = scope.origins.locate(("workspace", "agents", agent_id, "model_plan_id"))
                raise ValueError(f"Agent 引用了不存在的模型方案: source={graph.source_keys[origin.source_uri]}, field=/agents/{agent_id}/model_plan_id, model_plan_id={plan_id}")
        recipes = {(model["provider_id"], model["model_id"]): model for model in models}
        for plan_id in config["llm"]["model_plans"]:
            for index, (reference, parameters) in enumerate(LlmResolution.plan_members(config, plan_id)):
                path = ("primary",) if index == 0 else ("fallbacks", str(index - 1))
                try:
                    key = (reference.provider_id, reference.model_id)
                    if key not in recipes:
                        recipes[key] = service._llm_resolution.resolve_model_reference(graph, reference, expand_credentials=False)
                    LlmResolution.apply_plan_member_parameters(recipes[key], parameters)
                except (ValueError, TypeError) as error:
                    origin = scope.origins.locate(("workspace", "llm", "model_plans", plan_id, *path))
                    raise ValueError(f"模型方案成员无效: source={graph.source_keys[origin.source_uri]}, field=/llm/model_plans/{plan_id}/{'/'.join(path)}; {error}") from error
        self._validate_workspace_session_defaults(snapshot)

    def _validate_workspace_session_defaults(self, snapshot: ConfigSnapshot) -> None:
        config = snapshot.read_only
        defaults = self._session_defaults.read_workspace_session_defaults()
        agent = defaults.get("default_agent_id")
        if agent is not None and (not isinstance(agent, str) or agent not in config["agents"]):
            raise ValueError("工作区默认 Agent 引用了不存在的 Agent: field=default_agent_id")
        for agent_id, plan_id in self._session_defaults.model_plan_overrides(defaults).items():
            if agent_id not in config["agents"] or plan_id not in config["llm"]["model_plans"]:
                raise ValueError(f"工作区默认模型方案引用无效: field=model_plan_by_agent/{agent_id}, model_plan_id={plan_id}")

    def get_default_agent_id(self) -> str:
        snapshot = cast("ConfigService", self)._require_snapshot()
        config = snapshot.read_only
        default_agent_id = config["default_agent"]
        if default_agent_id not in config["agents"]:
            raise ValueError(f"default_agent 引用了不存在的 Agent: {default_agent_id}")
        return default_agent_id

    def get_workspace_default_agent_id(self) -> str:
        return self._session_defaults.get_workspace_default_agent_id()

    def get_workspace_default_agent_override(self) -> str | None:
        return self._session_defaults.get_workspace_default_agent_override()

    def get_workspace_default_model_plan_id(self, agent_id: str) -> str:
        with cast("ConfigService", self).publication_lock:
            return self._session_defaults.get_workspace_default_model_plan_id(agent_id)

    def get_workspace_model_plan_overrides(self) -> dict[str, str]:
        return self._session_defaults.model_plan_overrides()

    def set_workspace_default_agent(self, agent_id: str | None) -> None:
        with cast("ConfigService", self).publication_lock:
            self._session_defaults.set_workspace_default_agent(agent_id)
            self._publish_session_default_change("/session_defaults/default_agent_id")

    def set_workspace_default_model_plan(self, agent_id: str, model_plan_id: str | None) -> None:
        with cast("ConfigService", self).publication_lock:
            self._session_defaults.set_workspace_default_model_plan(agent_id, model_plan_id)
            self._publish_session_default_change("/session_defaults/model_plan_by_agent")

    def _publish_session_default_change(self, path: str) -> None:
        service = cast("ConfigService", self)
        store = service._workspace_state_store
        if store is not None:
            active = store.get_active_config_snapshot(service._CONFIG_DOMAIN)
            store.append_config_event(
                event_id=new_config_id("session_defaults"), config_domain=service._CONFIG_DOMAIN,
                candidate_id=None, attempt_id=None, apply_id=None, idempotency_key=None,
                commit_revision=None, active_revision=active.active_revision if active else None,
                pending_revision=None, source="session-defaults", result="applied",
                activation_scope="next_session", changed_paths=(path,), applied_paths=(path,),
            )

    def resolve_new_session_agent_id(self, agent_id: str | None) -> str:
        return self._session_defaults.resolve_new_session_agent_id(agent_id)

    def _normalize_agent_id(self, agent_id: str | None) -> str:
        return self.get_default_agent_id() if agent_id is None else agent_id

    def resolve_agent_id(self, agent_id: str | None) -> str:
        return self._normalize_agent_id(agent_id)

    def validate_agent_id(self, agent_id: str | None) -> str:
        resolved_agent_id = self._normalize_agent_id(agent_id)
        config = cast("ConfigService", self)._require_snapshot().read_only
        agents = config.get("agents", {})

        if resolved_agent_id not in agents:
            raise ValueError(f"agent {resolved_agent_id} 不存在")

        return resolved_agent_id

    def list_agents(self) -> dict[str, dict[str, Any]]:
        config = self._get_effective_config()
        agents = config.get("agents", {})
        if not isinstance(agents, dict):
            raise ValueError("agents 配置必须是对象")
        return agents

    def get_agent_behavior(self, agent_id: str | None = None) -> AgentBehavior:
        resolved_agent_id = self.validate_agent_id(agent_id)
        target_agent = cast("ConfigService", self)._require_snapshot().read_only["agents"][resolved_agent_id]
        instructions = target_agent["instructions"]
        execution_cfg = target_agent.get("execution", {})
        if not isinstance(execution_cfg, Mapping):
            raise TypeError(f"agent {resolved_agent_id} 的 execution 配置必须是对象")
        require_delegated_report = execution_cfg.get(
            "require_delegated_report",
            False,
        )
        if not isinstance(require_delegated_report, bool):
            raise TypeError(
                f"agent {resolved_agent_id} 的 "
                "execution.require_delegated_report 必须是布尔值"
            )

        return {
            "system_prompt": instructions["system_prompt"],
            # 未配置说明时只有软件身份事实；不在 Python 另设提示词正文兜底。
            "runtime_identity_description": instructions.get("runtime_identity", {}).get("description", ""),
            "require_delegated_report": require_delegated_report,
        }

    def get_agent_request_parameters(self, agent_id: str) -> AgentRequestParameters:
        snapshot = cast("ConfigService", self)._require_snapshot()
        return agent_request_overrides(snapshot.read_only["agents"][self.validate_agent_id(agent_id)].get("model", {}))

    def resolve_agent_model_plan_id(self, agent_id: str | None, model_plan_id: str | None = None) -> str:
        snapshot = cast("ConfigService", self)._require_snapshot()
        config = snapshot.read_only
        agent_id = config["default_agent"] if agent_id is None else agent_id
        if agent_id not in config["agents"]:
            raise ValueError(f"agent {agent_id} 不存在")
        plan_id = config["agents"][agent_id].get("model_plan_id") if model_plan_id is None else model_plan_id
        if plan_id is None:
            raise ValueError(f"Agent 尚未配置默认模型方案，请在设置中选择模型方案: agent_id={agent_id}")
        return self.validate_model_plan_id(plan_id)

    def validate_model_plan_id(self, plan_id: str) -> str:
        config = cast("ConfigService", self)._require_snapshot().read_only
        if plan_id not in config["llm"]["model_plans"]:
            raise ValueError(f"模型方案不存在: model_plan_id={plan_id}")
        return plan_id

    def get_model_plan(
        self, agent_id: str | None = None, model_plan_id: str | None = None,
    ) -> ModelPlan:
        service = cast("ConfigService", self)
        snapshot = service._require_snapshot()
        with service.use_snapshot(snapshot):
            agent_id = self.validate_agent_id(agent_id)
            plan_id = (self.get_workspace_default_model_plan_id(agent_id) if model_plan_id is None
                       else self.resolve_agent_model_plan_id(agent_id, model_plan_id))
            members = LlmResolution.plan_members(snapshot.read_only, plan_id)
            return {
                "model_plan_id": plan_id,
                "config_revision": snapshot.revision,
                "model_plan_name": snapshot.read_only["llm"]["model_plans"][plan_id]["name"],
                "models": [service._llm_resolution.resolve_plan_member(snapshot.graph, ref, parameters)
                           for ref, parameters in members],
            }

    def get_agent_runtime_config(
        self, agent_id: str | None = None, model_plan_id: str | None = None,
    ) -> ExecutionModelPlanBinding:
        service = cast("ConfigService", self)
        with service.use_snapshot(service._require_snapshot()):
            resolved_agent_id = self.validate_agent_id(agent_id)
            return {
                **self.get_agent_behavior(resolved_agent_id),
                **self.get_agent_request_parameters(resolved_agent_id),
                **self.get_model_plan(resolved_agent_id, model_plan_id),
            }


__all__ = ["ConfigAgentsMixin"]
