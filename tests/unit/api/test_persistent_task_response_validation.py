"""持久任务管理的内部校验失败不能被请求错误出口吞掉。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from app.abstractions.state_conflict import ClientStateConflictError
from app.api import persistent_tasks
from app.api.deps import get_persistent_task_service, verify_local_token
from app.core.exceptions import NotFoundError
from app.core.resource_uri import thread_resource_uri
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.goal import GoalStatus, SessionGoalStateDTO
from app.schemas.internal_v2.persistent_task import (
    PersistentTaskCheckRequest,
    PersistentTaskCreateRequest,
    PersistentTaskRunDTO,
    RuntimeSourceActionDTO,
)
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.persistent_tasks.events import TaskObservation
from app.services.infrastructure.persistent_tasks.store import PersistentTaskStore
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from tests.unit.core.catalog_workspace_helper import build_catalog_workspace

REQUEST_ID = "req-task-response-validation"
BASE = "/api/v1/persistent-tasks"
RUN_PHASE_REASON = (
    "['phase']: Input should be 'pending', 'checking', 'delivering', 'delivered', "
    "'checked', 'failed', 'suppressed' or 'skipped' (literal_error)"
)
RUN_DECISION_REASON = (
    "['decision']: Input should be 'wait', 'proceed', 'complete' or 'needs_attention' (literal_error)"
)
NATIVE_PATHS = [
    "/private/task-api-sentinel",
    r"C:\private\task-api-sentinel",
    r"\\target\private\task-api-sentinel",
]


def _configuration(workspace_id: str) -> dict[str, object]:
    return {
        "name": "校验测试",
        "trigger": {"type_id": "builtin.manual", "version": "1"},
        "condition": {"type_id": "builtin.always", "version": "1"},
        "context": {"type_id": "builtin.literal", "version": "1", "content": ""},
        "action": {
            "type_id": "builtin.session_generation",
            "version": "1",
            "generation": {
                "generator_type": {"type_id": "builtin.agent_prompt", "version": "1"},
                "config": {"prompt": "执行测试任务"},
                "placement": {"kind": "workspace", "workspace_id": workspace_id},
                "context_source": {"kind": "fresh"},
                "session_strategy": {"mode": "new_per_run"},
            },
        },
    }


CONFIGURATION = _configuration("workspace-validation")
ASYNC_CASES = [
    pytest.param(
        "POST",
        "",
        {"idempotency_key": "create", "configuration": CONFIGURATION},
        "create",
        id="create",
    ),
    pytest.param(
        "PUT",
        "/task",
        {"expected_revision": 1, "configuration": CONFIGURATION},
        "update",
        id="update",
    ),
    pytest.param(
        "POST",
        "/task/control",
        {"expected_revision": 1, "action": "pause"},
        "control",
        id="control",
    ),
    pytest.param(
        "POST",
        "/task/checks",
        {"idempotency_key": "check", "expected_revision": 1},
        "check",
        id="check",
    ),
    pytest.param(
        "POST",
        "/task/notifications",
        {"idempotency_key": "notify", "payload": {}},
        "check",
        id="notify",
    ),
    pytest.param("GET", "/task/runs/run", None, "inspect", id="inspect"),
    pytest.param(
        "POST",
        "/imports/session-generators",
        {
            "task_id": "old-generator",
            "source_hash": "a" * 64,
            "configuration": CONFIGURATION,
            "revision": 1,
            "lifecycle": "active",
            "created_at": "2026-10-31T00:00:00Z",
            "updated_at": "2026-10-31T00:00:00Z",
            "workspace_ids": {},
            "runs": [],
        },
        "import",
        id="import",
    ),
]
CASES = [*ASYNC_CASES, pytest.param("GET", "/task/runs", None, "runs", id="runs")]


@dataclass
class TaskBoundaryService:
    error: Exception = field(default_factory=lambda: ValueError("持久任务输入无效"))
    calls: list[str] = field(default_factory=list)
    runtime: object = field(default_factory=object)

    def _fail(self, operation: str) -> NoReturn:
        self.calls.append(operation)
        raise self.error

    def snapshot(self, session_id: str | None = None) -> NoReturn:
        self._fail("snapshot")

    async def create(self, request: object) -> NoReturn:
        self._fail("create")

    async def update(self, task_id: str, request: object) -> NoReturn:
        self._fail("update")

    async def control(self, task_id: str, request: object) -> NoReturn:
        self._fail("control")

    async def check(self, task_id: str, request: object) -> NoReturn:
        self._fail("check")

    def runs(self, task_id: str, *, before: str | None = None, limit: int = 50) -> NoReturn:
        self._fail("runs")

    async def inspect_run(self, task_id: str, run_id: str) -> NoReturn:
        self._fail("inspect")


@pytest.fixture
def boundary_client(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, TaskBoundaryService]]:
    from app.main import app as workspace_app

    service = TaskBoundaryService()
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(persistent_tasks.router, prefix="/api/v1")
    for error_type in (HTTPException, RequestValidationError):
        application.add_exception_handler(
            error_type, workspace_app.exception_handlers[error_type]
        )
    application.dependency_overrides[verify_local_token] = lambda: "local"
    application.dependency_overrides[get_persistent_task_service] = lambda: service

    async def fail_import(runtime: object, request: object) -> NoReturn:
        service._fail("import")

    monkeypatch.setattr(persistent_tasks, "import_generator", fail_import)
    with TestClient(
        application, raise_server_exceptions=False, headers={"X-Request-ID": REQUEST_ID}
    ) as client:
        yield client, service


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), CASES)
@pytest.mark.parametrize("native", NATIVE_PATHS)
@pytest.mark.parametrize("error_type", [ValidationError, PydanticSerializationError])
def test_internal_validation_remains_a_server_failure(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    method: str,
    suffix: str,
    payload: dict[str, object] | None,
    operation: str,
    native: str,
    error_type: type[ValidationError | PydanticSerializationError],
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, service = boundary_client
    with pytest.raises(error_type) as captured:
        if error_type is PydanticSerializationError:
            RuntimeSourceActionDTO(
                type_id="builtin.runtime_source", version="1", delivery_mode="context_only",
                target_uri=thread_resource_uri(
                    "22222222-2222-4222-8222-222222222222",
                    "ses_019b9dffc29a779e8564d196f78bb0a6",
                    "thr_01a100c4a1897a2d8d40b568d23fcbe6",
                ),
            ).model_copy(update={"target_uri": native}).model_dump_json()
        else:
            PersistentTaskRunDTO.model_validate(
                {
                    "run_id": "run",
                    "task_id": "task",
                    "task_revision": 1,
                    "definition_revision": 1,
                    "trigger_key": "trigger",
                    "check_only": False,
                    "phase": native,
                    "created_at": "2026-10-31T00:00:00Z",
                    "updated_at": "2026-10-31T00:00:00Z",
                }
            )
    service.error = captured.value
    response = client.request(method, BASE + suffix, json=payload)
    assert response.status_code == 500, response.text
    reason = RUN_PHASE_REASON
    if error_type is PydanticSerializationError:
        uri_reason = "URI 不得包含反斜杠" if "\\" in native else "URI 只接受 boxteam:// scheme"
        reason = (
            "Error serializing to JSON: PydanticSerializationError: Error calling "
            f"function `_require_thread_uri`: ResourceUriGrammarError: {uri_reason}"
        )
    message = f"请求处理失败: stage=http_request, error={error_type.__name__}, reason={reason}"
    assert response.json() == {
        "code": 500,
        "message": message,
        "data": None,
        "request_id": REQUEST_ID,
    }
    assert response.headers["X-Request-ID"] == REQUEST_ID
    assert (
        "task-api-sentinel" not in response.text and "input_value" not in response.text
    )
    assert service.calls == [operation]
    diagnostics = [record.getMessage() for record in caplog.records if record.name == "app.core.failures"]
    assert len(diagnostics) == 1
    assert diagnostics[0].startswith(f"{message}\n{error_type.__name__}: {reason}\n")
    assert "task-api-sentinel" not in diagnostics[0]


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), CASES)
@pytest.mark.parametrize(
    ("error", "status"),
    [(ValueError("请求被拒绝"), 400), (KeyError("请求被拒绝"), 404)],
)
def test_business_input_and_lookup_rejection_keep_existing_contract(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    method: str,
    suffix: str,
    payload: dict[str, object] | None,
    operation: str,
    error: Exception,
    status: int,
) -> None:
    client, service = boundary_client
    service.error = error
    response = client.request(method, BASE + suffix, json=payload)
    assert response.status_code == status, response.text
    assert response.json() == {"detail": "请求被拒绝", "request_id": REQUEST_ID}
    assert response.headers["X-Request-ID"] == REQUEST_ID and service.calls == [
        operation
    ]


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), ASYNC_CASES)
@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (ClientStateConflictError("任务状态冲突"), 409, "任务状态冲突"),
        (NotFoundError(), 404, "resource not found"),
    ],
)
def test_named_async_business_rejection_keeps_existing_contract(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    method: str,
    suffix: str,
    payload: dict[str, object] | None,
    operation: str,
    error: Exception,
    status: int,
    detail: str,
) -> None:
    client, service = boundary_client
    service.error = error
    response = client.request(method, BASE + suffix, json=payload)
    assert response.status_code == status, response.text
    assert response.json() == {"detail": detail, "request_id": REQUEST_ID}
    assert response.headers["X-Request-ID"] == REQUEST_ID and service.calls == [
        operation
    ]


@pytest.mark.parametrize(
    ("suffix", "payload"),
    [
        ("", {"idempotency_key": "", "configuration": CONFIGURATION}),
        ("/task/control", {"expected_revision": 0, "action": "pause"}),
        ("/task/notifications", {"idempotency_key": "notify", "payload": []}),
        ("/imports/session-generators", {}),
    ],
)
def test_request_validation_precedes_service_access(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    suffix: str,
    payload: dict[str, object],
) -> None:
    client, service = boundary_client
    response = client.post(BASE + suffix, json=payload)
    assert response.status_code == 422, response.text
    assert (
        response.json()["request_id"] == response.headers["X-Request-ID"] == REQUEST_ID
    )
    assert service.calls == []


async def test_run_history_accepts_published_goal_and_rejects_retired_goal(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    empty_workspace_scope: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, service = boundary_client
    workspace_id, workspace_root = empty_workspace_scope
    with build_catalog_workspace(workspace_root.parent, workspace_id=workspace_id) as workspace, WorkspaceStateStore(
        workspace_root=workspace_root,
    ) as state:
        session_id = await workspace.create_session("Goal 历史")
        store = PersistentTaskStore(state, workspace_id=workspace_id, paths=workspace.resolver)
        now = datetime(2026, 10, 31, tzinfo=UTC)
        goal = SessionGoalStateDTO(
            goal_id="goal_history", session_id=session_id, thread_id=workspace.resolver.main_thread_id(session_id),
            objective="验证 Goal 运行历史入口", status=GoalStatus.active, created_at=now, updated_at=now,
        )
        store.goal_write(goal)
        monkeypatch.setattr(service, "runs", store.run_page)
        path = f"{BASE}/{goal.goal_id}/runs"
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"items": [], "next_before": None}

        store.goal_clear(session_id)
        assert client.get(path).status_code == 404


@pytest.fixture
def stored_run(
    boundary_client: tuple[TestClient, TaskBoundaryService],
    empty_workspace_scope: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, WorkspaceStateStore, PersistentTaskRunDTO]]:
    client, service = boundary_client
    workspace_id, workspace_root = empty_workspace_scope
    with WorkspaceStateStore(workspace_root=workspace_root) as state:
        store = PersistentTaskStore(state, workspace_id=workspace_id)
        now = datetime(2026, 10, 31, tzinfo=UTC)
        task = store.create(
            PersistentTaskCreateRequest.model_validate(
                {
                    "idempotency_key": "create",
                    "configuration": _configuration(workspace_id),
                }
            ),
            now,
        )
        original = store.trigger(
            task.task_id,
            PersistentTaskCheckRequest(idempotency_key="check", expected_revision=1),
            now,
            request_id=REQUEST_ID,
        )
        monkeypatch.setattr(service, "runs", store.run_page)
        yield client, state, original


@pytest.mark.parametrize("native", NATIVE_PATHS)
def test_real_store_validation_preserves_run_and_recovers_after_repair(
    stored_run: tuple[TestClient, WorkspaceStateStore, PersistentTaskRunDTO],
    native: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, state, original = stored_run
    with closing(state.connection()) as connection:
        connection.execute(
            "UPDATE persistent_task_runs SET decision_json = ? WHERE run_id = ?",
            (
                json.dumps(
                    {"decision": native, "reason": "损坏的内部结果", "result": {}}
                ),
                original.run_id,
            ),
        )
        before = tuple(
            connection.execute(
                "SELECT * FROM persistent_task_runs WHERE run_id = ?",
                (original.run_id,),
            ).fetchone()
        )
        task_before = tuple(
            connection.execute(
                "SELECT * FROM persistent_tasks WHERE task_id = ?", (original.task_id,)
            ).fetchone()
        )
    response = client.get(BASE + f"/{original.task_id}/runs")
    assert response.status_code == 500, response.text
    message = f"请求处理失败: stage=http_request, error=ValidationError, reason={RUN_DECISION_REASON}"
    assert response.json()["message"] == message
    assert (
        response.json()["request_id"] == response.headers["X-Request-ID"] == REQUEST_ID
    )
    assert "task-api-sentinel" not in response.text
    diagnostics = [record.getMessage() for record in caplog.records if record.name == "app.core.failures"]
    assert len(diagnostics) == 1
    assert diagnostics[0].startswith(f"{message}\nValidationError: {RUN_DECISION_REASON}\n")
    assert "in _run_summary" in diagnostics[0]
    assert "task-api-sentinel" not in diagnostics[0]
    with closing(state.connection()) as connection:
        assert (
            tuple(
                connection.execute(
                    "SELECT * FROM persistent_task_runs WHERE run_id = ?",
                    (original.run_id,),
                ).fetchone()
            )
            == before
        )
        assert (
            tuple(
                connection.execute(
                    "SELECT * FROM persistent_tasks WHERE task_id = ?",
                    (original.task_id,),
                ).fetchone()
            )
            == task_before
        )
        connection.execute(
            "UPDATE persistent_task_runs SET decision_json = NULL WHERE run_id = ?",
            (original.run_id,),
        )
    repaired = client.get(BASE + f"/{original.task_id}/runs")
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["data"]["next_before"] is None
    repaired_run, = repaired.json()["data"]["items"]
    assert repaired_run.pop("run_sequence") > 0
    assert repaired_run == original.model_dump(mode="json", exclude={
        "task_revision", "trigger_key", "request_id", "trigger_payload",
    })
    assert (
        repaired.json()["request_id"] == repaired.headers["X-Request-ID"] == REQUEST_ID
    )


def test_run_pages_are_bounded_and_stable_while_new_runs_arrive(stored_run):
    client, state, original = stored_run
    with closing(state.connection()) as connection, connection:
        # 相同时间戳下仍按接受序号分页；大正文不进入摘要响应。
        for index in range(120):
            connection.execute(
                "INSERT INTO persistent_task_runs "
                "(run_id,task_id,task_revision,definition_revision,trigger_key,trigger_hash,check_only,phase,"
                "created_at,updated_at,trigger_type,decision_json) "
                "SELECT ?,task_id,task_revision,definition_revision,?,trigger_hash,check_only,'delivered',"
                "created_at,updated_at,trigger_type,? FROM persistent_task_runs WHERE run_id=?",
                (f"page-{index}", f"page-{index}", json.dumps({"decision": "complete", "reason": "完成", "result": {"text": "x" * 8192}}), original.run_id),
            )
    path = BASE + f"/{original.task_id}/runs"
    response = client.get(path)
    assert response.status_code == 200, response.text
    page = response.json()["data"]
    assert [run["run_id"] for run in page["items"]] == [f"page-{index}" for index in range(70, 120)]
    assert "result" not in page["items"][0]["decision"] and "trigger_payload" not in page["items"][0]
    with closing(state.connection()) as connection, connection:
        connection.execute(
            "INSERT INTO persistent_task_runs "
            "(run_id,task_id,task_revision,definition_revision,trigger_key,trigger_hash,check_only,phase,created_at,updated_at,trigger_type) "
            "SELECT 'new-run',task_id,task_revision,definition_revision,'new-run',trigger_hash,check_only,phase,created_at,updated_at,trigger_type "
            "FROM persistent_task_runs WHERE run_id=?", (original.run_id,),
        )
    second = client.get(path, params={"before": page["next_before"]}).json()["data"]
    assert [run["run_id"] for run in second["items"]] == [f"page-{index}" for index in range(20, 70)]
    last = client.get(path, params={"before": second["next_before"]}).json()["data"]
    assert [run["run_id"] for run in last["items"]] == [original.run_id, *[f"page-{index}" for index in range(20)]]
    assert last["next_before"] is None
    assert client.get(path, params={"before": "unknown-run"}).status_code == 400
    assert client.get(path, params={"limit": 101}).status_code == 422


def test_scoped_task_goal_missing_session_is_explicit_and_stream_stops(boundary_client):
    client, service = boundary_client
    service.error = KeyError("会话不存在")
    service.runtime = SimpleNamespace(events=TaskObservation(EventChannelService(), "workspace-validation"))
    response = client.get(BASE, params={"session_id": "missing-session"})
    assert response.status_code == 404
    assert response.json() == {"detail": "会话不存在", "request_id": REQUEST_ID}
    with client.stream("GET", BASE + "/events?session_id=missing-session") as stream:
        assert stream.status_code == 200
        lines = list(stream.iter_lines())
    assert json.loads(lines[0])["event"] == "error"
    assert json.loads(lines[0])["data"] == {"message": "会话不存在"}
    assert service.calls == ["snapshot", "snapshot"]
