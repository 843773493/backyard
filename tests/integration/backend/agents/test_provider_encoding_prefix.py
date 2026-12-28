"""同一 Saver 连续封存，逐轮对照完整协议转换与实际到达本机的 HTTP 字节。"""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import AsyncExitStack
from io import BytesIO

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, ToolMessage
from PIL import Image

from app.agents.providers import provider_http_client
from app.agents.providers.litellm_chat import BackyardLiteLLMChatModel
from app.agents.providers.openai_responses import BackyardOpenAIResponsesModel
from app.agents.providers.wire_finalize import (
    chat_wire_params,
    chat_wire_profile,
    responses_wire_params,
    responses_wire_profile,
)
from app.agents.sealed_assembly_dispatch import sealed_assembly_dispatch_scope
from app.core.checkpoint_config import build_checkpoint_config
from app.domain.itemized.epoch.prefix_epoch import ProviderProfileItemFrame
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.model_source import ModelSource
from app.domain.itemized.selection import AdoptedSelection, OrderedRefs
from app.runtime.network_proxy import ProxyRoutes
from app.services.infrastructure.rollout_context.provider import target_projection
from app.services.infrastructure.rollout_context.provider.target_projection import (
    PROJECTION_BYTE_LIMIT,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceDescriptor,
)
from app.services.infrastructure.rollout_context.storage.catalog.context_notices import (
    freeze_context_notice_projection,
)
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414 - 共用模型协议桩
)
from tests.unit.services.infrastructure.rollout_context.conftest import (
    source_seal_case as source_seal_case,  # noqa: PLC0414 - 共用真实 Saver
)
from tests.unit.services.infrastructure.rollout_context.test_checkpoint_write_queue import (
    _checkpoint,
)
from tests.unit.services.infrastructure.rollout_context.test_checkpoint_write_queue import (
    graph as graph,  # noqa: PLC0414 - 共用执行授权和首条用户输入
)


def _model(route, endpoint, api_key):
    chat = route == "chat"
    name = "chatgpt/gpt-5.4" if route == "chatgpt" else "openai/gpt-4.1"
    source = ModelSource("gateway", "workspace", "test", "main", "chat_completions" if chat else "responses",
                         endpoint, name, "local")
    model = BackyardLiteLLMChatModel if chat else BackyardOpenAIResponsesModel
    return model(
        model=name, custom_llm_provider=name.split("/")[0], api_key=api_key, api_base=endpoint,
        streaming=True, max_retries=0, proxy_routes=ProxyRoutes(()),
        image_input_replay=True, model_source=source,
        **({} if chat else {"reasoning_items_encrypted_replay": True, "reasoning_items_summary_replay": True}),
    )


def _prepare(case, manager, model, index, options, *, exact_replay=False):
    responses = isinstance(model, BackyardOpenAIResponsesModel)
    profile = responses_wire_profile(model) if responses else chat_wire_profile(model)
    params = responses_wire_params(model, kwargs=options) if responses else chat_wire_params(model, kwargs=options, stream=True)
    key = f"create-{index}"
    tools = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=({"type": "function", "function": {
        "name": "read", "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}},
    }},))
    # 与模型执行一致，直接采用冻结结果。诊断入口会另外导出完整的原生选集。
    with case.saver.provider_preparation_scope():
        frozen = case.saver.freeze_context_for_provider(
            case.owner.session_id, case.owner.thread_id, turn_id=str(case.accepted["turn_id"]),
            execution_id=str(case.accepted["initial_execution_id"]),
            plan_creation_idempotency_key=key, seal_idempotency_key=f"seal-{index}",
            context_source_manager=manager, tool_set_supplier=lambda: tools, exact_replay=exact_replay,
            provider_version=profile.identity(), wire_profile=profile, wire_params=params,
            target_format="responses" if responses else "chat_completions",
            **case.activation_contract(case.saver, plan_creation_idempotency_key=key),
        )
        return case.saver.seal_context_for_provider(frozen)


