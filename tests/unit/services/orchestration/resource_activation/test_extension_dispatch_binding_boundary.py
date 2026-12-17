"""扩展 dispatch binding 与 plan/request/ToolSetRef hash 的边界合同测试（9.x 扩展验收）。

锁定三条互斥边界：

* ``extension_dispatch_binding_hash``（及其 catalog binding hash、目标身份）
  不进入 ``context-plan-hash:v2`` 的 canonical preimage；
* 不进入 Provider ``ToolSetRef`` 的 manifest content_hash；
* 不进入仅描述 Provider wire bytes 的 ``request_hash``。

证明方式：探针 monkeypatch plan/request hash 使用的唯一 ``sha256_jcs``，捕获真实
canonical preimage 与 digest，再断言扩展 binding 身份既不出现在 preimage 中、也
不等于任一 digest。反向同时成立：Provider 可见直接工具变化会改变 plan/request
hash，但不会改变已封存的 dispatch binding hash。
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.agents.extension_dispatch_batch import ExtensionDispatchBatch
from app.domain.itemized.hashing import canonical_json_bytes, sha256_jcs
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.plans.request import ContextRequestPlan
from app.domain.itemized.selection import ContextSelectionEntry
from app.services.infrastructure.mcp.extension_catalog import (
    EXTENSION_TOOL_ENVELOPE_IDENTITY,
    ExtensionCatalogUnavailableError,
    ExtensionDispatchBindingRef,
    ExtensionTargetBindingInput,
    build_extension_catalog_binding,
)
from app.services.infrastructure.mcp.frozen_catalog import FrozenExtensionDispatch
from app.services.infrastructure.rollout_context.activation.common import (
    ResourceActivationStoreError,
)

SESSION_ID = "ses_boundary"
PLAN_ID = "plan_boundary"
ASSEMBLY_ID = "assembly_boundary"
TARGET_ID = "mcp__mini__echo"


def _direct_tools(extra: str | None = None) -> list[dict[str, object]]:
    """Provider 可见直接工具 + 固定信封；扩展目标目录不进入其中。"""
    tools: list[dict[str, object]] = [
        {"tool_id": "read_file", "description": "读取"},
        {
            "tool_id": EXTENSION_TOOL_ENVELOPE_IDENTITY.split("@", 1)[0],
            "description": EXTENSION_TOOL_ENVELOPE_IDENTITY,
        },
    ]
    if extra is not None:
        tools.append({"tool_id": extra, "description": "新增直接工具"})
    return tools


def _plan(tool_snapshot: list[dict[str, object]]) -> ContextRequestPlan:
    manifest_ref = ToolSetRef.from_tool_snapshot(
        snapshot_id="tool-set:boundary",
        session_id=SESSION_ID,
        thread_id="main",
        plan_id=PLAN_ID,
        tools=tool_snapshot,
        source_revision="tool-rev:boundary",
    )
    bound_ref = replace(manifest_ref, assembly_id=ASSEMBLY_ID)
    selection = (
        ContextSelectionEntry(
            assembly_id=ASSEMBLY_ID,
            plan_ordinal=0,
            ref=bound_ref,
            selection_kind="tool_set",
            source_revision=bound_ref.source_revision,
            content_length=bound_ref.content_length,
            content_hash=bound_ref.content_hash,
        ),
    )
    return ContextRequestPlan(
        session_id=SESSION_ID,
        thread_id="main",
        plan_id=PLAN_ID,
        refs=(),
        tool_set_refs=(manifest_ref,),
        active_view_id="view:boundary",
        history_view_revision=1,
    ).seal_for_assembly(ASSEMBLY_ID, selection=selection)


def _dispatch(
    *,
    catalog_revision: str,
    guidance_revision: str,
    policy_revision: str = "resource-activation-policy:v1:test",
    generation: int = 1,
    args: dict[str, object] | None = None,
) -> ExtensionDispatchBindingRef:
    binding = build_extension_catalog_binding(
        catalog_revision=catalog_revision,
        generation=generation,
        targets=[
            ExtensionTargetBindingInput(
                target_id=TARGET_ID,
                origin="mcp",
                server_id="mini",
                connection_ref="mcp-connection:v1:" + "a" * 32 + ":1",
                input_schema={"type": "object", "properties": args if args is not None else {"text": {"type": "string"}}},
            )
        ],
    )
    return ExtensionDispatchBindingRef(
        binding_ref=binding,
        guidance_revision=guidance_revision,
        activation_policy_revision=policy_revision,
        owner_session_id=SESSION_ID,
        owner_thread_id="main",
        execution_id="execution:boundary",
        turn_id="turn:boundary",
    )


@pytest.fixture
def dispatch_batch() -> tuple[ExtensionDispatchBatch, ExtensionDispatchBindingRef]:
    return ExtensionDispatchBatch(SESSION_ID, "main"), replace(
        _dispatch(catalog_revision="sha256:" + "a" * 64, guidance_revision="sha256:" + "b" * 64),
        model_call_id="model-call",
    )


@pytest.mark.parametrize("warm", [False, True])
async def test_dispatch_batch_reuses_only_original_model_call(
    dispatch_batch: tuple[ExtensionDispatchBatch, ExtensionDispatchBindingRef], warm: bool,
) -> None:
    batch, first = dispatch_batch
    calls = []
    second = replace(
        _dispatch(catalog_revision="sha256:" + "c" * 64, guidance_revision="sha256:" + "d" * 64),
        model_call_id="next-model-call",
    )

    first_frozen = Mock(spec=FrozenExtensionDispatch, dispatch=first)
    second_frozen = Mock(spec=FrozenExtensionDispatch, dispatch=second)

    async def resolve(frozen: FrozenExtensionDispatch, call_id: str) -> FrozenExtensionDispatch:
        async def restore() -> FrozenExtensionDispatch:
            calls.append(frozen.dispatch.model_call_id)
            return frozen

        assert frozen.dispatch.model_call_id is not None
        return await batch.prepare(
            model_call_id=frozen.dispatch.model_call_id, tool_call_id=call_id,
            pending_calls=lambda: {"one", "two"}, restore=restore,
        )

    if warm:
        batch.retain(first_frozen, {"one", "two"})
    assert await resolve(first_frozen, "one") is first_frozen
    assert await resolve(first_frozen, "two") is first_frozen
    assert batch.require(owner=(SESSION_ID, "main"), model_call_id="model-call", tool_call_id="one") is first_frozen
    with pytest.raises(ExtensionCatalogUnavailableError, match="原模型响应"):
        await resolve(first_frozen, "forged")
    assert calls == ([] if warm else ["model-call"])

    assert await resolve(second_frozen, "one") is second_frozen
    assert calls[-1] == "next-model-call"


async def test_dispatch_batch_shares_missing_snapshot_failure(
    dispatch_batch: tuple[ExtensionDispatchBatch, ExtensionDispatchBindingRef],
) -> None:
    batch, _ = dispatch_batch
    reads = 0

    async def restore() -> FrozenExtensionDispatch:
        nonlocal reads
        reads += 1
        raise ResourceActivationStoreError("resource-activation-unavailable", "原目录正文已丢失")

    for call_id in ("one", "two"):
        with pytest.raises(ExtensionCatalogUnavailableError, match="原目录正文已丢失"):
            await batch.prepare(
                model_call_id="model-call", tool_call_id=call_id,
                pending_calls=lambda: {"one", "two"}, restore=restore,
            )
    assert reads == 1


def _captured_preimages(monkeypatch: pytest.MonkeyPatch, plan: ContextRequestPlan):
    """捕获 plan hash 与 request hash 的真实 canonical preimage 与 digest。"""
    from app.domain.itemized.hash import plan_hash as plan_hash_module
    from app.domain.itemized.hash import request_hash as request_hash_module

    captured: dict[str, list[object]] = {"payloads": [], "digests": []}

    def _record(value: object) -> str:
        captured["payloads"].append(value)
        digest = sha256_jcs(value)
        captured["digests"].append(digest)
        return digest

    monkeypatch.setattr(plan_hash_module, "sha256_jcs", _record)
    monkeypatch.setattr(request_hash_module, "sha256_jcs", _record)
    plan_digest = plan.plan_hash()
    request_digest = request_hash_module.context_request_hash(plan, "provider-x")
    return plan_digest, request_digest, captured


def test_dispatch_identity_absent_from_plan_and_request_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(_direct_tools())
    dispatch = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "b" * 64,
    )
    plan_digest, request_digest, captured = _captured_preimages(monkeypatch, plan)
    assert captured["payloads"], "探针必须捕获到 plan/request preimage"

    rendered = "\n".join(canonical_json_bytes(payload).decode() for payload in captured["payloads"])
    # 扩展 binding 身份不进入任何 preimage。
    assert dispatch.dispatch_binding_hash not in rendered
    assert dispatch.binding_ref.binding_hash not in rendered
    assert dispatch.binding_ref.catalog_revision not in rendered
    assert dispatch.guidance_revision not in rendered
    assert dispatch.activation_policy_revision not in rendered
    assert dispatch.binding_ref.binding_id not in rendered
    # 独立 hash 不等于 plan/request hash。
    assert dispatch.dispatch_binding_hash != plan_digest
    assert dispatch.dispatch_binding_hash != request_digest


def test_dispatch_hash_differs_when_catalog_or_guidance_changes() -> None:
    """catalog semantic revision / 指引 / 策略变化必须改变独立 dispatch hash。"""
    base = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "b" * 64,
    )
    catalog_changed = _dispatch(
        catalog_revision="sha256:" + "c" * 64,
        guidance_revision="sha256:" + "b" * 64,
    )
    guidance_changed = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "d" * 64,
    )
    policy_changed = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "b" * 64,
        policy_revision="resource-activation-policy:v1:other",
    )
    hashes = {
        base.dispatch_binding_hash,
        catalog_changed.dispatch_binding_hash,
        guidance_changed.dispatch_binding_hash,
        policy_changed.dispatch_binding_hash,
    }
    assert len(hashes) == 4
    # 运行 identity 不进入内容 hash。
    identity_changed = ExtensionDispatchBindingRef(
        binding_ref=base.binding_ref,
        guidance_revision=base.guidance_revision,
        activation_policy_revision=base.activation_policy_revision,
        owner_session_id="ses_other",
        owner_thread_id="other",
        execution_id="execution:other",
        turn_id="turn:other",
    )
    assert identity_changed.dispatch_binding_hash == base.dispatch_binding_hash


def test_member_schema_change_moves_catalog_and_dispatch_hash() -> None:
    """仅成员 schema 改变时，catalog 与 dispatch hash 都覆盖该成员。"""
    catalog_revision = "sha256:" + "a" * 64
    base = _dispatch(
        catalog_revision=catalog_revision,
        guidance_revision="sha256:" + "b" * 64,
        generation=3,
        args={"text": {"type": "string"}},
    )
    schema_changed = _dispatch(
        catalog_revision=catalog_revision,
        guidance_revision="sha256:" + "b" * 64,
        generation=3,
        args={"text": {"type": "number"}},
    )

    base_member = base.binding_ref.members[0]
    changed_member = schema_changed.binding_ref.members[0]
    assert replace(base_member, schema_hash=changed_member.schema_hash) == changed_member
    assert base.binding_ref.catalog_revision == schema_changed.binding_ref.catalog_revision
    assert base.binding_ref.generation == schema_changed.binding_ref.generation
    assert base.binding_ref.binding_id != schema_changed.binding_ref.binding_id
    assert base_member.schema_hash != changed_member.schema_hash

    base_catalog_preimage = base.binding_ref.binding_preimage()
    changed_catalog_preimage = schema_changed.binding_ref.binding_preimage()
    assert base_catalog_preimage["members"] == [base_member.to_dict()]
    assert changed_catalog_preimage["members"] == [changed_member.to_dict()]
    assert {
        **base_catalog_preimage,
        "binding_id": schema_changed.binding_ref.binding_id,
        "members": [changed_member.to_dict()],
    } == changed_catalog_preimage
    assert base.binding_ref.binding_hash != schema_changed.binding_ref.binding_hash

    base_dispatch_preimage = base.dispatch_preimage()
    changed_dispatch_preimage = schema_changed.dispatch_preimage()
    assert base_dispatch_preimage["members"] == [base_member.to_dict()]
    assert changed_dispatch_preimage["members"] == [changed_member.to_dict()]
    assert {
        **base_dispatch_preimage,
        "catalog_binding_hash": schema_changed.binding_ref.binding_hash,
        "members": [changed_member.to_dict()],
    } == changed_dispatch_preimage
    assert base.dispatch_binding_hash != schema_changed.dispatch_binding_hash


def test_toolset_manifest_hash_has_no_extension_identity() -> None:
    """ToolSetRef manifest 只含 Provider 可见直接工具 + 固定信封。"""
    plan = _plan(_direct_tools())
    tool_ref = plan.selection[0].ref
    assert isinstance(tool_ref, ToolSetRef)
    manifest_preimage = tool_ref.manifest_preimage()
    tool_ids = {str(tool["tool_id"]) for tool in manifest_preimage["tools"]}
    assert tool_ids == {"read_file", "invoke_extension_tool"}
    # manifest hash 可独立重算且只覆盖 manifest preimage。
    assert tool_ref.content_hash == sha256_jcs(manifest_preimage)
    serialized = canonical_json_bytes(manifest_preimage).decode()
    assert TARGET_ID not in serialized
    assert "extension-catalog-binding" not in serialized
    assert "extension-dispatch-binding" not in serialized


def test_direct_tool_change_moves_plan_hash_but_not_dispatch_hash() -> None:
    """Provider wire prefix 变化改变 plan/request hash，但封存 dispatch hash 不漂移。"""
    baseline = _plan(_direct_tools())
    extended = _plan(_direct_tools(extra="write_file"))
    assert baseline.plan_hash() != extended.plan_hash()
    dispatch = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "b" * 64,
    )
    sealed_hash = dispatch.dispatch_binding_hash
    assert dispatch.verify().dispatch_binding_hash == sealed_hash


def test_inner_catalog_change_does_not_move_plan_hash() -> None:
    """内层目录变化（新 target）不制造 ToolSetRef/plan hash 漂移。"""
    plan = _plan(_direct_tools())
    plan_hash = plan.plan_hash()
    first = _dispatch(
        catalog_revision="sha256:" + "a" * 64,
        guidance_revision="sha256:" + "b" * 64,
        generation=1,
    )
    second = _dispatch(
        catalog_revision="sha256:" + "c" * 64,
        guidance_revision="sha256:" + "b" * 64,
        generation=2,
    )
    assert first.dispatch_binding_hash != second.dispatch_binding_hash
    # plan hash 与 Provider ToolSetRef 完全不受内层目录变化影响。
    assert plan.plan_hash() == plan_hash
    tool_ref = plan.selection[0].ref
    assert isinstance(tool_ref, ToolSetRef)
    assert tool_ref.content_hash == sha256_jcs(tool_ref.manifest_preimage())


@pytest.mark.parametrize("version", ["v1", "v2"])
def test_legacy_binding_cannot_be_reinterpreted_as_full_schema_binding(version: str) -> None:
    dispatch = _dispatch(catalog_revision="sha256:" + "a" * 64, guidance_revision="sha256:" + "b" * 64)
    legacy = dispatch.to_dict()
    legacy["binding_id"] = str(legacy["binding_id"]).replace("ext-catalog:v3:", f"ext-catalog:{version}:")
    original_bytes = canonical_json_bytes(legacy)
    with pytest.raises(ExtensionCatalogUnavailableError, match="历史记录可读"):
        ExtensionDispatchBindingRef.from_sealed_snapshot(legacy)
    assert canonical_json_bytes(legacy) == original_bytes
    assert ExtensionDispatchBindingRef.from_sealed_snapshot(dispatch.to_dict()) == dispatch
