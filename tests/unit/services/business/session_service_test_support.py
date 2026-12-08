"""SessionService 单测的隔离工作区与配置替身。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from threading import RLock

from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_test_workspace

PRIMARY_PLAN = "default"
BACKUP_PLAN = "backup"


def prepare_session_test_workspace(
    *,
    test_file: Path,
    node_id: str,
    template_items: tuple[str, ...] | None = None,
) -> tuple[TestRunContext, Path, Path]:
    """在正式测试输出树内创建节点隔离工作区，可只复制需要的模板项。"""
    context = TestRunContext.from_test_file(test_file).prepare()
    workspace_fixture_root = context.runtime_root_for_node(node_id)
    workspace_root = workspace_fixture_root / "workspace"
    template_root = context.project_root / "tests" / "fixtures" / "workspaces" / "default_test_workspace"
    prepare_test_workspace(
        workspace_root=workspace_root,
        template_root=template_root,
        template_items=template_items,
    )
    return context, workspace_fixture_root, workspace_root


class SessionServiceConfigStub:
    """只实现 SessionService 测试需要的配置查询，不访问 provider 或网络。"""

    def __init__(self, config: dict[str, object] | None = None) -> None:
        self.publication_lock = RLock()
        self._config = config if config is not None else {
            "default_agent": "default",
            "agents": {
                "default": {"model_plan_id": PRIMARY_PLAN},
                "coder": {"model_plan_id": PRIMARY_PLAN},
            },
            "llm": {"model_plans": {PRIMARY_PLAN: {}, BACKUP_PLAN: {}}},
        }
        self._workspace_agent_id: str | None = None
        self._workspace_plans: dict[str, str] = {}

    def resolve_new_session_agent_id(self, agent_id: str | None) -> str:
        if agent_id is not None:
            return self.validate_agent_id(agent_id)
        return self._workspace_agent_id or self._default_agent_id()

    def get_revision(self) -> str:
        return hashlib.sha256(json.dumps(self._config, sort_keys=True).encode()).hexdigest()

    def get_workspace_default_model_plan_id(self, agent_id: str) -> str:
        return self.resolve_agent_model_plan_id(agent_id, self._workspace_plans.get(agent_id))

    def get_workspace_default_agent_id(self) -> str:
        return self.resolve_new_session_agent_id(None)

    def set_workspace_default_model_plan(self, agent_id: str, plan_id: str) -> None:
        self._workspace_plans[self.validate_agent_id(agent_id)] = self.resolve_agent_model_plan_id(agent_id, plan_id)

    def validate_agent_id(self, agent_id: str | None) -> str:
        resolved = self._default_agent_id() if agent_id is None else agent_id
        agents = self._mapping(self._config.get("agents"))
        if not isinstance(resolved, str) or resolved not in agents:
            raise ValueError(f"agent {resolved} 不存在")
        return resolved

    def resolve_agent_model_plan_id(self, agent_id: str | None, plan_id: str | None = None) -> str:
        resolved = self.validate_agent_id(agent_id)
        agent = self._config["agents"][resolved]
        selected = agent["model_plan_id"] if plan_id is None else plan_id
        return self.validate_model_plan_id(selected)

    def validate_model_plan_id(self, plan_id: str) -> str:
        if plan_id not in self._config["llm"]["model_plans"]:
            raise ValueError(f"模型方案不存在: {plan_id}")
        return plan_id

    def set_workspace_default_agent(self, agent_id: str) -> None:
        self._workspace_agent_id = self.validate_agent_id(agent_id)

    def _default_agent_id(self) -> str:
        value = self._config.get("default_agent", "default")
        return value if isinstance(value, str) else "default"

    @staticmethod
    def _mapping(value: object) -> dict[str, object]:
        return value if isinstance(value, dict) else {}
