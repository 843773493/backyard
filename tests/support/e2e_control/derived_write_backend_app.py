"""工具结果已分配序号、尚未获得 SQLite 写锁时观察原写入。"""

# 先装配测试时钟和回放入口。
from app.core.phase_observer import observe_phase_sync
from app.services.orchestration.execution_step import runner
from app.services.orchestration.execution_step.stream_bindings import CanonicalItemSink
from tests.support.e2e_control.backend_app import app


class ObservedWrites(CanonicalItemSink):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        append = self._append_items

        def observed(session_id, items, **options):
            for item in items:
                if item.semantic_kind == "tool_result" and item.tool_call_id and item.status == "completed":
                    observe_phase_sync(item.tool_call_id, "test.tool_result.allocated", details={
                        "session_id": session_id, "item_id": item.item_id, "sequence": item.item_sequence,
                    })
            return append(session_id, items, **options)

        self._append_items = observed


runner.CanonicalItemSink = ObservedWrites
__all__ = ["app"]
