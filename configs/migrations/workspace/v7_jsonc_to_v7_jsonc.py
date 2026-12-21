"""退役 Workspace v7 的旧团队配置开关。"""

from collections.abc import Iterator
from copy import deepcopy

from configs.runtime import workspace_config_nodes


def legacy_team_nodes(payload: dict) -> Iterator[dict]:
    for node in workspace_config_nodes(payload):
        if isinstance(runtime := node.get("runtime"), dict) and "team" in runtime:
            yield runtime


def without_legacy_team(payload: dict, *, source: str) -> dict:
    # TODO：Workspace v7 旧团队开关不再属于支持来源后，移除这项离线清理。
    if next(legacy_team_nodes(payload), None) is None:
        return payload
    result = deepcopy(payload)
    for runtime in legacy_team_nodes(result):
        team = runtime["team"]
        if payload.get("config_version") != 7 or (
            not isinstance(team, dict) or set(team) != {"enabled"} or not isinstance(team["enabled"], bool)
        ):
            raise ValueError(f"Workspace runtime.team 来源版本或结构未识别，保留原件: {source}")
        del runtime["team"]
    return result
