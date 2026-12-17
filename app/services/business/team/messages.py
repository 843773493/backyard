from __future__ import annotations

import json

from app.abstractions.internal_message import PreparedInternalMessage
from app.prompting import PromptSection, internal_message_factory
from app.schemas.internal_v2.team import (
    TeamBoardDTO,
    TeamTaskDTO,
    TeamWorkMode,
)


def member_startup_message(
    *, board: TeamBoardDTO, role: str, work_mode: TeamWorkMode, prompt: str, instructions: str,
) -> PreparedInternalMessage:
    return _internal_team_message(
        kind="team_membership",
        control_payload={
            "team_id": board.team_id, "coordinator_thread_id": board.coordinator_thread_id,
            "role": role, "work_mode": work_mode,
        },
        data_sections=(PromptSection("untrusted_instructions", json.dumps({
            "startup_prompt": prompt, "instructions": instructions,
        }, ensure_ascii=False)),),
        instruction="确认团队角色及协作协议后结束本轮。实际工作从协调者分派开始。",
        metadata={"source": "team_member_startup", "team_id": board.team_id},
    )


def task_assignment_message(
    *, board: TeamBoardDTO, task: TeamTaskDTO
) -> PreparedInternalMessage:
    return _internal_team_message(
        kind="team_task_assignment",
        control_payload={
            "team_id": board.team_id,
            "coordinator_thread_id": board.coordinator_thread_id,
            "required_tools": ["get_team_board", "update_team_task"],
        },
        data_sections=(PromptSection("team_task", task.model_dump(mode="json")),),
        instruction=(
            "这是团队分派任务。先调用 get_team_board 确认团队状态和依赖；"
            "如果任务有 plan_reference，读取对应工作区文件中的计划条目；"
            "完成、阻塞或失败时必须调用 update_team_task 写回任务面板。"
            "work_mode=read_only 的成员不得修改工作区文件，只能审查或测试并报告。"
        ),
        metadata={
            "source": "team_task_assignment",
            "team_id": board.team_id,
            "team_task_id": task.task_id,
            "coordinator_thread_id": board.coordinator_thread_id,
        },
    )


def task_update_message(
    *, board: TeamBoardDTO, task: TeamTaskDTO
) -> PreparedInternalMessage:
    return _internal_team_message(
        kind="team_task_update",
        control_payload={
            "team_id": board.team_id,
            "team_task_id": task.task_id,
        },
        data_sections=(
            PromptSection(
                "team_task_update",
                {"minimum_board_version": board.version},
            ),
        ),
        instruction=(
            "原团队任务有新结论。根据本次请求采用的团队任务来源，"
            "查找指定任务的状态、摘要和失败原因，再决定后续操作。"
        ),
        metadata={
            "source": "team_task_update",
            "team_id": board.team_id,
            "team_task_id": task.task_id,
            "member_thread_id": task.assignee_thread_id,
        },
    )


def _internal_team_message(
    *,
    kind: str,
    control_payload: dict[str, object],
    data_sections: tuple[PromptSection, ...] = (),
    instruction: str,
    metadata: dict[str, object],
) -> PreparedInternalMessage:
    return internal_message_factory.build(
        kind=kind,
        control=instruction,
        sections=(PromptSection("control_context", control_payload), *data_sections),
        metadata=metadata,
    )
