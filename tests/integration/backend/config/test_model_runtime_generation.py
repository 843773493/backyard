"""正式 Thread 准入消费冻结配置与密钥修订，连接池随原 generation 排空。"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.agents.providers.wire_finalize import chat_send_params
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.runtime.agent_runtime import prepare_agent_model
from app.schemas.gateway.secrets import ResolvedSecret
from app.services.infrastructure.config.source_owner import WorkspaceSourceOwner
from app.services.infrastructure.config.state import (
    restore_environment_secret_references,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.gateway_secrets.client import GatewaySecretsClient
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.services.orchestration.agent_execution_service import AgentExecutionService
from app.services.orchestration.execution.runner import (
    apply_queued_reasoning_effort,
)
from app.services.orchestration.thread_residency import ThreadResidencyTracker
from configs.installer import install_user_configuration
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_default_test_workspace

API_SECRET = "sec_" + "1" * 32
FALLBACK_SECRET = "sec_" + "2" * 32
PROXY_SECRET = "sec_" + "3" * 32


@dataclass
class RuntimeCase:
    config: ConfigService
    executor: AgentExecutionService
    document: dict
    source: Path
    secrets: dict[str, ResolvedSecret]
    built_models: list


@pytest.fixture
async def runtime_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    config_root = tmp_path / "home/config"
    install_user_configuration(config_root=config_root, profile="default", workspace_root=workspace)
    source = config_root / "workspace.jsonc"
    document = {"config_version": 7, "extends": "builtin:workspace", "settings": {
        "network": {"proxy": {"mode": "explicit", "url": "http://127.0.0.1:1", "auth": {
            "username": "owner", "password": "secret:" + PROXY_SECRET,
        }}},
        "workspace": {
            "agents": {"default": {"model_plan_id": "default"}},
            "llm": {
                "model_plans": {"default": {
                    "name": "Runtime generation",
                    "primary": {"provider_id": "primary", "model_id": "default"},
                    "fallbacks": [{"provider_id": "backup_1", "model_id": "default"}],
                }},
                "providers": {
                    provider: {"config_ref": f"#/profiles/{profile}", "models": {
                        "default": {"model": f"{profile}-test-model", "config_ref": f"context:provider/{provider}"},
                    }}
                    for provider, profile in (("primary", "primary"), ("backup_1", "fallback"))
                },
            },
        },
    }, "profiles": {name: {"extends": "context:workspace", "settings": {"model_options": {
        "endpoint": "http://model.invalid/v1", "custom_llm_provider": "openai",
        "api_key": "secret:" + secret, "api_mode": {"protocol": "chat_completions", "streaming": False,
            "model_info": {"supports_vision": False, "supports_reasoning": False, "supports_function_calling": True}},
    }}} for name, secret in (("primary", API_SECRET), ("fallback", FALLBACK_SECRET))}}
    source.write_text(json.dumps(document), encoding="utf-8")
    secrets = {key: ResolvedSecret(revision=1, value="initial-" + str(index))
               for index, key in enumerate((API_SECRET, FALLBACK_SECRET, PROXY_SECRET))}

    async def resolve(_self, uses):
        selected = [use.id for use in uses]
        missing = set(selected) - secrets.keys()
        if missing:
            raise RuntimeError("命名密钥不存在: " + ",".join(sorted(missing)))
        return {key: secrets[key] for key in selected}

    monkeypatch.setattr(GatewaySecretsClient, "resolve", resolve)
    source_owner = WorkspaceSourceOwner(path=config_root / "workspace-source.sqlite")
    with WorkspaceStateStore(workspace_root=workspace) as store:
        config = ConfigService(config_dir=config_root, config_path=source, workspace_root=workspace,
            workspace_state_store=store, source_owner=source_owner,
            source_owner_workspace_id=load_or_create_workspace_id(workspace))
        config.bind_gateway_requests(MagicMock())
        config.validate_workspace_config()
        dependencies = MagicMock()
        executor = AgentExecutionService(
            config_service=config, background_task_registry=MagicMock(), background_mailbox=MagicMock(),
            job_event_bus=MagicMock(), dependency_provider=dependencies,
            tool_selection_store=MagicMock(), message_stream_store=MagicMock(),
            workspace_id=load_or_create_workspace_id(workspace), workspace_root=workspace,
            session_catalog=MagicMock(), residency_tracker=ThreadResidencyTracker(),
            workspace_file_resource_registry=MagicMock(),
            prepare_thread_resources=MagicMock(return_value=(MagicMock(), MagicMock(), MagicMock(), MagicMock())),
            committed_item_observer=MagicMock(),
            completion_obligation=lambda _agent_id, _metadata: None,
        )
        built_models = []

        def assemble(**kwargs):
            setup = prepare_agent_model(config_service=config, agent_id="default",
                model_plan=kwargs["model_plan"], lifetime_scope=kwargs["lifetime_scope"])
            model = setup.model
            model._provider_http_client(is_async=True)
            built_models.append(model)
            return model

        monkeypatch.setattr(executor, "_assemble_agent", assemble)
        try:
            yield RuntimeCase(config, executor, document, source, secrets, built_models)
        finally:
            await executor.shutdown()
            await config.close()


@pytest.fixture
def acquire_runtime(runtime_case: RuntimeCase):
    sequence = 0
    leases = []

    async def acquire(*, model_plan=None, reasoning_effort=None):
        nonlocal sequence
        sequence += 1
        binding = model_plan if model_plan is not None else runtime_case.config.freeze_model_plan_binding("default", "default")
        lease = await runtime_case.executor._acquire_execution_agent(
            admission=ExecutionAdmission(session_id="session-network", thread_id="thread-network",
                execution_id=f"execution-{sequence}", job_id=f"job-{sequence}",
                admission_idempotency_key=f"admission-{sequence}", execution_origin="turn", turn_id=f"turn-{sequence}"),
            agent_id="default", execution_overrides={}, model_visibility_overrides={},
            model_plan=restore_environment_secret_references(apply_queued_reasoning_effort(binding, reasoning_effort)),
        )
        leases.append(lease)
        return lease
    yield acquire
    for lease in leases:
        lease.release()


async def test_plan_request_parameters_are_frozen_and_warm_thread_adopts_each_send_override(runtime_case, acquire_runtime):
    case = runtime_case
    case.document["settings"]["model_options"] = {
        "request_options": {"parameters": {"temperature": 0.5, "top_p": 0.5}},
    }
    plan = case.document["settings"]["workspace"]["llm"]["model_plans"]["default"]
    plan["primary"] = {"provider_id": "primary", "model_id": "default", "request_options": {
        "parameters": {"temperature": None, "reasoning_effort": "medium", "max_output_tokens": 23},
    }}
    plan["fallbacks"][0]["request_options"] = {"parameters": {"max_tokens": 89}}
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await case.config.reload()
    frozen = case.config.freeze_model_plan_binding("default", "default")
    assert frozen["models"][1]["request_options"]["parameters"] == {
        "temperature": 0.5, "top_p": 0.5, "max_tokens": 89,
    }

    for effort in ("low", "high", None):
        lease = await acquire_runtime(model_plan=frozen, reasoning_effort=effort)
        params = chat_send_params(lease.runtime.agent)
        assert params["reasoning_effort"] == (effort or "medium")
        assert params["max_tokens"] == 23 and params["top_p"] == 0.5
        assert "temperature" not in params
        lease.release()

    case.document["settings"]["model_options"]["request_options"]["parameters"]["top_p"] = 0.7
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await case.config.reload()
    assert frozen["models"][0]["request_options"]["parameters"]["top_p"] == 0.5
    latest = await acquire_runtime()
    assert chat_send_params(latest.runtime.agent)["top_p"] == 0.7
    latest.release()

    plan["fallbacks"][0]["request_options"]["parameters"]["max_completion_tokens"] = 91
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    with pytest.raises(ValueError, match=r"/fallbacks/0.*多个非空长度参数"):
        await case.config.reload()
    assert case.config.freeze_model_plan_binding("default", "default")["models"][1]["request_options"]["parameters"]["max_tokens"] == 89


async def test_secret_revision_rebuilds_after_old_lease_and_deletion_cannot_reuse_pool(
    runtime_case: RuntimeCase, acquire_runtime,
) -> None:
    case = runtime_case
    lease = await acquire_runtime()
    first = lease.runtime.agent
    same = await acquire_runtime()
    assert same.runtime.agent is first and same.generation == lease.generation
    same.release()
    snapshot = case.config.get_snapshot()
    for secret in (API_SECRET, FALLBACK_SECRET, PROXY_SECRET):
        old_model = lease.runtime.agent
        old_client = old_model._owned_async_client
        case.secrets[secret] = ResolvedSecret(revision=2, value="rotated-" + secret[-1])
        pending = asyncio.create_task(acquire_runtime())
        try:
            for _ in range(100):
                if case.executor._residency_tracker.snapshot("session-network", "thread-network").residency == "unloading":
                    break
                await asyncio.sleep(0.01)
            assert not pending.done()
            assert not old_client.is_closed()
            old_generation = lease.generation
            lease.release()
            lease = await asyncio.wait_for(pending, timeout=10)
        finally:
            if not pending.done():
                lease.release()
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        assert old_client.is_closed()
        assert lease.generation > old_generation and lease.runtime.agent is not old_model
        assert case.config.get_snapshot() is snapshot
    active_model = lease.runtime.agent
    active_client = active_model._owned_async_client
    for secret in (API_SECRET, FALLBACK_SECRET, PROXY_SECRET):
        removed = case.secrets.pop(secret)
        try:
            with pytest.raises(RuntimeError, match="命名密钥不存在"):
                await acquire_runtime()
            assert lease.runtime.agent is active_model and not active_client.is_closed()
        finally:
            case.secrets[secret] = removed
    lease.release()


async def test_captured_environment_route_changes_generation_without_option_revision(
    runtime_case: RuntimeCase, acquire_runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = runtime_case
    case.document["settings"]["network"] = {"proxy": {"mode": "environment"}}
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:21001")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:21001")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:21001")
    monkeypatch.setenv("NO_PROXY", "")
    await case.config.reload()
    first_snapshot = case.config.get_snapshot()
    first = await acquire_runtime()
    model, generation = first.runtime.agent, first.generation
    client = model._owned_async_client
    first.release()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:21002")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:21002")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:21002")
    await case.config.reload()
    second_snapshot = case.config.get_snapshot()
    assert second_snapshot.revision == first_snapshot.revision
    assert second_snapshot.network_revision != first_snapshot.network_revision
    second = await acquire_runtime()
    try:
        assert second.generation > generation and second.runtime.agent is not model
        assert client.is_closed()
        assert second.runtime.agent.proxy_routes.revision != model.proxy_routes.revision
        same = await acquire_runtime()
        assert same.runtime.agent is second.runtime.agent
        same.release()
        # 只改来源引用而有效选项和路由相同，不应丢弃已经驻留的模型池。
        case.document["profiles"]["same-primary"] = case.document["profiles"]["primary"]
        case.document["settings"]["workspace"]["llm"]["providers"]["primary"]["config_ref"] = "#/profiles/same-primary"
        case.source.write_text(json.dumps(case.document), encoding="utf-8")
        assert await case.config.reload() is False
        same = await acquire_runtime()
        assert same.generation == second.generation and same.runtime.agent is second.runtime.agent
        same.release()
    finally:
        second.release()


async def test_model_and_background_recipe_remain_on_one_snapshot_during_reload(runtime_case, monkeypatch):
    """构造第一候选后发布新配置，剩余候选、容量及秘密引用仍属于原快照。"""
    from app.runtime import provider_model

    case = runtime_case
    old = case.config.get_snapshot()
    frozen_before = case.config.freeze_model_plan_binding("default", "default")
    runtime = case.config.get_agent_runtime_config("default")
    credentials = await case.config.prepare_llm_credentials(runtime["models"])
    built, resume = threading.Event(), threading.Event()
    original = provider_model.build_model_from_provider
    model_inputs = []

    def paused_build(provider, runtime_config, **kwargs):
        model = original(provider, runtime_config, **kwargs)
        model_inputs.append(dict(provider))
        if len(model_inputs) == 1:
            built.set()
            if not resume.wait(timeout=15):
                raise TimeoutError("配置竞争测试没有释放候选构造")
        return model

    monkeypatch.setattr(provider_model, "build_model_from_provider", paused_build)
    scope = LifetimeScope("model-recipe-snapshot-race")
    task = None
    try:
        with case.config.use_llm_credentials(credentials):
            task = asyncio.create_task(asyncio.to_thread(
                prepare_agent_model, "default", case.config, model_plan=frozen_before, lifetime_scope=scope,
            ))
        assert await asyncio.to_thread(built.wait, 10)
        case.document["profiles"]["primary"]["settings"]["model_options"]["endpoint"] = "http://updated-model.invalid/v1"
        case.source.write_text(json.dumps(case.document), encoding="utf-8")
        assert await case.config.reload()
        assert case.config.get_snapshot() is not old
        resume.set()
        setup = await asyncio.wait_for(task, timeout=10)
        assert [(item.provider_id, item.model_id) for item in setup.routing_middleware._candidates] == [(model["provider_id"], model["model_id"]) for model in frozen_before["models"]]
        assert all(provider["endpoint"] == "http://model.invalid/v1" for provider in model_inputs)
        assert case.config.freeze_model_plan_binding("default", "default")["models"][0]["endpoint"] == "http://updated-model.invalid/v1"
        for recipe in frozen_before["models"]:
            assert "initial-" not in str(recipe)
            assert recipe["endpoint"] == "http://model.invalid/v1"
    finally:
        resume.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await scope.close()


async def test_only_captured_graph_inputs_replace_resident_model(runtime_case, acquire_runtime, monkeypatch):
    case = runtime_case
    config = case.config
    original = config.get_snapshot()
    old_binding = config.freeze_model_plan_binding("default", "default")
    first = await acquire_runtime(model_plan=old_binding)
    model = first.runtime.agent
    original_client = model._owned_async_client
    first.release()
    workspace = case.document["settings"]["workspace"]
    workspace.update({
        "logging": {"llm_requests": {"retention": {"max_records": 4}}},
        "session_history": {"loading": {"initial": {"turns": 4}}},
        "context": {"source_messages": {"grouping": "separate"}, "compaction": {"apply_fraction": 0.86}},
        "ui": {"auto_summarize": False},
    })
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await config.reload()
    current_binding = config.freeze_model_plan_binding("default", "default")
    assert current_binding["config_revision"] != old_binding["config_revision"]
    with config.use_snapshot(original):
        assert config.get_source_message_grouping() == "separate"
        assert config.is_automatic_compaction_enabled()
        assert config.freeze_model_plan_binding("default", "default") == old_binding
    assert not config.is_automatic_compaction_enabled()
    assert await config.reload() is False
    async with await acquire_runtime() as same:
        assert same.runtime.agent is model
    with monkeypatch.context() as guard:
        def unexpected(*args, **kwargs):
            pytest.fail("原配置的暖读不应重新解析方案或物化整份配置")

        guard.setattr(type(config.get_snapshot()), "to_dict", unexpected)
        guard.setattr(config._llm_resolution, "resolve_plan_member", unexpected)
        config.require_instruction_sources_available("default")
        config.get_agent_tool_config("default")
        config.get_tool_policy_resolver("default")
        async with await acquire_runtime() as same:
            assert same.runtime.agent is model
    assert case.built_models == [model] and not original_client.is_closed()

    workspace["agents"]["default"]["instructions"] = {"system_prompt": "下一次请求采用新指令"}
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await config.reload()
    async with await acquire_runtime(model_plan=old_binding) as restored:
        assert restored.runtime.agent is model
    async with await acquire_runtime() as updated:
        updated_model = updated.runtime.agent
        assert updated_model is not model and original_client.is_closed()
    workspace["agents"]["default"]["tools"] = {"confirmation_required": ["task"]}
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await config.reload()
    async with await acquire_runtime() as tools:
        assert tools.runtime.agent is not updated_model
    assert len(case.built_models) == 3


async def test_plugin_declaration_and_environment_credential_have_independent_lifetimes(
    runtime_case, acquire_runtime, monkeypatch,
):
    from dataclasses import replace

    from app.agents.policy.custom_tool_spec import ParsedCustomToolSpec

    case = runtime_case
    monkeypatch.setenv("TEST_RUNTIME_MODEL_KEY", "test-one")
    case.document["profiles"]["primary"]["settings"]["model_options"]["api_key"] = "${TEST_RUNTIME_MODEL_KEY}"
    case.source.write_text(json.dumps(case.document), encoding="utf-8")
    assert await case.config.reload()
    declarations = case.executor._dependency_provider.get_contribution_tool_specs
    tool = ParsedCustomToolSpec(name="plugin_test", factory_path="example:tool", options={"mode": "first"},
                                workspace_registration="workspace-1")
    declarations.return_value = (tool,)
    async with await acquire_runtime() as first:
        generation = first.generation
    monkeypatch.setenv("TEST_RUNTIME_MODEL_KEY", "test-two")
    async with await acquire_runtime() as rotated:
        assert rotated.generation > generation
        generation = rotated.generation
    declarations.return_value = (replace(tool, options={"mode": "second"}),)
    async with await acquire_runtime() as changed:
        assert changed.generation > generation
        generation = changed.generation
    declarations.return_value = (replace(tool, options={"mode": "second"}),)
    async with await acquire_runtime() as same:
        assert same.generation == generation
    assert len(case.built_models) == 3
