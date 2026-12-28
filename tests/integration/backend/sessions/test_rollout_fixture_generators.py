"""生成器使用受控 Provider 替身，但真实写入 canonical SessionThread 与 admission。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import nullcontext
from pathlib import Path

import pytest

from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_path_resolver
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.runtime.network_proxy import ProxyRoutes
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from scripts import generate_real_model_rollout_fixture as generator
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 使用当前测试文件的真实 HTTP 协议桩
)
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.rollout.context_registry import (
    registry_db as registry_db,  # noqa: PLC0414 - 显式注入 pytest fixture
)
from tests.support.workspaces import prepare_default_test_workspace


def test_provider_fallback_preserves_each_original_failure() -> None:
    failures = {ModelReferenceDTO(provider_id="provider-a", model_id="first"): TypeError("首个模型调用失败"),
                ModelReferenceDTO(provider_id="provider-a", model_id="second"): ValueError("后备模型失败")}

    def invoke(provider_id, _messages, _use_tools):
        raise failures[provider_id]

    with pytest.raises(RuntimeError, match="fallback 全部失败") as captured:
        generator._invoke_with_model_fallback(
            invoke, tuple(failures), next(iter(failures)), [], model_available={}, use_tools=False,
        )
    assert isinstance(captured.value.__cause__, ExceptionGroup)
    assert captured.value.__cause__.exceptions == tuple(failures.values())


def test_frozen_history_consumes_pending_dispatch_before_registering_model_call(
    registry_db, frozen_provider_prepare, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saver, session, connection, accepted = registry_db
    thread = saver._storage.storage.main_thread_id(session)
    admission = saver.execution_admission(
        session, thread_id=thread, execution_id=accepted["initial_execution_id"],
    )
    register = saver.register_model_call
    registered = []

    def register_after_dispatch(*args, **kwargs):
        assert saver._pending_sealed_dispatches == {}
        result = register(*args, **kwargs)
        registered.append(result)
        return result

    monkeypatch.setattr(saver, "register_model_call", register_after_dispatch)
    with (
        session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
        execution_admission_scope(admission, langgraph_thread_id=thread),
    ):
        initial = frozen_provider_prepare(saver, key="fixture-dispatch")
        retry = frozen_provider_prepare(saver, key="fixture-dispatch")
    assert initial == retry
    assert len(registered) == 2
    assert connection.execute("SELECT COUNT(*) FROM model_calls").fetchone() == (1,)
    assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (1,)


@pytest.fixture
def real_generator_case(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, native_http_server,
):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    bundle = seed_catalog_session_bundle(
        workspace / ".bkyd" / "sessions", generator.SESSION_ID, current_model_plan_id="old-plan",
    )
    http_state, endpoint = native_http_server
    models = [
        {
            "provider_id": "shared-provider" if len(request.param) > 3 else identity,
            "model_id": identity, "model": "openai/gpt-4.1",
            "endpoint": endpoint,
            "api_key": http_state.api_key, "custom_llm_provider": "openai",
            "api_mode": {"protocol": protocol},
            "proxy_routes": ProxyRoutes(()),
        }
        for identity, protocol in zip(("provider-a", "provider-b"), request.param[:2], strict=True)
    ]

    class FixtureConfig:
        def __init__(self, **_kwargs):
            pass

        def validate_workspace_config(self):
            pass

        async def close(self):
            pass

        def get_agent_runtime_config(self, _agent_id, *, model_plan_id):
            assert model_plan_id == "history"
            return {"models": models, "model_plan_id": model_plan_id}

        def expand_llm_model(self, model):
            return model

        async def prepare_llm_credentials(self, _models):
            return {}

        def use_llm_credentials(self, credentials):
            return nullcontext()

    monkeypatch.setattr(generator, "ConfigService", FixtureConfig)
    tool_every = request.param[2]
    if tool_every:
        http_state.output_tool_name = "inspect_fixture"
    return workspace, bundle, http_state, tool_every


@pytest.mark.parametrize("real_generator_case", [
    pytest.param(("chat_completions", "chat_completions", 0), id="chat-switch"),
    pytest.param(("responses", "responses", 0), id="responses-switch"),
    pytest.param(("responses", "chat_completions", 0), id="protocol-switch"),
    pytest.param(("responses", "responses", 1), id="tool-loop"),
    pytest.param(("chat_completions", "chat_completions", 0, "shared"), id="same-provider-two-models"),
], indirect=True)
def test_provider_stub_generator_writes_real_canonical_owner_and_admissions(
    real_generator_case, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, bundle, http_state, tool_every = real_generator_case
    # 普通请求只在派发期间持有协议正文，先记录真实 Saver 交付，再独立核对接收端和冷读选集。
    prepare = RolloutCheckpointSaver.prepare_context_for_provider
    frozen = []

    def record_request(saver, *args, **kwargs):
        prepared = prepare(saver, *args, **kwargs)
        frozen.append((prepared["snapshot"], dict(prepared["wire_request"])))
        return prepared

    monkeypatch.setattr(RolloutCheckpointSaver, "prepare_context_for_provider", record_request)
    generator.generate(workspace, end_turn=2, tool_every=tool_every, strict_model_sequence=True)
    expected_calls = 3 if tool_every else 2
    manifest = json.loads((bundle.directory / "session.json").read_text(encoding="utf-8"))
    assert manifest["workspace_id"] == bundle.node.workspace_id
    assert set(manifest) == {"session_id", "workspace_id", "created_at"}
    resolver = get_session_path_resolver(workspace / ".bkyd" / "sessions")
    assert resolver.thread_selection(bundle.session_id, bundle.main_thread_id).model_plan_id == "default"
    rollout = resolver.resolve_thread_node(bundle.session_id, bundle.main_thread_id) / "rollout"
    assert rollout.is_dir()
    with sqlite3.connect(rollout / "index.sqlite") as connection:
        assert connection.execute(
            "SELECT DISTINCT session_id, thread_id FROM executions"
        ).fetchall() == [(bundle.session_id, bundle.main_thread_id)]
        assert connection.execute(
            "SELECT COUNT(*) FROM turn_records WHERE status = 'completed'"
        ).fetchone() == (2,)
        assert connection.execute(
            "SELECT COUNT(*) FROM turn_acceptances"
        ).fetchone() == (2,)
        assert connection.execute(
            "SELECT COUNT(*) FROM executions WHERE outcome='completed'"
        ).fetchone() == (2,)
        assert connection.execute(
            "SELECT COUNT(*) FROM model_calls WHERE dispatch_state='completed' AND outcome='completed'"
        ).fetchone() == (expected_calls,)
        assert connection.execute("SELECT COUNT(*) FROM context_assemblies").fetchone() == (expected_calls,)
    with RolloutCheckpointSaver(resolver.sessions_root) as saver:
        for original, _ in frozen:
            restored = saver.get_context_assembly(bundle.session_id, bundle.main_thread_id, assembly_id=original.assembly_id)
            assert restored.model_call_id == original.model_call_id
            assert restored.selection == original.selection
            assert restored.seal_binding == original.seal_binding
            assert restored.request_hash is None and not restored.has_wire_request
    sealed_requests = [body for _, body in frozen]
    assert sealed_requests == [request["body"] for request in http_state.requests]
    assert all("models" not in body and "model_plan_id" not in body for body in sealed_requests)
    assert len(sealed_requests) == expected_calls
    if tool_every:
        tool_results = [item for item in sealed_requests[1]["input"] if item.get("type") == "function_call_output"]
        assert len(tool_results) == 1
        assert "inspect_fixture 工具调用参数校验失败" in tool_results[0]["output"]

    backup = bundle.directory / ".rollout-backup-fixture"
    shutil.copytree(rollout, backup)
    (rollout / "failed-generation").write_text("失败产物", encoding="utf-8")
    generator._restore_generation_backup(workspace)
    assert not backup.exists()
    assert not (rollout / "failed-generation").exists()
    assert (rollout / "index.sqlite").is_file()
    assert not (bundle.directory / "rollout").exists()
    assert not (rollout.parent / ".rollout-failed-regeneration").exists()
