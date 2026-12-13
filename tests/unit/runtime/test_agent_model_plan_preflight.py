"""派发前模型方案预检：复用执行期候选构造，只构造后释放，不发起任何模型请求。"""

from __future__ import annotations

from contextlib import nullcontext

import pytest

from app.runtime import agent_runtime
from app.runtime.agent_runtime import validate_agent_model_plan


class _FakeModel:
    def __init__(self) -> None:
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


class _ConfigProbe:
    """只暴露预检真正消费的配置读取与凭据作用域。"""

    def __init__(self, plan: dict[str, object]) -> None:
        self.plan = plan
        self.requests: list[tuple[str, str]] = []
        self.credential_requests: list[object] = []
        self.credential_scope_used = 0

    def get_snapshot(self) -> object:
        return object()

    def use_snapshot(self, snapshot: object):
        return nullcontext()

    def get_model_plan(self, agent_id: str, model_plan_id: str) -> dict[str, object]:
        self.requests.append((agent_id, model_plan_id))
        return self.plan

    def get_agent_request_parameters(self, agent_id: str) -> dict[str, object]:
        return {}

    async def prepare_llm_credentials(self, recipes: object) -> dict[str, object]:
        self.credential_requests.append(recipes)
        return {"secret": "prepared"}

    def use_llm_credentials(self, credentials: object):
        self.credential_scope_used += 1
        return nullcontext()


@pytest.fixture
def plan() -> dict[str, object]:
    return {"model_plan_id": "plan-reviewer", "models": [{"provider_id": "primary", "model_id": "default"}]}


async def test_preflight_builds_and_releases_candidates_without_invoking_model(monkeypatch, plan):
    models = [_FakeModel(), _FakeModel()]

    def build(config_service, model_plan, *, release, **kwargs):
        assert model_plan is plan
        for model in models:
            release(model)
        return ()

    monkeypatch.setattr(agent_runtime, "build_model_plan_candidates", build)
    config = _ConfigProbe(plan)

    await validate_agent_model_plan(config, "reviewer", "plan-reviewer")

    assert config.requests == [("reviewer", "plan-reviewer")]
    assert all(model.closed == 1 for model in models)
    assert config.credential_scope_used == 1


async def test_preflight_reports_unavailable_plan_as_recoverable_value_error(monkeypatch, plan):
    def build(config_service, model_plan, *, release, **kwargs):
        raise RuntimeError("当前选择的模型配置不可用: provider_id=primary, model_id=default; 环境变量 OPENCODE_ZEN_API_KEY 未设置")

    monkeypatch.setattr(agent_runtime, "build_model_plan_candidates", build)
    config = _ConfigProbe(plan)

    with pytest.raises(ValueError, match="模型方案 plan-reviewer 当前不可用"):
        await validate_agent_model_plan(config, "reviewer", "plan-reviewer")


async def test_preflight_reports_credential_preparation_failure(monkeypatch, plan):
    config = _ConfigProbe(plan)

    async def prepare(recipes):
        raise ValueError("模型所需命名密钥未准备: gateway-model-key")

    config.prepare_llm_credentials = prepare

    with pytest.raises(ValueError, match="命名密钥未准备"):
        await validate_agent_model_plan(config, "reviewer", "plan-reviewer")
