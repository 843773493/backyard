"""工具结果的历史身份与不可变完整输出读取，不执行或重放工具。"""

import hashlib
from collections.abc import Mapping

from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.tool_output_store import (
    HistoricalToolOutput,
    ToolOutputStore,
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
