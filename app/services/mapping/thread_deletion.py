"""将 Thread 删除 owner 的持久回执转为公开结果。"""

from app.core.session_control_thread_catalog.deletion import (
    ThreadDeleteOutcome,
    ThreadDeleteTarget,
)
from app.schemas.internal_v2.session import ThreadDeleteResultDTO, ThreadDeleteTargetDTO


def thread_delete_result(
    session_id: str, receipt: ThreadDeleteOutcome, *,
    observed_thread_id: str | None = None, impact_tree: tuple[ThreadDeleteTarget, ...] = (),
) -> ThreadDeleteResultDTO:
    impact = []
    if len(impact_tree) > 1:
        impact = [
            ThreadDeleteTargetDTO(thread_id=node.thread_id, parent_thread_id=node.parent_thread_id, title=node.title)
            for node in impact_tree
        ]
    return ThreadDeleteResultDTO(
        session_id=session_id, thread_id=observed_thread_id or receipt.thread_id,
        operation_id=receipt.operation_id, state=receipt.state, receipt_revision=receipt.receipt_revision,
        committed_revision=receipt.committed_revision, error_code=receipt.error_code, error_detail=receipt.error_detail,
        impact_tree=impact,
    )
