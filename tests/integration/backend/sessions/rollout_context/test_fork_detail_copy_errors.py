"""冻结 SQL 声明的 detail 复制只公开逻辑错误，保留原文、来源与请求 hash。"""
from __future__ import annotations

from dataclasses import asdict
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api import sessions
from app.core.execution_identity import get_current_gateway_id
from app.core.trace_middleware import TraceMiddleware
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.integration.backend.sessions.fork_execution_source import (
    fork_execution_message,
    fork_execution_source,
)
from tests.integration.backend.sessions.test_rollout_fork_modes import (
    _fork_request,
    _main_thread_node,
    _production_fork_context,
    fork_gateway_request_context,
    production_fork_container,
)
from tests.support.rollout.detail_payloads import DetailPayload
from tests.support.rollout.itemized_projection import (
    projection_draft,
    projection_plan,
    projection_saver,
    projection_workspace_root,
)
from tests.support.rollout.request_snapshots import read_retained_request_snapshots

__all__ = [
    'fork_execution_message',
    'fork_execution_source',
    'fork_gateway_request_context',
    'production_fork_container',
    'projection_draft',
    'projection_plan',
    'projection_saver',
    'projection_workspace_root',
]


@pytest.mark.asyncio
async def test_public_fork_detail_failure_preserves_product_history_hash_and_retry(
    production_fork_container, fork_execution_source,
):
    container, source = production_fork_container, fork_execution_source
    context = _production_fork_context(container)
    request = await _fork_request(context, source.session_id, creation_kind='new_session_main', mode='full_rollout_copy')
    node = _main_thread_node(context, source.session_id)
    canonical = (node / 'rollout/rollout.jsonl').read_bytes()
    assemblies = read_retained_request_snapshots(context.saver._storage, source.session_id, source.thread_id)
    assembly = assemblies[0]
    ref = next(entry.detail_ref for entry in assembly.selection if entry.detail_ref is not None)
    path = DetailPayload(node, ref)
    original = path.read()
    detail = context.saver.read_context_plan_detail(source.session_id, source.thread_id, detail_ref=ref, include_sensitive=True)
    visible = {item.session_id for item in (await container.session_service.list()).items}
    path.replace(None)

    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(sessions.router, prefix='/api/v1')
    app.dependency_overrides[sessions.verify_local_token] = lambda: 'test-local-token'
    app.dependency_overrides[sessions.get_session_context_fork_service] = lambda: container.session_context_fork_service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://workspace',
                                 headers={'X-Backyard-Gateway-Id': get_current_gateway_id()}) as client:
        try:
            failed = await client.post(f'/api/v1/sessions/{source.session_id}/fork-context', json=request.model_dump(mode='json'))
        finally:
            path.replace(original)
        assert failed.status_code >= 400, failed.text
        assert "context_required_resource_unavailable" in failed.text
        assert str(container.workspace_root) not in failed.text
        assert failed.headers['X-Request-ID'] == failed.json()['request_id']
        assert path.read() == original and (node / 'rollout/rollout.jsonl').read_bytes() == canonical
        assert {item.session_id for item in (await container.session_service.list()).items} == visible
        record = container.session_service.path_resolver.catalog_store.get_creation_record(context.forks._creation_key(request.idempotency_key))
        assert record.state == 'aborted' and str(container.workspace_root) not in str(asdict(record))
        retry = request.model_copy(update={'idempotency_key': f'fork-{uuid4().hex}'})
        response = await client.post(f'/api/v1/sessions/{source.session_id}/fork-context', json=retry.model_dump(mode='json'))
        assert response.status_code == 200, response.text
        target = response.json()['data']
        with RolloutCheckpointSaver(context.saver._storage.storage.sessions_dir) as cold:
            sid, tid = target['session']['session_id'], target['thread_id']
            assert cold.read_context_plan_detail(sid, tid, detail_ref=ref, include_sensitive=True) == detail
            restored = cold._storage.assemblies.get_context_assembly(sid, tid, assembly_id=assembly.assembly_id)
            assert restored.request_hash == assembly.request_hash
            assert (cold._storage.storage.fork_paths.thread_node(sid, tid) / 'rollout/rollout.jsonl').read_bytes() == canonical
        assert path.read() == original