async def _send(model, sealed, options):
    with sealed_assembly_dispatch_scope(
        sealed["dispatch_ref"], sealed["snapshot"], resource_refs=sealed["resource_refs"],
        provider_params=sealed["provider_params"], wire_request=sealed["wire_request"],
    ):
        return [chunk async for chunk in model.astream(sealed["messages"], tools=sealed["tools"], **options)]


def _append(messages, model, index, *, images=False):
    ids = [f"call-{index}-{n}" for n in range(2 if images else 1)]
    messages.append(AIMessage(
        id=f"assistant-{index}", content=[{
            "type": "reasoning_items", "reasoning_items": [{
                "type": "reasoning", "encrypted_content": f"private-{index}",
                "summary": [{"type": "summary_text", "text": "保留摘要"}],
            }],
        }] if images else "",
        tool_calls=[{"id": key, "name": "read", "args": {"n": n}} for n, key in enumerate(ids)],
        response_metadata={"model_call_id": f"model-{index}", "model_source": model.model_source.to_dict()},
    ))
    for key in reversed(ids):
        content = f'结果 "{key}"\n\\]{{}},'
        if images:
            image = BytesIO()
            Image.new("RGB", (2, 2), "blue" if key == ids[0] else "red").save(image, "PNG")
            content = [
                {"type": "text", "text": content},
                {"type": "image", "base64": base64.b64encode(image.getvalue()).decode("ascii"), "mime_type": "image/png"},
            ]
        messages.append(ToolMessage(id=f"result-{key}", name="read", tool_call_id=key, content=content))


@pytest.fixture
def independent_projection(source_seal_case, monkeypatch):
    saver = source_seal_case.saver
    original = saver.project_frozen_context_request
    checked = []

    def project(context, items, bodies, **kwargs):
        result = original(context, items, bodies, **kwargs)
        if kwargs.get("collect_prefix"):
            cold = original(context, items, bodies, wire_profile=kwargs["wire_profile"], wire_params=kwargs["wire_params"])
            assert cold.wire_request == result.wire_request
            assert cold.input_requirements == result.input_requirements
            if result.projection.native is not None:
                assert result.projection.native["wire_sources"] == cold.projection.native["wire_sources"]
                assert result.projection.native["wire_sources"] is result.projected_prefix.sources
                assert result.projection.native["request"]["input"] is result.projected_prefix.inputs
            previous = kwargs.get("projected_prefix")
            if previous is not None:
                assert result.projection.plan.refs == cold.projection.plan.refs[previous.selection_count:]
                assert result.projected_prefix.selection_count == len(cold.projection.plan.refs)
            checked.append(result.projection.plan.plan_id)
        return result

    monkeypatch.setattr(saver, "project_frozen_context_request", project)
    return checked


