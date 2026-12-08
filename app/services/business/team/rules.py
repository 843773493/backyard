from __future__ import annotations

import re

from app.schemas.internal_v2.team import (
    TeamBoardDTO,
    TeamMemberDTO,
    TeamTaskDTO,
    TeamTaskStatus,
    TeamTaskSummaryDTO,
)

TASK_TRANSITIONS: dict[TeamTaskStatus, frozenset[TeamTaskStatus]] = {
    "queued": frozenset({"in_progress", "failed", "cancelled"}),
    "in_progress": frozenset({"blocked", "completed", "failed", "cancelled"}),
    "blocked": frozenset({"in_progress", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}
# 任务产生结论的状态：落到这些状态即要求填写 summary，并通知协调者。
# 两处判定（结论必填、协调者通知）共用同一闭集，故只在此定义一次。
RESOLUTION_STATUSES = frozenset({"blocked", "completed", "failed"})


def task_can_be_cancelled(task: TeamTaskDTO | TeamTaskSummaryDTO) -> bool:
    # error 只记录待恢复的派发失败，成员汇报失败通过 summary 结算。
    return "cancelled" in TASK_TRANSITIONS[task.status] or (task.status == "failed" and task.error is not None)


def find_member(
    board: TeamBoardDTO,
    thread_id: str,
    *,
    required: bool = True,
) -> TeamMemberDTO | None:
    for member in board.members:
        if member.thread_id == thread_id and member.status != "cancelled":
            return member
    if required:
        raise PermissionError(f"Thread 不是团队成员: {thread_id}")
    return None


def require_active_member(board: TeamBoardDTO, thread_id: str) -> TeamMemberDTO:
    member = find_member(board, thread_id)
    if member is None or member.status != "active":
        raise PermissionError(
            f"团队成员尚未激活: team_id={board.team_id} thread_id={thread_id}"
        )
    return member


def require_coordinator(board: TeamBoardDTO, thread_id: str) -> None:
    require_active_member(board, thread_id)
    if board.coordinator_thread_id != thread_id:
        raise PermissionError("只有团队协调者可以执行此操作")


def find_task(board: TeamBoardDTO, task_id: str) -> TeamTaskDTO:
    for task in board.tasks:
        if task.task_id == task_id:
            return task
    raise ValueError(f"团队任务不存在: {task_id}")


def required_text(value: str, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} 不能为空")
    return normalized


def normalize_plan_reference(value: str) -> str:
    reference = value.strip().removeprefix("./")
    path, separator, location = reference.partition("#")
    if (any(part in {"", ".", ".."} for part in path.split("/"))
            or re.search(r"[\\:\x00-\x1f]", path)
            or len(reference) > 1024):
        raise ValueError("plan_reference 必须是工作区相对文件路径")
    if separator:
        lines = re.fullmatch(r"L([1-9][0-9]{0,8})(?:-L([1-9][0-9]{0,8}))?", location)
        if lines is None or (lines[2] is not None and int(lines[2]) < int(lines[1])):
            raise ValueError("计划条目行号必须使用 #L42 或按顺序书写的 #L42-L48")
    return reference
