"""执行期限只在传输边界换算 UTC。各调用方保留自己的上限、单位与过期结果。"""

import math
import time
from dataclasses import dataclass

SEARCH_DEADLINE_HEADER = "X-Backyard-Name-Search-Deadline"
SEARCH_MAX_SECONDS = 15.0


def bounded_seconds(limit: float, deadline_at: float | None, *, utc_now: float) -> float:
    """不抬高不足一个协议单位的余额；过期后由调用方选择错误或部分结果。"""
    if not math.isfinite(limit) or deadline_at is not None and not math.isfinite(deadline_at):
        raise ValueError("执行期限必须为有限数值")
    return limit if deadline_at is None else min(limit, deadline_at - utc_now)


def child_deadline(now: float, seconds: float, parent: float | None = None) -> float:
    if not math.isfinite(seconds) or parent is not None and not math.isfinite(parent):
        raise ValueError("执行期限必须为有限数值")
    deadline = now + seconds
    return deadline if parent is None else min(deadline, parent)


@dataclass(frozen=True)
class SearchDeadline:
    monotonic_deadline: float

    @classmethod
    def create(cls, utc_deadline: float | None) -> "SearchDeadline":
        now = time.monotonic()
        seconds = bounded_seconds(SEARCH_MAX_SECONDS, utc_deadline, utc_now=time.time())
        budget = cls(now + seconds)
        budget.check()
        return budget

    def check(self) -> None:
        self.remaining()

    def remaining(self) -> float:
        remaining = self.monotonic_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("查询超过本次总执行期限，请重新查询")
        return remaining
