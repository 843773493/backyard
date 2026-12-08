"""模型方案的显式 dev 配置转换，保留各来源的候选顺序和请求设置。"""

from copy import deepcopy


def migrate_workspace_values(payload: dict, default_plan: dict) -> dict:
    result = deepcopy(payload)
    for agent_id, agent in result.get("agents", {}).items():
        model = agent.get("model")
        if not model or not ({"primary", "fallbacks"} & model.keys()):
            continue
        route = {"primary": model.pop("primary", None), "fallbacks": model.pop("fallbacks", [])}
        if route != {key: default_plan[key] for key in ("primary", "fallbacks")}:
            raise ValueError(f"dev v4 Agent {agent_id} 的候选与已登记方案不同，保留原件")
        result.setdefault("llm", {}).setdefault("model_plans", {})["default"] = default_plan
        agent["model_plan_id"] = "default"
        if not model:
            del agent["model"]
    return result


def migrate_workspace_document(payload: dict, default_plan: dict) -> dict:
    if payload.get("config_version") != 4:
        raise ValueError("模型方案转换只接受 Workspace v4 来源")
    result = {**payload, "config_version": 5, "settings": dict(payload["settings"])}
    if "workspace" in result["settings"]:
        result["settings"]["workspace"] = migrate_workspace_values(result["settings"]["workspace"], default_plan)
    return result
