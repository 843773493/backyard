"""只读核对真实Provider日志、transport产物与原owner的封存事实。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path

from app.agents.providers.wire_finalize import (
    ChatWireProfile,
    ResponsesWireProfile,
    finalize_provider_wire,
)
from app.core.path_utils import get_session_path_resolver
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.dispatch_ref import SealedContextDispatchRef
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.model_source import ModelSource
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.serialization import normalize_wire_request
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.fork.copy_items import (
    ReadInheritedItems,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    RolloutCanonicalReadMixin,
)
from app.services.infrastructure.rollout_context.storage.checkpoint_state_values import (
    read_state_value,
)
from configs.runtime import read_jsonc_object
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.model_stream.live_requests import provider_inputs, read_live_requests


def expected_replay_profile(
    workspace: Path, *, gateway_id: str, workspace_id: str, image_input_replay: bool = False,
) -> ChatWireProfile:
    """从测试的公开目标和模型配置构造期望来源，冷读时沿用发送端身份。"""
    config = read_jsonc_object(workspace / ".bkyd/workspace.jsonc")
    provider = config["settings"]["workspace"]["llm"]["providers"]["primary"]
    model = provider["models"]["default"]["model"]
    endpoint = config["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
    return ChatWireProfile(
        provider_id="primary", custom_llm_provider="openai", model=model,
        reasoning_content_replay=True, image_input_replay=image_input_replay,
        model_source=ModelSource(
            gateway_id=gateway_id, workspace_id=workspace_id, provider_id="primary",
            model_id="default", protocol="chat_completions", endpoint=endpoint.rstrip("/"),
            model=model, authentication="none",
        ),
    )


def _sealed_profile(identity: str) -> ChatWireProfile | ResponsesWireProfile:
    """测试按发送时的能力身份还原投影，避免读取已变更的当前模型配置。"""
    header, source = identity.removesuffix("|instructions=developer:v1").split("|source=", 1)
    protocol, *parts = header.split("|")
    fields = dict(part.split("=", 1) for part in parts)
    flags = {flag.removesuffix("=1") for flag in fields["caps"].split(",") if flag}
    options = {
        "provider_id": fields["provider"] or None, "custom_llm_provider": fields["custom"],
        "model": fields["model"], "streaming": "streaming" in flags,
        "model_source": None if source == "unknown" else ModelSource.from_dict(json.loads(source)),
    }
    if protocol == "responses":
        profile = ResponsesWireProfile(
            **options, include=tuple(sorted(key[8:] for key in flags if key.startswith("include:"))),
            **{key: True for key in flags if key != "streaming" and not key.startswith("include:")},
        )
    else:
        profile = ChatWireProfile(**options, **{key: True for key in flags if key != "streaming"})
    assert profile.identity() == identity
    return profile


def sealed_request_inputs(
    saver: RolloutCheckpointSaver, session: str, thread: str, snapshot: ContextAssemblySnapshot,
    *, checkpoint_ns: str = "",
) -> dict:
    """精确封存核对完整请求，普通封存只核对可从持久选集投影的输入。"""
    plan = snapshot.as_sealed_plan()
    if snapshot.has_wire_request:
        snapshot.validate_hashes()
        return saver.read_sealed_context_wire(session, thread, plan, checkpoint_ns=checkpoint_ns)
    assert snapshot.request_hash is snapshot.plan_hash is snapshot.request_hash_preimage is None
    profile = _sealed_profile(snapshot.provider_version)
    projected = saver.project_context_plan_for_dispatch(
        session, thread, plan, checkpoint_ns=checkpoint_ns, target_format=snapshot.target_format, wire_profile=profile,
    )
    return provider_inputs(finalize_provider_wire(
        messages=projected.messages, tools=projected.tools, profile=profile, params={"model": profile.model},
        native_request=projected.native["request"] if projected.native is not None else None,
    ))


def assert_captured_inputs(
    snapshot: ContextAssemblySnapshot, expected: dict, request: dict,
) -> None:
    actual = normalize_wire_request(request) if snapshot.has_wire_request else provider_inputs(request)
    assert canonical_json_bytes(actual) == canonical_json_bytes(expected), snapshot.assembly_id


def assert_ordinary_dispatch(
    saver: RolloutCheckpointSaver, snapshot: ContextAssemblySnapshot, request: dict,
) -> None:
    """普通派发不留整份请求。以当次来源和持久选集独立核对模型收到的输入与工具。"""
    assert not snapshot.has_wire_request
    expected = sealed_request_inputs(saver, snapshot.session_id, snapshot.thread_id, snapshot)
    assert_captured_inputs(snapshot, expected, request)


def assert_frozen_requests(
    saver: RolloutCheckpointSaver, session: str, thread: str, *,
    assemblies: Mapping[str, str], frozen: Mapping[str, dict[str, object]],
    captures: Mapping[str, dict[str, object]], provider_versions: Mapping[str, str],
    verified_imports: Mapping[str, dict[str, object]] | None = None,
) -> None:
    """冷读各副本的封存身份；跨端重绑的附件仅在发送端核对实际输入。"""
    for call, assembly in assemblies.items():
        snapshot = saver.get_context_assembly(session, thread, assembly_id=assembly)
        assert snapshot.to_dict() == frozen[call]
        assert snapshot.provider_version == provider_versions[call], call
        assert captures[call]["identity"] == {
            "session_id": snapshot.session_id, "thread_id": snapshot.thread_id, "model_call_id": snapshot.model_call_id,
        }
        if verified_imports is not None and call in verified_imports:
            # 普通请求不会持久化发送端的 alias。目标只能核对发送端已验过的选集及来源。
            assert snapshot.to_dict() == verified_imports[call]
            if not snapshot.has_wire_request:
                continue
        rebuilt = sealed_request_inputs(saver, session, thread, snapshot)
        assert_captured_inputs(snapshot, rebuilt, captures[call]["request"])


def _assert_attempt_metadata(attempt: dict) -> None:
    assert "request" not in attempt
    response = attempt["response"]
    if response is not None:
        assert "choices" not in response and "output" not in response


def assert_provider_wire(
    attempt: dict, saver: RolloutCheckpointSaver, snapshot: ContextAssemblySnapshot, *,
    artifacts: Path, replay: ModelStreamReplay | None,
) -> dict:
    """按真实派发身份核验封存正文。现场出口只保留摘要，手写场景核对测试 transport 实收。"""
    _assert_attempt_metadata(attempt)
    ref = attempt["sealed_dispatch"]
    call = ref["callback_model_call_id"]
    identity = {"session_id": ref["session_id"], "thread_id": ref["thread_id"], "model_call_id": call}
    expected = SealedContextDispatchRef.from_snapshot(
        snapshot, checkpoint_ns=ref["checkpoint_ns"], attempt_key=ref["attempt_key"], callback_model_call_id=call,
    )
    assert ref == expected.binding_identity()
    wire = sealed_request_inputs(
        saver, ref["session_id"], ref["thread_id"], snapshot, checkpoint_ns=ref["checkpoint_ns"],
    )
    if replay is not None:
        capture = json.loads((replay.artifacts / f"{call}.json").read_bytes())
        assert capture["identity"] == identity
        assert_captured_inputs(snapshot, wire, capture["request"])
    else:
        captures = read_live_requests(artifacts, call)
        digest = sha256_jcs(wire)
        for capture in captures:
            assert capture["identity"] == identity
            assert capture["wire_sha256" if snapshot.has_wire_request else "inputs_sha256"] == digest, call
    return wire


def audit_sealed_requests(
    index: Path, log_paths: Iterable[Path], captures: Mapping[str, dict[str, object]],
    *, read_inherited_items: ReadInheritedItems | None = None,
) -> dict[str, object]:
    """不读当前配置、不补业务状态；输入路径由调用方的catalog resolver提供。"""
    sessions = next(path for path in index.parents if path.name == "sessions" and path.parent.name == ".bkyd")
    resolver = get_session_path_resolver(sessions)
    with (
        RolloutCheckpointSaver(sessions) as saver,
        closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as connection,
        index.with_name("rollout.jsonl").open("rb") as stream,
    ):
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        session, thread, state = connection.execute(
            "SELECT session_id,thread_id,database_state FROM database_meta WHERE singleton_id=1",
        ).fetchone()
        assert state == "active"
        assert resolver.resolve_thread_node(session, thread) / "rollout/index.sqlite" == index
        expected_calls = {call for call, record in captures.items()
                          if (record["identity"]["session_id"], record["identity"]["thread_id"]) == (session, thread)}
        assert expected_calls, f"缺少真实transport请求: {session}/{thread}"
        proofs = []
        canonical = {}
        for path in sorted(log_paths):
            log = json.loads(path.read_text(encoding="utf-8"))
            assert log["session_id"] == session
            for attempt in log["upstream"]["attempts"]:
                ref = attempt["sealed_dispatch"]
                assert ref is not None, f"Agent Provider日志缺少封存引用: {path}"
                if (ref["session_id"], ref["thread_id"]) != (session, thread):
                    continue
                call = ref["callback_model_call_id"]
                snapshot = saver.get_context_assembly(
                    session, thread, assembly_id=ref["assembly_id"], checkpoint_ns=ref["checkpoint_ns"],
                )
                assert snapshot.seal_binding is not None
                expected_ref = SealedContextDispatchRef.from_snapshot(
                    snapshot, checkpoint_ns=ref["checkpoint_ns"],
                    attempt_key=ref["attempt_key"], callback_model_call_id=call,
                )
                assert canonical_json_bytes(ref) == canonical_json_bytes(expected_ref.binding_identity()), path
                model = connection.execute(
                    "SELECT m.execution_id,m.assembly_id,e.job_id FROM model_calls m "
                    "JOIN executions e USING(execution_id) WHERE m.model_call_id=? "
                    "AND m.session_id=? AND m.thread_id=?", (call, session, thread),
                ).fetchone()
                assert model == (ref["execution_id"], ref["assembly_id"], log["job_id"]), path
                wire = sealed_request_inputs(saver, session, thread, snapshot, checkpoint_ns=ref["checkpoint_ns"])
                assert_captured_inputs(snapshot, wire, captures[call]["request"])
                _assert_attempt_metadata(attempt)
                for entry in snapshot.selection:
                    source = entry.ref
                    if not entry.included or source.ref_type != "canonical_item":
                        continue
                    if source.ref_id not in canonical:
                        row = connection.execute(
                            "SELECT i.item_sequence,i.jsonl_offset,i.jsonl_length,i.payload_length,"
                            "i.source_revision,e.session_id,e.thread_id FROM item_catalog i "
                            "JOIN executions e USING(execution_id) WHERE i.item_id=?", (source.ref_id,),
                        ).fetchone()
                        if row is None:
                            assert read_inherited_items is not None, source.ref_id
                            item, (owner_session, owner_thread) = read_inherited_items(session, thread, (source.ref_id,))[source.ref_id]
                            resolved = ContextRef.canonical_item(item, session_id=owner_session, thread_id=owner_thread)
                            # 请求选集用目标的上下文身份；读取冻结段时仍核对实际原件归属。
                            assert (source.session_id, source.thread_id) in {(session, thread), (owner_session, owner_thread)}
                            canonical[source.ref_id] = (
                                resolved.item_sequence, resolved.content_length, resolved.source_revision, resolved.content_hash,
                            )
                        else:
                            require_historical_scope(connection, source.session_id, source.thread_id)
                            require_historical_scope(connection, row[5], row[6])
                            item = RolloutCanonicalReadMixin._read_item_at(
                                connection, stream, sequence=row[0], offset=row[1], length=row[2],
                            )
                            canonical[source.ref_id] = (row[0], row[3], row[4], item.content_hash)
                        assert item.item_id == source.ref_id
                    assert canonical[source.ref_id] == (
                        source.item_sequence, source.content_length, source.source_revision, source.content_hash,
                    ), source.ref_id
                proofs.append({
                    "model_call_id": call, "assembly_id": snapshot.assembly_id,
                    "request_hash": snapshot.request_hash, "plan_hash": snapshot.plan_hash,
                    "prefix_epoch": ref["prefix_epoch"], "epoch_reason": ref["epoch_reason"],
                    "prefix_hash": ref["prefix_hash"], "frame_hashes": ref["frame_hashes"],
                    "selection_revision": snapshot.seal_binding.selection_revision,
                    "applied_toolset_revision": snapshot.seal_binding.applied_toolset_revision,
                    "selection_hash": sha256_jcs([entry.to_dict() for entry in snapshot.selection]),
                    "log_file": path.name,
                })
        assert {proof["model_call_id"] for proof in proofs} == expected_calls, (session, thread)
        # checkpoint沿用的非消息状态仍须有精确owner/version和有效正文，不能只验assembly。
        values = connection.execute(
            "SELECT DISTINCT c.value_id,c.channel_name,c.channel_version,p.checkpoint_ns,"
            "c.value_session_id,c.value_thread_id FROM checkpoint_channels c "
            "JOIN checkpoints p USING(checkpoint_id) WHERE c.storage_kind='sqlite_value' AND c.value_state='present'",
        ).fetchall()
        for value_id, channel, version, namespace, value_session, value_thread in values:
            read_state_value(connection, value_id, channel=channel, version=version,
                             checkpoint_ns=namespace, session_id=value_session, thread_id=value_thread)
        assert connection.execute(
            "SELECT count(*) FROM checkpoint_channels c LEFT JOIN context_views v ON v.view_id=c.context_view_id "
            "WHERE c.storage_kind='rollout_view' AND c.value_state IN ('snapshot','delta','present') AND v.view_id IS NULL",
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT count(*) FROM checkpoint_context_source_snapshots c LEFT JOIN context_assemblies a "
            "ON a.assembly_id=c.source_assembly_id WHERE c.source_assembly_id IS NOT NULL AND a.assembly_id IS NULL",
        ).fetchone() == (0,)
        return {"session_id": session, "thread_id": thread, "requests": proofs,
                "canonical_items": len(canonical), "state_versions": len(values),
                "checkpoint_count": connection.execute("SELECT count(*) FROM checkpoints").fetchone()[0]}
