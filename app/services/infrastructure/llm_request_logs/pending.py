"""一次工作区只安排一个写入者。积压与在途额度由同一进程的工作区共享。"""

from __future__ import annotations

import logging
from collections import Counter, deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Condition

from app.core.failures import report_failure

logger = logging.getLogger(__name__)
_MAX_RECORDS = 64
_MAX_BYTES = 32 * 1024**2
_changed = Condition()
_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="llm-diagnostics")


@dataclass(frozen=True, slots=True)
class LogCandidate:
    session_id: str
    thread_id: str
    purpose: str
    job_id: str
    logged_at: int
    model_call_ids: frozenset[str]
    message_ids: frozenset[str]
    retained_bytes: int
    encode: Callable[[int], bytes | None] | None
    request: Mapping[str, object] | None = None

    @property
    def group(self) -> tuple[str, str, str]:
        return self.session_id, self.thread_id, self.purpose


class PendingLogs:
    _records = 0
    _bytes = 0

    def __init__(self, publish: Callable[[LogCandidate], None]) -> None:
        self._publish = publish
        self._pending: deque[LogCandidate] = deque()
        self._active: LogCandidate | None = None
        self._running = False
        self._closed = False
        self._deleting: set[tuple[str, str | None]] = set()
        self.counts: Counter[str] = Counter()
        self._reported: Counter[str] = Counter()

    def _report_drops(self) -> None:
        # 只在写入者排空或显式收尾时汇报，避免慢日志出口阻塞提交方和其它工作区。
        with _changed:
            delta = self.counts - self._reported
            self._reported = self.counts.copy()
        for reason, count in delta.items():
            if reason != "failed":
                level = logging.INFO if reason == "merged" else logging.WARNING
                logger.log(level, "请求日志未发布: reason=%s count=%d", reason, count)

    @staticmethod
    def _release(candidate: LogCandidate) -> None:
        PendingLogs._records -= 1
        PendingLogs._bytes -= candidate.retained_bytes

    def _discard(self, selected: list[LogCandidate], reason: str) -> None:
        if not selected:
            return
        ids = {id(item) for item in selected}
        self._pending = deque(item for item in self._pending if id(item) not in ids)
        for item in selected:
            self._release(item)
        self.counts[reason] += len(selected)

    def retained_request(self, group: tuple[str, str, str]) -> Mapping[str, object] | None:
        """只借用同组仍在排队或写入的快照，不在队列之外保留历史。"""
        with _changed:
            for item in reversed(self._pending):
                if item.group == group:
                    return item.request
            return self._active.request if self._active is not None and self._active.group == group else None

    def submit(self, candidate: LogCandidate, limit: int) -> None:
        with _changed:
            session, thread, _ = candidate.group
            if self._closed or (session, None) in self._deleting or (session, thread) in self._deleting:
                self.counts["closed"] += 1
                return
            group = [item for item in self._pending if item.group == candidate.group]
            replaced = group[:max(0, len(group) + 1 - limit)]
            size = self._bytes + candidate.retained_bytes - sum(item.retained_bytes for item in replaced)
            if size > _MAX_BYTES or self._records - len(replaced) >= _MAX_RECORDS:
                self.counts["capacity"] += 1
                return
            if not self._running:
                _workers.submit(self._drain)
                self._running = True
            self._discard(replaced, "merged")
            self._pending.append(candidate)
            PendingLogs._records += 1
            PendingLogs._bytes += candidate.retained_bytes

    def _drain(self) -> None:
        while True:
            with _changed:
                if not self._pending:
                    self._running = False
                    _changed.notify_all()
                    break
                self._active = item = self._pending.popleft()
            try:
                self._publish(item)
            except Exception as error:  # noqa: BLE001 — 诊断失败不能终止后续组的写入。
                with _changed:
                    self.counts["failed"] += 1
                report_failure(error, detail=f"LLM 请求日志写入失败: error={type(error).__name__}",
                               diagnostic_logger=logger)
            finally:
                with _changed:
                    self._release(item)
                    self._active = None
                    del item
                    _changed.notify_all()

        self._report_drops()

    def discard_for_delete(self, session_id: str, thread_id: str | None = None) -> None:
        def matches(item: LogCandidate) -> bool:
            return item.session_id == session_id and (thread_id is None or item.thread_id == thread_id)

        with _changed:
            self._deleting.add((session_id, thread_id))
            self._discard([item for item in self._pending if matches(item)], "deleted")
            _changed.notify_all()
            _changed.wait_for(lambda: self._active is None or not matches(self._active))

    def flush(self, *, close: bool = False) -> None:
        with _changed:
            if close:
                self._closed = True
            _changed.wait_for(lambda: not self._running)
        self._report_drops()
