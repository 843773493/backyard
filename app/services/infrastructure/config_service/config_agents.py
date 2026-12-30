"""解析工作区 Agent 身份、默认方案和执行配置。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

from app.domain.model_plan import (
    AgentBehavior,
    AgentRequestParameters,
    ExecutionModelPlanBinding,
    ModelPlan,
    agent_request_overrides,
)
from app.services.infrastructure.config.derived_tasks import DERIVED_TASKS
from app.services.infrastructure.config.llm_resolution import LlmResolution
from app.services.infrastructure.config.snapshot import ConfigSnapshot
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventCursorGoneError,
    new_config_id,
)
from configs.inheritance import ConfigGraph
from configs.inheritance.values import ResolvedNode, json_pointer, thaw

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService


@dataclass(frozen=True, slots=True)
class DerivedTaskModelSettings:
    enabled: bool
    model_plan_id: str | None


@dataclass(frozen=True, slots=True)
class AgentNamingSettings:
    suggestion: DerivedTaskModelSettings
    automatic: DerivedTaskModelSettings
    instruction: str
    input_scope: Literal["latest_user_message", "recent_context"]


@dataclass(frozen=True, slots=True)
class IdleCompactionSettings:
    model: DerivedTaskModelSettings
    quiet_seconds: int
    trigger: Literal["at_deadline", "next_activity"]


@dataclass(frozen=True, slots=True)
class AgentDerivedTasks:
    session_naming: AgentNamingSettings
    idle_compaction: IdleCompactionSettings
    composer_predictions: DerivedTaskModelSettings


def _derived_task_model(settings: Mapping[str, Any]) -> DerivedTaskModelSettings:
    return DerivedTaskModelSettings(settings.get("enabled", False), settings.get("model_plan_id"))


def _derived_task_config_error(
    tasks: Mapping[str, Any], plans: Mapping[str, Any],
) -> tuple[tuple[str, ...], str] | None:
    naming = tasks.get("session_naming", {})
    if len(naming.get("instruction", "").encode("utf-8")) > 2048:
        return ("session_naming", "instruction"), "会话命名提示词超过 2048 字节"
    for task in DERIVED_TASKS.values():
        plan_id = task.settings(tasks).get("model_plan_id")
        if plan_id is not None and plan_id not in plans:
            return (*task.path, "model_plan_id"), f"派生任务引用了不可用的模型方案: model_plan_id={plan_id}"
    return None


def _validate_derived_task_references(graph: ConfigGraph, scope: ResolvedNode, agent_id: str) -> None:
    workspace = scope.settings["workspace"]
    tasks = workspace["agents"][agent_id].get("derived_tasks", {})
    error = _derived_task_config_error(tasks, workspace.get("llm", {}).get("model_plans", {}))
    if error is not None:
        relative, message = error
        path = ("workspace", "agents", agent_id, "derived_tasks", *relative)
        origin = scope.origins.locate(path)
        raise ValueError(f"{message}: source={graph.source_keys[origin.source_uri]}, field={json_pointer(path[1:])}")


class ConfigAgentsMixin:
    def idle_compaction_authorization(self, agent_id: str) -> tuple[IdleCompactionSettings, int] | None:
        service = cast("ConfigService", self)
        with service.publication_lock:
            snapshot = service.get_active_snapshot()
            agent = snapshot.read_only["agents"].get(agent_id, {})
            if not DERIVED_TASKS["idle"].settings(agent.get("derived_tasks", {})).get("enabled"):
                return None
            store = service._workspace_state_store
            if store is None:
                raise RuntimeError("静默摘要需要原工作区配置事件库")
            # 授权与配置游标必须属于同一次发布，不能读现有 Job 的冻结配置。
            with service.use_snapshot(snapshot):
                return self.get_agent_derived_tasks(agent_id).idle_compaction, store.config_event_high_water()

    def derived_authorization_cursor(self) -> int:
        store = cast("ConfigService", self)._workspace_state_store
        if store is None:
            raise RuntimeError("派生授权需要原工作区配置事件库")
        return store.config_event_high_water()

    def derived_authorization_continuous(self, cursor: int, paths: tuple[tuple[str, ...], ...]) -> bool:
        """用有界原应用事件证明授权连续，草稿和 staged 配置不会废弃机会。"""
        service = cast("ConfigService", self)
        store = service._workspace_state_store
        if store is None:
            return False
        high_water = store.config_event_high_water()
        if high_water == cursor:
            return True
        if not 0 < high_water - cursor <= 64:
            return False
        try:
            following = store.list_config_events(config_domain="workspace", after=cursor, limit=65)
        except ConfigEventCursorGoneError:
            return False
        # 订阅可用 0 从现存最早事件开始，授权证明必须保有完整连续的区间。
        if (len(following) != high_water - cursor or following[0].event_seq != cursor + 1
                or following[-1].event_seq != high_water):
            return False
        pointers = tuple(json_pointer(path) for path in paths)
        return not any(
            change == pointer or change == "/" or change.startswith(pointer + "/") or pointer.startswith(change + "/")
            for event in following if event.result == "applied"
            for change in event.applied_paths
            for pointer in pointers
        )

    def composer_predictions_enabled(self, agent_id: str) -> bool:
        snapshot = cast("ConfigService", self)._require_snapshot()
        agent = snapshot.read_only["agents"].get(agent_id, {})
        return bool(DERIVED_TASKS["composer_predictions"].settings(agent.get("derived_tasks", {})).get("enabled"))

    def get_agent_derived_tasks(self, agent_id: str) -> AgentDerivedTasks:
        service = cast("ConfigService", self)
        snapshot = service._require_snapshot()
        agent = snapshot.read_only["agents"].get(agent_id)
        if agent is None:
            raise ValueError(f"agent {agent_id} 不存在")
        tasks = agent.get("derived_tasks", {})
        naming = tasks.get("session_naming", {})
        idle = DERIVED_TASKS["idle"].settings(tasks)
        schema = service._load_schema(snapshot.schema_path)["$defs"]["agentDerivedTasks"]["properties"]
        naming_defaults = schema["session_naming"]["properties"]
        idle_defaults = schema["context_compaction"]["properties"]["idle"]["properties"]
        days, hours, minutes = map(int, idle.get("quiet_after", idle_defaults["quiet_after"]["default"]).split(":"))
        return AgentDerivedTasks(
            session_naming=AgentNamingSettings(
                suggestion=_derived_task_model(DERIVED_TASKS["suggestion"].settings(tasks)),
                automatic=_derived_task_model(DERIVED_TASKS["automatic"].settings(tasks)),
                instruction=naming.get("instruction", naming_defaults["instruction"]["default"]),
                input_scope=naming.get("input_scope", naming_defaults["input_scope"]["default"]),
            ),
            idle_compaction=IdleCompactionSettings(
                model=_derived_task_model(idle),
                quiet_seconds=days * 86400 + hours * 3600 + minutes * 60,
                trigger=idle.get("trigger", idle_defaults["trigger"]["default"]),
            ),
            composer_predictions=_derived_task_model(DERIVED_TASKS["composer_predictions"].settings(tasks)),
        )

    def _resolve_source_declarations(self, graph: ConfigGraph, *, validate: bool) -> None:
        service = cast("ConfigService", self)
        for node in graph.resolve_scope().chain:
            local = graph.local_settings(node).get("workspace", {})
            workspace = node.settings.get("workspace", {})
            llm = local.get("llm", {})
            source = graph.source_keys[node.origins.locate(("workspace",)).source_uri] if local else None
            if validate:
                for agent_id, agent in local.get("agents", {}).items():
                    plans = workspace.get("llm", {}).get("model_plans", {})
                    plan_id = agent.get("model_plan_id")
                    if plan_id is not None and plan_id not in plans:
                        raise ValueError(f"Agent 引用了在声明来源不可用的模型方案: source={source}, field=/agents/{agent_id}/model_plan_id, model_plan_id={plan_id}")
                    if "derived_tasks" in agent:
                        _validate_derived_task_references(graph, node, agent_id)
            providers = workspace.get("llm", {}).get("providers", {})
            source_graph = None
            recipes = {}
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
                        if validate:
                            key = (ref.provider_id, ref.model_id)
                            if key not in recipes:
                                source_graph.resolve_provider(ref.provider_id)
                                recipes[key] = service._llm_resolution.resolve_model_reference(
                                    source_graph, ref, expand_credentials=False,
                                )
                            parameters = value.get("request_options", {}).get("parameters", {})
                            LlmResolution.apply_plan_member_parameters(recipes[key], parameters)
                        else:
                            source_graph.resolve_provider(ref.provider_id)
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
        service._llm_resolution.voice_settings(graph)

        for agent_id, agent in config["agents"].items():
            plan_id = agent.get("model_plan_id")
            if plan_id is not None and plan_id not in config["llm"]["model_plans"]:
                origin = scope.origins.locate(("workspace", "agents", agent_id, "model_plan_id"))
                raise ValueError(f"Agent 引用了不存在的模型方案: source={graph.source_keys[origin.source_uri]}, field=/agents/{agent_id}/model_plan_id, model_plan_id={plan_id}")
            _validate_derived_task_references(graph, scope, agent_id)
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

    def _validate_workspace_session_defaults(
        self, snapshot: ConfigSnapshot, expected_overrides: tuple[tuple[str, str | None], ...] = (),
    ) -> None:
        config = snapshot.read_only
        defaults = self._session_defaults.read_workspace_session_defaults()
        agent = defaults.get("default_agent_id")
        if agent is not None and (not isinstance(agent, str) or agent not in config["agents"]):
            raise ValueError("工作区默认 Agent 引用了不存在的 Agent: field=default_agent_id")
        overrides = self._session_defaults.model_plan_overrides(defaults)
        if any(overrides.get(key) != value for key, value in expected_overrides):
            raise ConfigConflictError("派生任务继承的工作区默认方案已变化，请重新预览")
        for agent_id, plan_id in overrides.items():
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
            self._publish_session_default_change(json_pointer(("session_defaults", "model_plan_by_agent", agent_id)))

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
        agents = thaw(self.get_snapshot().read_only.get("agents", {}))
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

    def effective_model_plan_id(self, agent_id: str, model_plan_id: str | None) -> str:
        if model_plan_id is None:
            return self.get_workspace_default_model_plan_id(agent_id)
        return self.resolve_agent_model_plan_id(agent_id, model_plan_id)

    def get_model_plan(
        self, agent_id: str | None = None, model_plan_id: str | None = None, *, preferred_only: bool = False,
    ) -> ModelPlan:
        service = cast("ConfigService", self)
        snapshot = service._require_snapshot()
        with service.use_snapshot(snapshot):
            agent_id = self.validate_agent_id(agent_id)
            plan_id = self.effective_model_plan_id(agent_id, model_plan_id)
            return {
                "model_plan_id": plan_id,
                "config_revision": snapshot.revision,
                "model_plan_name": snapshot.read_only["llm"]["model_plans"][plan_id]["name"],
                "models": service._llm_resolution.plan_models(snapshot.graph, plan_id, preferred_only=preferred_only),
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
