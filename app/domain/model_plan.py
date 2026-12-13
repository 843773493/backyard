"""执行绑定的字段合同。持久记录保存最终采用的 Agent 请求覆盖。"""

from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict, cast

AGENT_REQUEST_PARAMETER_KEYS = ("temperature", "top_p", "max_output_tokens", "reasoning_effort")


class AgentRequestParameters(TypedDict):
    temperature: NotRequired[float | None]
    top_p: NotRequired[float | None]
    max_output_tokens: NotRequired[int | None]
    reasoning_effort: NotRequired[str | None]


class AgentBehavior(TypedDict):
    system_prompt: str
    runtime_identity_description: str
    require_delegated_report: bool


class ModelPlan(TypedDict):
    model_plan_id: str
    model_plan_name: str
    config_revision: str
    models: list[dict[str, Any]]


class ExecutionModelPlanBinding(ModelPlan, AgentBehavior, AgentRequestParameters):
    """主执行的冻结记录，沿用原持久字段布局。"""


def agent_request_overrides(parameters: Mapping[str, object]) -> AgentRequestParameters:
    return cast(AgentRequestParameters, {key: parameters[key] for key in AGENT_REQUEST_PARAMETER_KEYS if key in parameters})
