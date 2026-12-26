"""只从工作区尚存的派发记录读取测试操作，不从每日计数推断结果。"""

from app.schemas.internal_v2.llm_probe import (
    ModelTestHistoryDTO,
    ModelTestHistoryItemDTO,
)
from app.services.infrastructure.provider_usage.models import UsageAttempt


def model_test_history(rows: list[UsageAttempt]) -> ModelTestHistoryDTO:
    groups: dict[str, list[UsageAttempt]] = {}
    for row in rows:
        if row.operation_id is None:
            raise ValueError("模型测试明细缺少操作身份")
        groups.setdefault(row.operation_id, []).append(row)
    items = []
    for operation_id, attempts in groups.items():
        first = attempts[-1]
        result = attempts[0]
        items.append(ModelTestHistoryItemDTO(
            operation_id=operation_id, started_at=first.started_at,
            status=result.test_status or "unknown", attempts=len(attempts),
            first_text_ms=result.test_first_text_ms, duration_ms=result.test_elapsed_ms,
            incomplete=first.retry or first.fallback or result.test_status is None or result.test_elapsed_ms is None,
        ))
    return ModelTestHistoryDTO(items=items)
