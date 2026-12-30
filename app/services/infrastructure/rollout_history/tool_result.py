"""工具结果的历史身份与不可变完整输出读取，不执行或重放工具。"""

import hashlib
import json
from collections.abc import Mapping

from app.core.exceptions import NotFoundError
from app.core.execution_identity import get_current_gateway_id
from app.core.resource_uri import parse_thread_item_uri
from app.core.tool_activity import subcall_state
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.schemas.internal_v2.history_evidence import (
    HistoryEvidencePage,
    HistoryEvidenceRequest,
)
from app.schemas.internal_v2.message_stream import TranscriptHistoryVersionDTO
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
)
from app.services.infrastructure.rollout_history.snapshot import HistoryReadView
from app.services.infrastructure.tool_output_store import (
    HistoricalToolOutput,
    ToolOutputStore,
    read_program_calls,
)
from app.services.mapping.itemized.history_turns.tools import history_tool_call_id


class ToolOutputChangedError(ValueError):
    """canonical 引用对应的完整工具输出已不再是原版本。"""


def tool_result_identity(item: CanonicalItemRecord) -> dict[str, str]:
    payload = item.payload if isinstance(item.payload, Mapping) else {}
    evidence = item.tool_result_evidence
    call_id = evidence.tool_call_id if evidence is not None else payload["tool_call_id"]
    return {"tool_call_id": history_tool_call_id(item.projection_identity or ItemProjectionIdentity(), call_id),
            "tool_name": str(payload.get("name") or "tool")}


def read_tool_result_output(
    item: CanonicalItemRecord, store: ToolOutputStore | None, remaining_bytes: int,
    *, snapshot: RolloutReadSnapshot,
) -> tuple[str | None, int] | None:
    """只沿 canonical 的输出引用读一次；预算不足时返回所需字节而不打开文件。"""
    output = HistoricalToolOutput.from_payload(item.payload)
    if output is None:
        return None
    if output.byte_count > remaining_bytes:
        return None, output.byte_count
    if store is None:
        raise RuntimeError("工具结果搜索未装配原 ToolOutputStore")
    result = store.read_historical(
        output, session_id=snapshot.session_id, rollout_root=snapshot.thread_node / "rollout",
        frozen_copy=snapshot.frozen_copy,
    )
    # 同一次读取核对不可变版本；不增加 stat、二次读取或每键预读。
    if len(result.data) != output.byte_count or hashlib.sha256(result.data).hexdigest() != output.sha256:
        raise ToolOutputChangedError("工具结果的不可变完整输出已变化，请核查原结果")
    return result.data.decode("utf-8"), output.byte_count


def read_program_evidence(
    view: HistoryReadView, session_id: str, request: HistoryEvidenceRequest, store: ToolOutputStore | None,
) -> HistoryEvidencePage:
    """只在当前授权视图定位父结果。分页与精确选读均沿同一个物理快照。"""
    parsed, session, thread, item_id = parse_thread_item_uri(request.item_uri, local_gateway_id=get_current_gateway_id())
    if parsed.gateway_authority is not None or (parsed.scope_id, session, thread) != (
        view.reader.workspace_id, session_id, view.thread_id,
    ):
        raise ValueError("编排结果 Item URI 与当前历史目标不一致")
    version = TranscriptHistoryVersionDTO(projection_epoch=view.projection_epoch, history_view_revision=view.revision)
    expected = request.expected_version
    if expected is not None and expected != version:
        raise StaleTurnCursorError(
            session_id=session_id, cursor_epoch=expected.projection_epoch, current_epoch=view.projection_epoch,
            cursor_history_view_revision=expected.history_view_revision, current_history_view_revision=view.revision,
        )
    located = view.find_item(item_id)
    if located is None:
        raise NotFoundError("父结果已不在当前 Thread 可见历史中")
    part, location = located
    snapshot = part.history.snapshot
    if location.semantic_kind != "tool_result":
        raise ValueError("编排明细需要工具结果 Item")
    item, = view.reader.read_canonical_items(snapshot, item_ids=[item_id], max_item_bytes=8 * 1024**2)
    if item.payload.get("name") != "run_code" or item.source_manifest and item.source_manifest.protection != "public":
        raise ValueError("所选 Item 不是公开的编排结果")
    item = view.reader.read_result_attempt(snapshot, part.history.chain, item)
    if item.source_manifest and item.source_manifest.protection != "public":
        raise ValueError("编排执行明细受保护")
    identity = sha256_jcs([request.item_uri, version.model_dump(), item.item_sequence])
    page = HistoryEvidencePage(input_id=identity, version=version, complete=False, scanned_candidates=1,
                               read_bytes=location.byte_length)
    artifact = item.payload.get("artifact")
    calls = artifact.get("calls") if isinstance(artifact, Mapping) else None
    if calls is None:
        return page.model_copy(update={"detail_state": "not_retained", "detail_reason": "该结果未保留编排明细"})
    if not isinstance(calls, Mapping) or type(calls.get("count")) is not int or not 0 <= calls["count"] <= 100:
        return page.model_copy(update={"detail_state": "expired", "detail_reason": "父结果的编排明细摘要已损坏"})
    offset = 0
    if request.cursor:
        prefix, _, suffix = request.cursor.rpartition(":")
        if prefix != identity or not suffix.isdecimal() or len(suffix) > 3 or not 0 < int(suffix) < calls["count"]:
            raise InvalidTurnCursorError("编排续点与父结果或当前历史版本不符")
        offset = int(suffix)
    root = snapshot.thread_node / "rollout"
    try:
        records = read_program_calls(root, calls)
        page.read_bytes += calls.get("byte_count", 0)
        if request.sequence is None:
            end = offset + request.limit
            rows = tuple({"status": subcall_state(row), **{key: row[key] for key in (
                "sequence", "operation_id", "tool_name", "target", "elapsed_ms", "unavailable", "ui"
            ) if key in row}} for row in records[offset:end])
            if end < len(records):
                page.next_cursor = f"{identity}:{end}"
        else:
            call = next((row for row in records if row["sequence"] == request.sequence), None)
            if call is None:
                raise NotFoundError("此编排没有指定序号的子操作")
            record = dict(call)
            if ref := call.get("result_ref"):
                output = HistoricalToolOutput.from_payload({"artifact": {"tool_output": ref}})
                if output.byte_count > 256 * 1024:
                    return page.model_copy(update={"detail_state": "limited", "detail_reason": "该项原输出超过取材预算"})
                if store is None:
                    raise RuntimeError("编排明细未装配工具输出读取入口")
                raw = store.read_historical(output, session_id=snapshot.session_id, rollout_root=root,
                                            frozen_copy=snapshot.frozen_copy).data
                if len(raw) != output.byte_count or hashlib.sha256(raw).hexdigest() != output.sha256:
                    raise ToolOutputChangedError("原子项工具输出已变化")
                page.read_bytes += len(raw)
                record["full_output"] = raw.decode("utf-8")
            rows = (record,)
    except (KeyError, TypeError):
        return page.model_copy(update={"detail_state": "expired", "detail_reason": "编排明细格式已损坏"})
    except (FileNotFoundError, ValueError) as error:
        return page.model_copy(update={"detail_state": "expired", "detail_reason":
                                "原工具制品已缺失" if isinstance(error, FileNotFoundError) else str(error)})
    if len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()) > 256 * 1024:
        return page.model_copy(update={"detail_state": "limited", "detail_reason": "明细超过取材预算"})
    page.detail_state = "available"
    page.program_calls = rows
    page.complete = page.next_cursor is None
    return page
