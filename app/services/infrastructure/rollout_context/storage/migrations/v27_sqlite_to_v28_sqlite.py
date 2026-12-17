"""rollout SQLite 27→28：用原冻结正文生成团队投递 facet 回执。"""

from __future__ import annotations

import json
import sqlite3

from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs


def _legacy_facet_payload(
    ledger: dict[str, object], *, thread_id: str, facet: str
) -> dict[str, str]:
    """保留 v28 发布回执采用的整组正文和撤回语义。"""
    members_by_team_id: dict[str, list[dict[str, object]]] = {}
    if ledger["boards"]:
        for member in ledger["members"]:
            if member["state"] == "registering" or member["child_thread_id"] is None:
                continue
            team_id = member["team_id"]
            if isinstance(team_id, str):
                members_by_team_id.setdefault(team_id, []).append(member)
    selected_boards = []
    for board in ledger["boards"]:
        team_members = members_by_team_id.get(board["team_id"], [])
        if thread_id != board["coordinator_thread_id"] and not any(
            member["child_thread_id"] == thread_id and member["state"] == "published" for member in team_members
        ):
            continue
        selected_boards.append(board if facet == "tasks" else {
            "team_id": board["team_id"], "coordinator_thread_id": board["coordinator_thread_id"],
            "members": [{key: member[key] for key in ("delegation_id", "child_thread_id", "role", "state", "admission_state")}
                        for member in team_members],
        })
    event = ledger["event"]
    departed = event is not None and event["type"] == "member.left" and event["payload"]["thread_id"] == thread_id
    if not selected_boards and not departed:
        return {"content": ""}
    content = {"session_id": ledger["session_id"], "thread_id": thread_id, facet: selected_boards}
    if departed:
        content["withdrawn_team_id"] = event["team_id"]
    return {"content": canonical_json_bytes(content).decode()}


def migrate_team_source_observations(connection: sqlite3.Connection) -> None:
    """显式27→28离线迁移；正文只用于计算原冻结 facet，不进入新运行时。"""
    for session_id, thread_id, revision, event_hash, raw in connection.execute(
        "SELECT session_id,thread_id,ledger_revision,event_hash,facet_hashes_json "
        "FROM team_source_observations"
    ):
        payload = json.loads(raw)
        for member in payload["members"]:
            context = json.loads(member.pop("task_seed")).get("trusted_context")
            team_id = context.get("team_id") if isinstance(context, dict) else None
            member["team_id"] = team_id if isinstance(team_id, str) else None
        if (payload["session_id"], payload["ledger_revision"], payload["event_hash"]) != (session_id, revision, event_hash):
            raise ValueError("历史团队观察的 owner/revision/hash 不一致")
        hashes = canonical_json_bytes({
            facet: sha256_jcs(_legacy_facet_payload(payload, thread_id=thread_id, facet=facet))
            for facet in ("membership", "tasks")
        }).decode()
        connection.execute(
            "UPDATE team_source_observations SET facet_hashes_json=? "
            "WHERE session_id=? AND thread_id=? AND ledger_revision=?",
            (hashes, session_id, thread_id, revision),
        )
