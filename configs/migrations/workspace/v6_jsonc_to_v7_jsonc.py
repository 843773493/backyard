"""移除 0.0.76 的 Workspace Agent 运行模式。"""

from copy import deepcopy

from configs.runtime import merge_json_objects

_TEAM_POLICY_SCOPES = (
    ("by_origin", "builtin"),
    ("by_kind", "collaboration"),
    ("by_group", "agent-collaboration"),
)
_TEAM_V6_SELECTORS = {"builtin", "origin:builtin", "collaboration", "kind:collaboration",
                      "agent-collaboration", "group:agent-collaboration"}


def remove_agent_run_mode(workspace: dict) -> None:
    runtime = workspace.get("runtime")
    agent = runtime.get("agent") if isinstance(runtime, dict) else None
    run = agent.get("run") if isinstance(agent, dict) else None
    if not isinstance(run, dict) or "mode" not in run:
        return
    if run["mode"] not in ("single_agent", "team"):
        raise ValueError("Workspace v6 runtime.agent.run.mode 不受支持，保留原件")
    del run["mode"]


def migrate_team_tool_policy(workspace: dict) -> None:
    tooling = workspace.get("tooling")
    if isinstance(tooling, dict):
        _migrate_team_policy(tooling, rules_key="policy_rules")
    agents = workspace.get("agents", {})
    if isinstance(agents, dict):
        for agent in agents.values():
            tools = agent.get("tools") if isinstance(agent, dict) else None
            policy = tools.get("policy") if isinstance(tools, dict) else None
            if isinstance(policy, dict):
                _migrate_team_policy(policy, rules_key="rules")


def _migrate_team_policy(policy: dict, *, rules_key: str) -> None:
    restrictions = policy.get("restrictions")
    if isinstance(restrictions, dict):
        for name in ("execution_disabled", "model_hidden", "confirmation_required"):
            selectors = restrictions.get(name)
            if (isinstance(selectors, list) and "group:team" not in selectors
                    and _TEAM_V6_SELECTORS.intersection(selectors)):
                selectors.append("group:team")

    rules = policy.get(rules_key)
    if not isinstance(rules, dict):
        return
    inherited = _legacy_team_rules(rules)
    if inherited:
        groups = rules.setdefault("by_group", {})
        team = groups.get("team", {})
        merged = merge_json_objects(team, inherited)
        if merge_json_objects(inherited, team) != merged:
            raise ValueError("Workspace v6 团队工具策略冲突，需要用户决定，保留原件")
        groups["team"] = merged


def _legacy_team_rules(rules: dict) -> dict:
    result = {}
    for scope, selector in _TEAM_POLICY_SCOPES:
        patch = rules.get(scope, {}).get(selector, {})
        if patch:
            result = merge_json_objects(result, patch)
    return result


def require_preserved_team_rules(workspace: dict) -> None:
    """层合并和 Agent 覆盖后核对旧选择器的优先级，避免转换放宽规则。"""
    tooling = workspace.get("tooling", {})
    global_rules = tooling.get("policy_rules", {})
    for agent_id, agent in workspace.get("agents", {}).items():
        agent_rules = agent.get("tools", {}).get("policy", {}).get("rules", {})
        rules = merge_json_objects(global_rules, agent_rules)
        legacy = _legacy_team_rules(rules)
        team = rules.get("by_group", {}).get("team", {})
        if legacy and merge_json_objects(team, legacy) != team:
            raise ValueError(f"Workspace v6 团队工具规则合并后优先级冲突，需要用户决定，保留原件: agent={agent_id}")


def apply_v7_workspace_defaults(workspace: dict, defaults: dict) -> None:
    # 跟随当前内置来源新增的配置，避免首次启动因这些默认值另留一个重启候选。
    workspace.setdefault("session_history", deepcopy(defaults["session_history"]))
    workspace.setdefault("agents", {}).setdefault("memory", deepcopy(defaults["agents"]["memory"]))
    workspace.setdefault("runtime", {}).setdefault("team", deepcopy(defaults["runtime"]["team"]))
    if "logging" in defaults:
        workspace.setdefault("logging", deepcopy(defaults["logging"]))
    resources = workspace.setdefault("resources", {})
    if isinstance(resources, dict):
        defaults_for_skills = defaults["resources"]["skill_sources"]
        skill_sources = resources.setdefault("skill_sources", deepcopy(defaults_for_skills))
        if isinstance(skill_sources, dict):
            skill_sources.setdefault("bundled_groups", deepcopy(defaults_for_skills["bundled_groups"]))


def transfer_bundled_skill_source(document: dict, *, groups: list[str]) -> dict:
    result = deepcopy(document)
    workspace = result.setdefault("settings", {}).setdefault("workspace", {})
    skill_sources = workspace.setdefault("resources", {}).setdefault("skill_sources", {})
    if skill_sources.setdefault("bundled_groups", list(groups)) != groups:
        raise ValueError("Workspace 已有不同的 bundled_groups，需要用户决定，保留原件")
    return result


def migrate_v6_jsonc_to_v7_jsonc(payload: dict[str, object], *, defaults: dict) -> dict[str, object]:
    if payload.get("config_version") != 6:
        raise ValueError("运行模式迁移只接受 Workspace v6 来源")
    result = deepcopy(payload)
    result["config_version"] = 7
    profiles = result.get("profiles", {})
    for node in (result, *(profiles.values() if isinstance(profiles, dict) else ())):
        settings = node.get("settings") if isinstance(node, dict) else None
        workspace = settings.get("workspace") if isinstance(settings, dict) else None
        if isinstance(workspace, dict):
            remove_agent_run_mode(workspace)
            migrate_team_tool_policy(workspace)
            if "extends" not in node:
                apply_v7_workspace_defaults(workspace, defaults)
    return result
