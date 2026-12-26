"""通过 Workspace HTTP 核对冷读、暖读和单行同步触达的 Thread 索引。"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from time import perf_counter

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
)
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.infrastructure.rollout_context.storage.primitives import (
    _RolloutSQLiteConnection,
)
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.navigation.test_public_errors import (
    navigation_api as navigation_api,  # noqa: PLC0414
)
from tests.integration.backend.sessions.navigation.test_public_errors import (
    startup_container as startup_container,  # noqa: PLC0414
)


async def test_directory_never_opens_rollouts_between_subscriptions(navigation_api, monkeypatch, request):
    container, client, _ = navigation_api
    sessions = container.session_service
    session = await sessions.create(SessionCreateRequest(title="线程目录"))
    session_id = session.session_id
    path = f"/api/v1/sessions/{session_id}/child-threads"
    touched = []
    original = _RolloutSQLiteConnection.open
    samples = []
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)

    def read(index, **kwargs):
        touched.append(index)
        return original(index, **kwargs)

    monkeypatch.setattr(_RolloutSQLiteConnection, "open", staticmethod(read))
    registry = container.background_task_registry
    original_blockers = registry.residency_blockers
    batches = []

    def blockers(session_id, thread_ids):
        batches.append(thread_ids)
        return original_blockers(session_id, thread_ids)

    monkeypatch.setattr(registry, "residency_blockers", blockers)
    children = []

    async def fetch(kind, *, selected=None):
        touched.clear()
        batches.clear()
        started = perf_counter()
        params = {"thread_id": selected} if selected else {}
        rows = []
        pages = []
        while True:
            response = await client.get(path, params=params)
            body = response.raise_for_status().json()
            data = body["data"]
            assert body["request_id"] == response.headers["x-request-id"]
            assert data["total"] == (1 if selected else len(children))
            assert 1 <= len(data["items"]) <= 64
            pages.append({"request_id": body["request_id"], "bytes": len(response.content),
                          "ms": (perf_counter() - started) * 1000})
            rows.extend(data["items"])
            assert len(rows) <= data["total"]
            if not data["next_cursor"]:
                break
            params = {"cursor": data["next_cursor"]}
        samples.append({"kind": kind, "size": len(children), "ms": pages[-1]["ms"],
                        "indexes": len(touched), "pages": pages})
        assert rows == sorted(rows, key=lambda row: (datetime.fromisoformat(row["sort_at"]), row["thread_id"]), reverse=True)
        assert sorted(row["thread_id"] for row in rows) == ([selected] if selected else sorted(children))
        assert batches == [tuple(row["thread_id"] for row in rows[i:i+64]) for i in range(0, len(rows), 64)]
        assert not touched
        return rows

    factory = container.thread_initial_execution_service._factory
    with factory.for_owner_session(session_id) as creator:
        async def create():
            child = await creator.create(
                idempotency_key=f"directory-{len(children)}", session_id=session_id, thread_id=None,
                delegation_id=None, initial_state="idle", session_metadata={
                    "graph_binding": asdict(DEEP_AGENT_GRAPH_BINDING),
                    "capability_profile": dict(DEEP_AGENT_CAPABILITY_PROFILE),
                    "task_seed": None, "task_reference": None,
                }, artifact_manifest={},
            )
            children.append(child.child_thread_id)

        for size in (2, 128):
            while len(children) < size:
                await create()
            async with aclosing(sessions.session_control_changes(session_id, directory="child_threads")) as changes:
                await anext(changes)
                baseline = await fetch("first")
                for _ in range(20):
                    assert await fetch("warm") == baseline
                await create()
                changed = await asyncio.wait_for(anext(changes), 2)
                assert changed.resource_ids == [children[-1]]
                delta = await fetch("delta", selected=children[-1])
                assert sorted(delta + baseline, key=lambda row: (datetime.fromisoformat(row["sort_at"]), row["thread_id"]), reverse=True) == await fetch("verify")
            await fetch("released")
            before = (await client.get(path, params={"limit": 1})).raise_for_status().json()["data"]
            cursor = before["next_cursor"]
            assert cursor
            await create()
            stale = await client.get(path, params={"cursor": cursor})
            assert stale.status_code == 409 and "stale_thread_directory_cursor" in stale.text
            await fetch("unobserved")
            assert not touched
            (artifacts / "directory.json").write_text(json.dumps(samples, indent=2), encoding="utf-8")
