"""持久任务在既有 SQLite 约束下的存储取值。

WorkspaceStateStore 的 ``persistent_tasks.application_type`` 与 rollout 的
``turn_acceptances.task_trigger`` 仍以历史取值建表；一次性改名不值得重写
每个工作区与 Thread 的库。读写边界统一收口到这里：写入沿用旧值，读取
投影一律归一化为 ``persistent_task``。
"""

from __future__ import annotations

from typing import Final

STORED_TASK_APPLICATION_TYPE: Final = "automation"
STORED_TASK_TRIGGER: Final = "automation"
TASK_APPLICATION_TYPE: Final = "persistent_task"


def normalize_task_trigger(trigger: str | None) -> str | None:
    """把历史 task_trigger 存储值投影为持久任务语义。"""
    return TASK_APPLICATION_TYPE if trigger == STORED_TASK_TRIGGER else trigger
