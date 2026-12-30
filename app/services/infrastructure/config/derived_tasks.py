"""Agent 派生用途的配置路径与模型依赖。触发和输入仍由各业务决定。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.domain.model_plan import ModelPlan

_MODEL_FIELDS = ("enabled", "model_plan_id")


@dataclass(frozen=True, slots=True)
class DerivedTaskDefinition:
    path: tuple[str, ...]
    label: str
    preferred_only: bool = False
    fields: tuple[str, ...] = _MODEL_FIELDS

    def settings(self, tasks: Mapping[str, Any]) -> Mapping[str, Any]:
        for key in self.path:
            tasks = tasks.get(key, {})
        return tasks

    def authorization_paths(
        self, agent_id: str, plan: ModelPlan, *, inherited: bool,
    ) -> tuple[tuple[str, ...], ...]:
        paths = (
            ("agents", agent_id, "derived_tasks", *self.path),
            ("llm", "model_plans", plan["model_plan_id"]),
            ("llm", "providers", plan["models"][0]["provider_id"]),
        )
        if inherited:
            paths += (("agents", agent_id, "model_plan_id"), ("session_defaults", "model_plan_by_agent", agent_id))
        return paths


DERIVED_TASKS = {
    "automatic": DerivedTaskDefinition(("session_naming", "automatic"), "后台自动命名 Automatic session title"),
    "suggestion": DerivedTaskDefinition(("session_naming", "suggestion"), "重命名推荐 Rename suggestion"),
    "composer_predictions": DerivedTaskDefinition(("composer_predictions",), "消息预测 Composer predictions", preferred_only=True),
    "idle": DerivedTaskDefinition(
        ("context_compaction", "idle"), "静默压缩 Idle context compaction",
        preferred_only=True, fields=(*_MODEL_FIELDS, "quiet_after", "trigger"),
    ),
}
