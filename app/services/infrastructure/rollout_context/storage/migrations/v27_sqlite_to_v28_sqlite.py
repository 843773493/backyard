"""rollout SQLite 27→28：用原冻结正文生成团队投递 facet 回执。"""

from __future__ import annotations

import json
import sqlite3

from app.core.session_control_store.collaboration import task_team_id
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.services.business.resource_derivations.team import (
    TEAM_FACETS,
    team_facet_payload,
)


def migrate_team_source_observations(connection: sqlite3.Connection) -> None:
    """显式27→28离线迁移；正文只用于计算原冻结 facet，不进入新运行时。"""
    for session_id, thread_id, revision, event_hash, raw in connection.execute(
        "SELECT session_id,thread_id,ledger_revision,event_hash,facet_hashes_json "
        "FROM team_source_observations"
    ):
        payload = json.loads(raw)
        for member in payload["members"]:
            member["team_id"] = task_team_id(member.pop("task_seed"))
        if (payload["session_id"], payload["ledger_revision"], payload["event_hash"]) != (session_id, revision, event_hash):
            raise ValueError("历史团队观察的 owner/revision/hash 不一致")
        hashes = canonical_json_bytes({
            facet: sha256_jcs(team_facet_payload(payload, thread_id=thread_id, facet=facet))
            for facet in TEAM_FACETS
        }).decode()
        connection.execute(
            "UPDATE team_source_observations SET facet_hashes_json=? "
            "WHERE session_id=? AND thread_id=? AND ledger_revision=?",
            (hashes, session_id, thread_id, revision),
        )
