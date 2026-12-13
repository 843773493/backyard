"""测试执行准入、真实 Runner 装配和持久化状态观测。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from boxteam_plugin_sdk.request_context import get_current_request_id
from langchain_core.messages import HumanMessage

from app.container import AppContainer, build_app_container
from app.core.execution_identity import get_current_gateway_id
from app.core.identifier import create_prefixed_id
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    InternalExecutionIntent,
    TurnExecutionIdentity,
)
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.prompting.factory import PromptSection, internal_message_factory
from app.schemas.internal_v2.common import MessageRole
from app.schemas.internal_v2.message import MessageDTO
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.session_title_service import SessionTitleService
from tests.harness.python.run_context import TestRunContext
from tests.support.rollout.workspace import (
    prepare_rollout_workspace,
)
from tests.support.workspaces import install_test_workspace_config


@dataclass(frozen=True)
class RunnerCase:
    container: AppContainer
    workspace: Path

    @property
    def saver(self) -> RolloutCheckpointSaver:
        return self.container.checkpointer


@pytest.fixture
def runner_case(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> RunnerCase:
    workspace = prepare_rollout_workspace(request)
    install_test_workspace_config(
        workspace_root=workspace,
        config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    monkeypatch.setenv("WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("BOXTEAM_HOME", str(context.boxteam_home))
    container = build_app_container(project_root=Path.cwd(), workspace_root=workspace)
    monkeypatch.setattr(
        SessionTitleService,
        "maybe_auto_title_before_first_message",
        AsyncMock(),
    )
    container.job_service._execution_cancel_timeout_seconds = 0.02
    container.job_service._job_startup_timeout_seconds = 10
    container.job_service._job_idle_timeout_seconds = 10
    return RunnerCase(container, workspace)


async def _session(case: RunnerCase) -> tuple[str, str]:
    session = await case.container.session_service.create(
        SessionCreateRequest(title="Runner 取消")
    )
    return (
        session.session_id,
        case.container.session_service.path_resolver.main_thread_id(session.session_id),
    )


def _message(
    origin: str,
) -> tuple[str, str, dict[str, object], InternalExecutionIntent | None]:
    message_id = create_prefixed_id("msg")
    if origin == "user":
        return message_id, "真实准入输入", {}, None
    prepared = internal_message_factory.build(
        kind="generated_session_result",
        control="内部任务已完成",
        sections=(
            PromptSection("control_context", {"source": "runner_test"}),
            PromptSection("generated_session_result", "真实内部输入"),
        ),
        display_content="内部任务已完成。",
    )
    return (
        message_id,
        prepared.content,
        prepared.metadata,
        InternalExecutionIntent(
            message_id=message_id,
            execution_id=create_prefixed_id("exe"),
            admission_idempotency_key=create_prefixed_id("adm"),
        ),
    )


async def _start_job(case: RunnerCase, origin: str, session_id: str, thread_id: str):
    message_id, content, metadata, intent = _message(origin)
    binding = intent or case.container.job_service.reserve_user_execution_identity()
    created_at = datetime.now(UTC)
    if isinstance(binding, TurnExecutionIdentity):
        queued_message = MessageDTO(
                message_id=message_id, session_id=session_id, thread_id=thread_id,
                role=MessageRole.user, content=content, metadata=metadata,
                created_at=created_at, updated_at=created_at,
            )
        case.container.message_service.accept_user_message(
            queued_message,
            execution_identity=binding, queue_input=ExecutionQueueInput(
            execution_binding=binding, message_id=queued_message.message_id, agent_id="default",
            model_plan_id="default", queue_dispatch_policy="after_execution", gateway_id=get_current_gateway_id(),
            request_id=get_current_request_id(),
            created_at=queued_message.created_at.isoformat(),
        ),
        )
    dispatch = await case.container.job_service.start_job(
        session_id,
        content,
        thread_id=thread_id,
        message_id=message_id,
        message_created_at=created_at.isoformat(),
        message_metadata={**metadata, "boxteam_model_plan_id": "default"},
        execution_binding=binding,
    )
    return case.container.job_service._jobs[dispatch.job_id]


def _facts(
    case: RunnerCase, session_id: str, thread_id: str
) -> tuple[list[tuple], list[tuple], int]:
    root = case.saver._storage.storage.root(session_id, thread_id=thread_id)
    database_path = root / "index.sqlite"
    if not database_path.exists() and not database_path.is_symlink():
        return [], [], 0
    if database_path.is_symlink() or not database_path.is_file():
        raise RuntimeError(f"测试 rollout index 必须是普通文件：{database_path}")
    with sqlite3.connect(database_path) as connection:
        executions = connection.execute(
            "SELECT execution_id, execution_origin, turn_id, outcome FROM executions"
        ).fetchall()
        turns = connection.execute(
            "SELECT turn_id, status FROM turn_records"
        ).fetchall()
        commits = connection.execute("SELECT COUNT(*) FROM storage_commits").fetchone()[
            0
        ]
    return executions, turns, commits


def _admit(
    case: RunnerCase, session_id: str, thread_id: str, origin: str
) -> ExecutionAdmission:
    message_id, content, metadata, intent = _message(origin)
    binding = intent or TurnExecutionIdentity(
        job_id=create_prefixed_id("job"),
        turn_id=create_prefixed_id("turn"),
        admission_idempotency_key=create_prefixed_id("adm"),
    )
    job_id = (
        binding.job_id
        if isinstance(binding, TurnExecutionIdentity)
        else create_prefixed_id("job")
    )
    created_at = datetime.now(UTC)
    if isinstance(binding, TurnExecutionIdentity):
        queued_message = MessageDTO(
                message_id=message_id, session_id=session_id, thread_id=thread_id,
                role=MessageRole.user, content=content, metadata=metadata,
                created_at=created_at, updated_at=created_at,
            )
        case.container.message_service.accept_user_message(
            queued_message,
            execution_identity=binding, queue_input=ExecutionQueueInput(
            execution_binding=binding, message_id=queued_message.message_id, agent_id="default",
            model_plan_id="default", queue_dispatch_policy="after_execution", gateway_id=None, request_id=None,
            created_at=queued_message.created_at.isoformat(),
        ),
        )
    else:
        human = HumanMessage(
            id=message_id, content=content,
            response_metadata={
                "message_id": message_id, "created_at": created_at.isoformat(),
                "message_metadata": metadata,
            },
        )
        case.saver.admit_internal_execution(
            session_id, thread_id=thread_id, job_id=job_id, intent=binding, message=human,
            queue_input=ExecutionQueueInput(
                execution_binding=binding, message_id=message_id, agent_id="default",
                model_plan_id="default", queue_dispatch_policy="after_execution", gateway_id=None, request_id=None,
                created_at=created_at.isoformat(),
            ),
        )
    return case.saver.execution_admission_for_job(
        session_id, thread_id=thread_id, job_id=job_id
    )
