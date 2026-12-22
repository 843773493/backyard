"""工作区发现查询共用端到端期限；单页调度预算仍由各正文／名称 owner 管理。"""

import math
import time
from dataclasses import dataclass

SEARCH_DEADLINE_HEADER = "X-Backyard-Name-Search-Deadline"
SEARCH_MAX_SECONDS = 15.0


@dataclass(frozen=True)
class SearchDeadline:
    monotonic_deadline: float

    @classmethod
    def create(cls, utc_deadline: float | None) -> "SearchDeadline":
        now = time.monotonic()
        deadline = now + SEARCH_MAX_SECONDS
        if utc_deadline is not None:
            if not math.isfinite(utc_deadline):
                raise ValueError("查询执行期限必须为有限 UTC 时间戳")
            deadline = min(deadline, now + utc_deadline - time.time())
        budget = cls(deadline)
        budget.check()
        return budget

    def check(self) -> None:
        if time.monotonic() >= self.monotonic_deadline:
            raise TimeoutError("查询超过本次总执行期限，请重新查询")

    def remaining(self) -> float:
        self.check()
        return self.monotonic_deadline - time.monotonic()
