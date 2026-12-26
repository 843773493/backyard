"""模型测试按操作归组，保留重试次数，不从成功的上游请求推断测试结果。"""
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.services.infrastructure.provider_usage.history import model_test_history
from app.services.infrastructure.provider_usage.models import UsageAttempt
from app.services.infrastructure.provider_usage.store import UsageStore


def test_retry_and_retained_tail_after_reopen(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    rows = [UsageAttempt(
        provider_id="primary", provider_source="workspace", model="upstream", model_id="default",
        purpose="model_test", attempt_id=str(index), operation_id=f"test-{min(index, 6)}",
        started_at=(now - timedelta(seconds=8-index)).isoformat(), status="succeeded",
        retry=index in (5, 7), test_status="failed" if index == 7 else "passed", test_elapsed_ms=200,
    ) for index in range(1, 8)]
    store = UsageStore(tmp_path, "workspace-a", "gateway")
    try:
        store.commit(rows)
    finally:
        store.close()
    reopened = UsageStore(tmp_path, "workspace-a", "gateway")
    try:
        attempts = reopened.model_tests(provider_id="primary", model_id="default")
        summaries = model_test_history(attempts).items
        assert [row.operation_id for row in summaries] == [f"test-{i}" for i in range(6, 1, -1)]
        latest, partial = summaries[:2]
        assert latest.attempts == 2 and latest.status == "failed" and not latest.incomplete
        assert latest.started_at == rows[-2].started_at and partial.incomplete
        assert not reopened.model_tests(provider_id="other", model_id="default")
        assert not reopened.model_tests(provider_id="primary", model_id="other")
        assert sum(group["metrics"]["succeeded"] for group in reopened.page()["groups"]) == 7
    finally:
        reopened.close()