@pytest.mark.parametrize("route", ["chat", "responses", "chatgpt"])
async def test_sealed_tool_groups_match_full_sdk_bytes(
    source_seal_case, graph, independent_projection, native_http_server, monkeypatch, route,
):
    state, endpoint = native_http_server
    state.raw_requests = []
    model = _model(route, endpoint, state.api_key)
    saver, owner, first = graph
    manager = source_seal_case.manager()
    manager.register(ContextSourceDescriptor(
        source_id="instruction:sdk", source_kind="agent_instructions", name="协议说明",
        description="连续工具读取", internal_locator="instruction-producer://sdk",
        root_placement="root_eligible",
    ), tracking_status="tracked")
    messages = [first]
    config = build_checkpoint_config(owner[1])
    field = "messages" if route == "chat" else "input"
    encoded = []
    copied = []
    callbacks = []
    encode = provider_http_client._encode_prefix
    history = provider_http_client.sdk_history

    class Observer(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
            batch, = messages
            callbacks.append((str(run_id), [m.tool_call_id for m in batch if isinstance(m, ToolMessage)]))

    def copy_history(items):
        copied.append(len(items))
        return history(items)

    def observe(body, key, attempt):
        encoded.append((attempt.offset, len(body[key])))
        return encode(body, key, attempt)

    monkeypatch.setattr(provider_http_client, "_encode_prefix", observe)
    monkeypatch.setattr(provider_http_client, "sdk_history", copy_history)
    model.callbacks = [Observer()]
    previous = 0
    calls = []
    sampled_assemblies = []
    try:
        async with saver.execution_connections(*owner):
            queue = saver.active_writes()
            cache = queue.selection.projections
            for index in range(33):
                if index in {0, 15}:
                    manager.observe("instruction:sdk", f"逐项检查文件 {index}\n", revision=f"sdk:{index}")
                batch = manager.prepare_pending()
                images = index in {2, 18}
                if index != 12:
                    _append(messages, model, index, images=images)
                    calls.extend([f"call-{index}-{n}" for n in range(2 if images else 1)])
                    version = str(index + 1)
                    config = await saver.aput(
                        config, _checkpoint(version, messages),
                        {"source": "loop" if index else "input"}, {"messages": version},
                    )
                    await queue.flush()
                options = {"parallel_tool_calls": bool(index % 2)}
                sealed = await asyncio.to_thread(_prepare, source_seal_case, manager, model, index, options)
                await queue.flush()
                if batch is not None:
                    manager.acknowledge_sealed_pending(batch, sealed["snapshot"].seal_binding)
                assert independent_projection[-1] == sealed["snapshot"].plan_id
                # 版本未知时让原 SDK 处理完整冻结输入，不借用或发布当前前缀。
                with monkeypatch.context() as patch:
                    patch.setattr(provider_http_client, "_LITELLM_VERSION", "unverified")
                    assert await _send(model, sealed, options)
                assert await _send(model, sealed, options)
                assert len(state.raw_requests) == len(state.requests) == 2 * (index + 1)
                assert state.raw_requests[-1] == state.raw_requests[-2]
                snapshot = sealed["snapshot"]
                if index in {0, 16, 32}:
                    sampled_assemblies.append(snapshot.assembly_id)
                saver.register_model_call(
                    owner[0], thread_id=owner[1], execution_id=snapshot.execution_id,
                    model_call_id=snapshot.model_call_id, attempt=index + 1, provider=route,
                    assembly_id=snapshot.assembly_id, dispatch_state="dispatched",
                )
                body = state.requests[-1]["body"]
                assert body["stream"] is True
                assert body["parallel_tool_calls"] == options["parallel_tool_calls"]
                assert "previous_response_id" not in body
                if field == "messages":
                    actual = [r["tool_call_id"] for r in body[field] if r.get("role") == "tool"]
                else:
                    actual = [r["call_id"] for r in body[field] if r.get("type") == "function_call_output"]
                assert actual == calls
                assert len(callbacks) == len(copied) == len(state.requests)
                assert callbacks[-2:] == [(sealed["dispatch_ref"].callback_model_call_id, calls)] * 2
                assert copied[-2:] == [len(body[field]), len(body[field]) - previous]
                assert len(encoded) == index + 1
                assert encoded[-1] == (previous, len(body[field]) - previous)
                previous = len(body[field])
                assert 0 < cache.encoded_bytes < cache.retained_bytes <= PROJECTION_BYTE_LIMIT
            # 来源未变的续跑只查根与独立登记的来源。展开前面所有请求的工具范围会超过此界限。
            with saver._storage.storage.write_connection(*owner) as writer:
                assert writer.execute("SELECT COUNT(*) FROM context_assembly_ranges").fetchone()[0] >= 30
                writer.set_progress_handler(lambda: 1, 15_000)
                try:
                    assert not saver._storage.executions.record_first_root_adoption(writer, snapshot, checkpoint_ns="")
                    assert not freeze_context_notice_projection(writer, snapshot.model_call_id, snapshot.active_view_id)
                finally:
                    writer.set_progress_handler(None, 0)
            # 首、中、末三份都只查本轮根，不能展开整条 Thread 或目标请求的全部选段。
            with saver._storage.storage.open_read_snapshot(*owner) as read:
                for assembly_id in sampled_assemblies:
                    read.connection.set_progress_handler(lambda: 1, 15_000)
                    try:
                        prefix = saver._storage.assemblies.provider_preflight_record(read, assembly_id=assembly_id)
                    finally:
                        read.connection.set_progress_handler(None, 0)
                    assert prefix is not None and prefix.assembly_id == assembly_id
            payload = json.dumps(body, ensure_ascii=False)
            assert payload.count("data:image/png;base64,") == 4
            assert ("private-18" in payload) == (field == "input")
            assert "逐项检查文件 15" in payload
            # 用实际接收的最后一份请求对照主动淘汰及连续超额。只改本地配额，模型窗口和参数不变。
            expected = state.raw_requests[-1]
            prefix = sealed["snapshot"].seal_binding.prefix.state
            controls = saver.load_context_source_control_states(source_seal_case.owner)
            cache.clear()
            monkeypatch.setattr(target_projection, "PROJECTION_BYTE_LIMIT", 1)
            for index in (33, 34):
                received = len(state.raw_requests)
                cold = await asyncio.to_thread(_prepare, source_seal_case, manager, model, index, options)
                await queue.flush()
                assert await _send(model, cold, options)
                assert len(state.raw_requests) == received + 1
                assert state.raw_requests[-1] == expected
                actual_prefix = cold["snapshot"].seal_binding.prefix.state
                assert actual_prefix.epoch == prefix.epoch and actual_prefix.frames == prefix.frames
                assert saver.load_context_source_control_states(source_seal_case.owner) == controls
                assert manager.prepare_pending() is None
                assert len(cache) == cache.retained_bytes == cache.encoded_bytes == 0
        assert len(cache) == cache.retained_bytes == cache.encoded_bytes == 0
    finally:
        await model.aclose()


@pytest.mark.parametrize(("route", "damage"), [
    ("chat", None), ("responses", None), ("chatgpt", None),
    ("chat", "middle"), ("chat", "range"), ("chat", "prefix_end"),
])
async def test_ordinary_selection_crosses_pages_without_copying_old_tool_groups(
    source_seal_case, graph, native_http_server, monkeypatch, route, damage,
):
    from app.services.infrastructure.rollout_context.assembly import manifest

    state, endpoint = native_http_server
    model = _model(route, endpoint, state.api_key)
    saver, owner, first = graph
    manager = source_seal_case.manager()
    messages = [first]
    config = build_checkpoint_config(owner[1])
    assemblies = []
    try:
        async with AsyncExitStack() as scope:
            if damage:
                scope.enter_context(pytest.raises(RuntimeError, match="context assembly selection manifest"))
            await scope.enter_async_context(saver.execution_connections(*owner))
            queue = saver.active_writes()
            for index in range(3):
                for group in range((len(messages) - 1) // 2, 64 + index):
                    _append(messages, model, group)
                version = str(index + 1)
                config = await saver.aput(
                    config, _checkpoint(version, messages),
                    {"source": "loop" if index else "input"}, {"messages": version},
                )
                await queue.flush()
                if index == 1 and damage:
                    with saver._storage.storage.write_connection(*owner) as writer:
                        if damage == "middle":
                            # 保持数量、首尾和范围坐标不变，只交换共享页中间两项。
                            rows = writer.execute(
                                "SELECT m.block_id,m.member_index,m.item_sequence FROM context_assemblies a "
                                "JOIN context_view_item_blocks b ON b.view_id=a.snapshot_view_id "
                                "JOIN context_membership_items m USING(block_id) "
                                "WHERE a.assembly_id=? AND m.context_ordinal IN (45,46) ORDER BY m.context_ordinal",
                                (assemblies[0].assembly_id,),
                            ).fetchall()
                            assert len(rows) == 2
                            writer.executemany(
                                "UPDATE context_membership_items SET item_sequence=? WHERE block_id=? AND member_index=?",
                                [(rows[1 - i][2], block, member) for i, (block, member, _) in enumerate(rows)],
                            )
                        elif damage == "prefix_end":
                            changed = writer.execute(
                                "UPDATE context_block_sets SET prefix_end=prefix_end-1 WHERE prefix_end>0 "
                                "AND set_sequence=(SELECT block_set_sequence FROM context_views "
                                "WHERE view_id=?)", (assemblies[0].active_view_id,),
                            )
                            assert changed.rowcount == 1
                        else:
                            changed = writer.execute("UPDATE context_assembly_ranges SET context_start=context_start+1")
                            assert changed.rowcount == 1
                        writer.commit()
                    await asyncio.to_thread(_prepare, source_seal_case, manager, model, index, {})
                    await queue.flush()
                    pytest.fail("前驱已被篡改，不应提交后继")
                with monkeypatch.context() as patch:
                    if index:
                        def unexpected_full_scan(*args):
                            pytest.fail("稳定追加不得重建旧选集")

                        def new_group(
                            frame, prior=assemblies[-1].seal_binding.prefix.state.frames,
                            item_ids=ProviderProfileItemFrame.item_ids,
                        ):
                            assert frame.ordinal > len(prior), "采用时重新提取了旧帧分组"
                            return item_ids(frame)

                        patch.setattr(ProviderProfileItemFrame, "item_ids", new_group)
                        patch.setattr(manifest, "_selection_rows", unexpected_full_scan)
                        patch.setattr(HistoryPages, "__iter__", unexpected_full_scan)
                        patch.setattr(OrderedRefs, "__iter__", unexpected_full_scan)
                        patch.setattr(AdoptedSelection, "__iter__", unexpected_full_scan)
                    sealed = await asyncio.to_thread(_prepare, source_seal_case, manager, model, index, {})
                    await queue.flush()
                snapshot = sealed["snapshot"]
                reference = sealed["dispatch_ref"]
                assert reference.request_hash is None
                identity = reference.binding_identity()
                assert identity.pop("reference_hash") == sha256_jcs(identity)
                exported = reference.to_dict()
                assert type(reference).from_dict(exported) == reference
                for invalid in ({"reference_hash": ""}, {"frame_hashes": exported["frame_hashes"][1:]}):
                    with pytest.raises(ValueError, match="dispatch reference hash"):
                        type(reference).from_dict(exported | invalid)
                if index:
                    parent = assemblies[-1]
                    before, after = parent.seal_binding.prefix.state, snapshot.seal_binding.prefix.state
                    for old, new in (
                        (parent.selection.local_index.canonical, snapshot.selection.local_index.canonical),
                        (before.frames, after.frames), (before.frame_hashes, after.frame_hashes),
                    ):
                        assert isinstance(old, HistoryPages) and isinstance(new, HistoryPages)
                        assert old._pages[0] is new._pages[0]
                assemblies.append(snapshot)
                with saver._storage.storage.read_connection(*owner) as read:
                    assert read.execute(
                        "SELECT plan_ordinal,context_start,member_count FROM context_assembly_ranges "
                        "JOIN context_assemblies USING(seal_sequence) WHERE assembly_id=?", (snapshot.assembly_id,),
                    ).fetchall() == [(1, 1, 127 + 2 * index)]
                    assert read.execute(
                        "SELECT plan_ordinal,ref_id FROM context_assembly_selections "
                        "WHERE assembly_id=? ORDER BY plan_ordinal", (snapshot.assembly_id,),
                    ).fetchall() == [(entry.plan_ordinal, entry.ref.ref_id) for entry in snapshot.selection]
        if damage:
            with saver._storage.storage.read_connection(*owner) as read:
                assert read.execute("SELECT assembly_id FROM context_assemblies").fetchall() == [(assemblies[0].assembly_id,)]
            return
        with type(saver)(saver._storage.storage.sessions_dir) as cold:
            for snapshot in assemblies:
                restored = cold.get_context_assembly(*owner, assembly_id=snapshot.assembly_id)
                assert tuple(restored.selection) == tuple(snapshot.selection)
                assert restored.seal_binding == snapshot.seal_binding
    finally:
        await model.aclose()
