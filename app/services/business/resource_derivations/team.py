"""从已接受的 collaboration 冻结值派生独立的团队语义 facet。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.resource_platform.derivation.types import (
    SemanticInput,
    SemanticPayload,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.activation_context import (
    FrozenResourceContextFamily,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

TEAM_FACETS = ("membership", "tasks")
TEAM_RESOURCE_KIND = "team_state"
TEAM_LEDGER_SOURCE_ID = "collaboration-ledger:v1"
TEAM_EVENT_SOURCE_ID = "collaboration-event:v1"


def team_facet_id(team_id: str, thread_id: str, facet: str) -> str:
    return f"team-state:collaboration:{team_id}:{thread_id}:{facet}:v1"


def team_source_qualifications(ledger: dict[str, object], thread_id: str) -> dict[str, int]:
    """返回每个可见团队的本次资格开始版本，用于拒绝再加入前取得的快照。"""
    qualifications = {member["team_id"]: member["registered_revision"] for member in ledger["members"]
                      if member["child_thread_id"] == thread_id and member["state"] == "published"}
    qualifications.update((board["team_id"], 0) for board in ledger["boards"]
                          if board["coordinator_thread_id"] == thread_id)
    return qualifications


def team_guidance_content(payload: object) -> str:
    if not isinstance(payload, Mapping) or set(payload) != {"content"} or not isinstance(payload["content"], str):
        raise ValueError("team_state 冻结 payload 必须仅包含 content 文本")
    return payload["content"]


def _team_context_descriptor(resource_id: str) -> ContextSourceDescriptor:
    _, _, team_id, _, facet, _ = resource_id.split(":")
    return ContextSourceDescriptor(
        source_id=resource_id, source_kind=TEAM_RESOURCE_KIND, name=f"团队 {team_id} {facet}",
        description="本次冻结的团队来源正文", internal_locator=resource_id,
        replaces_retained_history=True,
    )


TEAM_CONTEXT_SOURCES = (FrozenResourceContextFamily(
    source_kind=TEAM_RESOURCE_KIND, describe=_team_context_descriptor, read_content=team_guidance_content,
),)


def team_facet_payload(
    ledger: dict[str, object], *, team_id: str, thread_id: str, facet: str
) -> dict[str, str]:
    """按精确 Thread 计算原账本版本的可见正文。"""
    if facet not in TEAM_FACETS:
        raise ValueError(f"未知团队 facet: {facet}")
    board = next((board for board in ledger["boards"] if board["team_id"] == team_id), None)
    members = [member for member in ledger["members"] if member["team_id"] == team_id
               and member["state"] != "registering" and member["child_thread_id"] is not None]
    if board is None or (thread_id != board["coordinator_thread_id"] and not any(
        member["child_thread_id"] == thread_id and member["state"] == "published" for member in members
    )):
        return {"content": ""}
    if facet == "tasks":
        task_board = {**board, "version": ledger["task_versions"][team_id]}
        task_board.pop("updated_at", None)
        content = {"session_id": ledger["session_id"], "thread_id": thread_id, facet: [task_board]}
    else:
        content = {"session_id": ledger["session_id"], "thread_id": thread_id, facet: [{
            "team_id": team_id, "coordinator_thread_id": board["coordinator_thread_id"],
            "members": [{key: member[key] for key in ("delegation_id", "child_thread_id", "role", "state", "admission_state")}
                        for member in members],
        }]}
        content["workflow"] = (
            "团队工具通过 search_tools 发现，并通过 invoke_extension_tool 调用。"
            "团队任务使用看板中的任务标识分派和更新。需要向用户汇报时，依据已提供的任务版本和结论。"
            "成员的完成、失败或阻塞由团队流程通知协调者，无需轮询成员或阻塞当前执行。"
        )
    return {"content": canonical_json_bytes(content).decode()}


@dataclass(frozen=True, slots=True)
class TeamFacetLoader:
    """只接受同一原 fanout 的 ledger/event 向量，不访问当前团队状态。"""

    version: ClassVar[str] = "team-ledger-facet:v3"
    session_id: str
    team_id: str
    thread_id: str
    facet: str

    def __post_init__(self) -> None:
        if self.facet not in TEAM_FACETS:
            raise ValueError(f"未知团队 facet: {self.facet}")

    def __call__(self, inputs: Mapping[str, SemanticInput]) -> SemanticPayload:
        ledger = inputs[TEAM_LEDGER_SOURCE_ID]
        event = inputs[TEAM_EVENT_SOURCE_ID]
        if not isinstance(ledger.content, str):
            return SemanticPayload(available=False, error="Team 已接受 ledger 正文必须是文本")
        try:
            value = json.loads(ledger.content)
        except json.JSONDecodeError as error:
            return SemanticPayload(available=False, error=f"Team 冻结 ledger JSON 无效: {error.msg}")
        if (
            not isinstance(value, dict) or not isinstance(value.get("boards"), list)
            or not isinstance(value.get("members"), list) or not isinstance(value.get("task_versions"), dict)
        ):
            return SemanticPayload(available=False, error="Team 冻结 ledger 缺少看板、成员或任务版本")
        if (
            value.get("session_id") != self.session_id
            or str(value.get("ledger_revision")) != ledger.revision
            or value.get("event_hash") != event.revision
            or event.content != event.revision
        ):
            return SemanticPayload(available=False, error="Team 已接受来源 owner/revision/event 向量不一致")
        return SemanticPayload(
            payload=team_facet_payload(
                value, team_id=self.team_id, thread_id=self.thread_id, facet=self.facet
            )
        )
