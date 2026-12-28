"""真实双 AppContainer 的请求、compiler 身份与逆序 lifespan 排空。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from app import main
from app.container import AppContainer
from app.core.job_event_bus import EventType
from app.core.mounted_workspaces import MountedWorkspace
from app.core.path_utils import (
    workspace_context,
)
from app.runtime.model_stream import ModelStreamTransportController
from app.schemas.internal_v2.common import JobStatus
from app.schemas.internal_v2.goal import GoalStatus
from app.services.business.job.service import JobState
from app.services.infrastructure.config import ConfigRestartRequiredError
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.message_stream_store import MessageStreamNotFoundError
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from app.testing.model_stream import (
    load_model_stream_config,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.processes.gateway import LOCAL_TOKEN_HEADERS
from tests.support.resource_owners.workspace_lifespan import (
    MountedCase,
    _plan_model_call,
    assert_closed,
)
from tests.support.resource_owners.workspace_lifespan import (
    maintenance_case as maintenance_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.resource_owners.workspace_lifespan import (
    mounted_case as mounted_case,  # noqa: PLC0414 - pytest fixture
)
from tests.support.rollout.execution import (
    RunnerCase,
    _session,
    _start_job,
)


@pytest.mark.asyncio
async def test_cold_mount_reports_invalid_business_directory(
    mounted_case: MountedCase, caplog: pytest.LogCaptureFixture,
) -> None:
    first, second = mounted_case.roots.values()
    metadata = second / ".bkyd"
    original = second / ".backyard-original"
    metadata.rename(original)
    try:
        metadata.write_bytes(b"preserve")
        with pytest.raises(NotADirectoryError, match="工作区运行时目录不是目录"):
            async with main.lifespan(main.app):
                pytest.fail("业务目录错误时不能开始接收请求")
        assert str(metadata) in caplog.text
        assert not mounted_case.containers
        assert (first / ".bkyd").is_dir()
        assert metadata.read_bytes() == b"preserve"
    finally:
        metadata.unlink(missing_ok=True)
        original.rename(metadata)


@pytest.mark.asyncio
@pytest.mark.usefixtures("maintenance_case")
async def test_real_double_mount_requests_compilation_and_reverse_cleanup(
    mounted_case: MountedCase, inprocess_model_replay,
):
    case = mounted_case
    replay, controller = inprocess_model_replay
    planned = {}
    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        registry = main.app.state.workspace_container_registry
        assert registry is not None
        containers = [registry.get(identity) for identity in case.roots]
        assert len({id(container) for container in containers}) == 2
        for container in containers:
            assert container.config_service.publication_lock is container.mcp_catalog_owner.publication_lock
        assert containers[0].config_service.publication_lock is not containers[1].config_service.publication_lock
        for field_name in ("job_service", "message_service", "checkpointer", "agent_execution_service", "resource_platform", "mcp_catalog_owner", "workspace_activity_service"):
            assert len({id(getattr(container, field_name)) for container in containers}) == 2
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test") as client:
            healths = await asyncio.gather(*(client.get(f"/api/v1/workspaces/{identity}/health") for identity in case.roots))
            assert [response.json()["workspace_id"] for response in healths] == list(case.roots)
            assert all(response.status_code == 200 and "workspace_root" not in response.json() for response in healths)
            assert (await client.get("/api/v1/health")).status_code == 400
            assert (await client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": "not-a-uuid"})).status_code == 400
        async def run(container):
            with workspace_context(
                container.workspace_id,
                container.workspace_root,
                session_catalog=container.session_catalog,
            ):
                runner = RunnerCase(container, container.workspace_root)
                session_id, thread_id = await _session(runner)
                planned[session_id, thread_id] = _plan_model_call(replay, container, session_id, thread_id)
                job = await _start_job(runner, "user", session_id, thread_id)
                # TODO: 双挂载冷执行实测 10.8/11.2 秒（mounted-model-stream-core-001）；
                # 性能另行优化。这里给真实 SDK 留有界预算，隔离和完成状态仍逐项验证。
                await asyncio.wait_for(asyncio.shield(job.task), 30)
                assert job.status == JobStatus.completed, job.error_message
                return session_id, thread_id
        pairs = await asyncio.gather(*(run(container) for container in containers))
        assert controller.transport.call_count == len(containers)
        assert list(controller.transport.hit_counts.values()) == [1] * len(containers)
        for owner, call_id in planned.items():
            capture = json.loads((replay.artifacts / (call_id + ".json")).read_text(encoding="utf-8"))
            assert capture["identity"] == {"session_id": owner[0], "thread_id": owner[1], "model_call_id": call_id}
            assert capture["request"]["stream"] is True and capture["request"]["messages"]
        assert {(identity, root, *pair) for (identity, root), pair in zip(case.roots.items(), pairs, strict=True)} == set(case.compiled)
        mounted_sessions = [
            await container.session_service.get(pair[0])
            for container, pair in zip(containers, pairs, strict=True)
        ]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://workspace.test",
        ) as client:
            for container, session in zip(containers, mounted_sessions, strict=True):
                assert session.workspace_id == container.workspace_id
                resource = {
                    "resource_identity": str(session.resource_identity),
                    "uri": session.uri,
                    "scope": session.scope,
                    "view": "messages",
                    "include": ["visible_text"],
                }
                response = await client.post(
                    f"/api/v1/workspaces/{container.workspace_id}/context/read",
                    json=resource,
                )
                assert response.status_code == 200, response.text
                result = response.json()["data"]
                echoed_fields = ("resource_identity", "uri", "scope", "view")
                assert {key: result[key] for key in echoed_fields} == {
                    key: resource[key] for key in echoed_fields
                }
                assert result["items"]
                assert all(item["kind"] == "message" for item in result["items"])
                assert all(
                    (item["resource_identity"], item["uri"], item["scope"])
                    == (resource["resource_identity"], resource["uri"], resource["scope"])
                    for item in result["items"]
                )
                other_container = next(
                    other for other in containers
                    if other.workspace_id != container.workspace_id
                )
                message_text = "\n".join(
                    item["text"] or "" for item in result["items"]
                )
                assert f"工作区 {container.workspace_id} 的真实编译图" in message_text
                assert f"工作区 {other_container.workspace_id} 的真实编译图" not in message_text

            for container, other_session in zip(
                containers, reversed(mounted_sessions), strict=True
            ):
                assert other_session.workspace_id != container.workspace_id
                resource = {
                    "resource_identity": str(other_session.resource_identity),
                    "uri": other_session.uri,
                    "scope": other_session.scope,
                    "view": "messages",
                    "include": ["visible_text"],
                }
                response = await client.post(
                    f"/api/v1/workspaces/{container.workspace_id}/context/read",
                    json=resource,
                )
                assert response.status_code == 400, response.text
                error = response.json()
                assert error["detail"]["code"] == "scope_mismatch"
                assert "data" not in error
                assert "items" not in error
                assert other_session.session_id not in response.text
                assert other_session.uri not in response.text
                assert str(other_session.resource_identity) not in response.text

        for container, other, pair in zip(containers, reversed(containers), pairs, strict=True):
            with workspace_context(
                container.workspace_id,
                container.workspace_root,
                session_catalog=container.session_catalog,
            ):
                assert (await container.session_service.get(pair[0])).workspace_id == container.workspace_id
                with pytest.raises(KeyError):
                    other.session_service.path_resolver.get_node(pair[0])
                activity = (
                    container.workspace_activity_service.store
                    .read_activity_page()
                    .records
                )
                assert [(record.session_id, record.status) for record in activity] == [(pair[0], "completed")]
    assert_closed(case)


@pytest.mark.asyncio
async def test_second_mount_failure_closes_both_real_containers(mounted_case: MountedCase):
    mounted_case.fail_second = True
    with pytest.raises(RuntimeError, match="第二工作区启动校验失败"):
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            raise AssertionError("部分启动失败不得进入 ready")
    assert len(mounted_case.containers) == 2
    assert_closed(mounted_case)


@pytest.mark.asyncio
async def test_workspace_identity_carriers_reject_paths_before_resolving_mounts(
    mounted_case: MountedCase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    case = mounted_case
    evidence = []
    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        registry = main.app.state.workspace_container_registry
        assert registry is not None
        identities = list(case.roots)
        marker = case.roots[identities[0]] / "workspace-identity-secret.txt"
        marker.write_bytes(b"identity validation must not access this file\n")
        invalid_values = [str(marker), r"C:\private\workspace-identity-secret", r"\\server\private\workspace-identity-secret"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test", headers=LOCAL_TOKEN_HEADERS,
        ) as client:
            before = []
            for identity in identities:
                created = await client.post(f"/api/v1/workspaces/{identity}/sessions", json={"title": f"owner-{identity}"})
                assert created.status_code == 200, created.text
                response = await client.get(f"/api/v1/workspaces/{identity}/sessions")
                assert response.status_code == 200, response.text
                before.append(response.json()["data"])

            resolved: list[str] = []
            original_get = registry.get

            def get(workspace_id: str) -> AppContainer:
                resolved.append(workspace_id)
                return original_get(workspace_id)

            with monkeypatch.context() as patch, caplog.at_level(logging.ERROR, logger="app.core.workspace_identity"):
                patch.setattr(registry, "get", get)
                for suffix in ("/health", "/sessions"):
                    for prefix in ("/api/v1", f"/api/v1/workspaces/{identities[0]}"):
                        for value in invalid_values:
                            response = await client.get(prefix + suffix, headers={"X-Backyard-Workspace-Id": value})
                            assert response.status_code == 400, response.text
                            assert value not in response.text and "workspace-identity-secret" not in response.text
                            assert response.json()["detail"] == "Workspace 后端工作区 ID 必须是标准 UUID"
                            assert response.headers["X-Request-ID"] == response.json()["request_id"]
                            evidence.append({"status": response.status_code, "response": response.json()})
                assert resolved == [], "非法身份不能构造、查询或回退到任何工作区服务图"
                for value in invalid_values:
                    assert repr(value) in caplog.text

                conflict = await client.get(f"/api/v1/workspaces/{identities[0]}/health", headers={
                    "X-Backyard-Workspace-Id": identities[1],
                })
                assert conflict.status_code == 400 and all(identity in conflict.text for identity in identities)
                missing = await client.get("/api/v1/health")
                assert missing.status_code == 400 and missing.json()["detail"] == "缺少显式 workspace_id"
                assert resolved == []
                unmounted = str(uuid4())
                absent = await client.get("/api/v1/health", headers={"X-Backyard-Workspace-Id": unmounted})
                assert absent.status_code == 404, absent.text
                assert resolved == [unmounted]
                evidence.extend({"status": response.status_code, "response": response.json()} for response in (conflict, missing, absent))

            for identity, expected in zip(identities, before, strict=True):
                response = await client.get(f"/api/v1/workspaces/{identity}/sessions", headers={"X-Backyard-Workspace-Id": identity})
                assert response.status_code == 200 and response.json()["data"] == expected
                assert len(expected["items"]) == 1 and expected["items"][0]["workspace_id"] == identity
            assert marker.read_bytes() == b"identity validation must not access this file\n"
            assert len(case.containers) == 2 and not case.compiled
    assert_closed(case)
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    (context.artifacts_dir / "identity-input-errors.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")


@pytest.fixture
def unused_model_stream_controller(monkeypatch: pytest.MonkeyPatch):
    controller = ModelStreamTransportController.configure(load_model_stream_config(
        Path.cwd() / "configs/tests/model_stream/model_stream_chat_basic.jsonc",
    ))
    assert controller is not None
    monkeypatch.setattr(main, "_model_stream_controller", controller)
    return controller


@pytest.mark.asyncio
@pytest.mark.parametrize("registry_stage", ["mounted", "containers"])
async def test_registry_failure_closes_configured_transport(
    mounted_case: MountedCase,
    unused_model_stream_controller: ModelStreamTransportController,
    monkeypatch: pytest.MonkeyPatch,
    registry_stage: str,
):
    controller = unused_model_stream_controller
    closed: list[str] = []
    original_close = controller.aclose

    async def close_transport():
        await original_close()
        closed.append("transport")

    def fail_registry(*_args, **_kwargs):
        raise RuntimeError("registry 前置构造失败")

    monkeypatch.setattr(controller, "aclose", close_transport)
    if registry_stage == "mounted":
        monkeypatch.setattr(main.MountedWorkspaceRegistry, "from_environment", fail_registry)
    else:
        monkeypatch.setattr(main, "WorkspaceContainerRegistry", fail_registry)
    try:
        with pytest.raises(RuntimeError, match="registry 前置构造失败"):
            async with main.lifespan(main.app) as _main_lifespan_state:
                await _main_lifespan_state["after_http_startup"]()
                raise AssertionError("registry 构造失败不得进入 ready")
        assert closed == ["transport"]
        assert not controller.installed
        assert not mounted_case.containers
        assert main.app.state.workspace_container_registry is None
    finally:
        await original_close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("maintenance_case")
@pytest.mark.parametrize(
    ("terminal_status", "user_status", "expected_status"),
    [
        (JobStatus.cancelled, GoalStatus.active, GoalStatus.paused),
        (JobStatus.failed, GoalStatus.active, GoalStatus.blocked),
        (JobStatus.failed, GoalStatus.paused, GoalStatus.paused),
        (JobStatus.cancelled, GoalStatus.blocked, GoalStatus.blocked),
    ],
)
async def test_shutdown_waits_for_real_goal_terminal_state_before_catalog_close(
    mounted_case: MountedCase,
    inprocess_model_replay,
    monkeypatch: pytest.MonkeyPatch,
    terminal_status: JobStatus,
    user_status: GoalStatus,
    expected_status: GoalStatus,
) -> None:
    ready, close_requested = asyncio.Event(), asyncio.Event()
    # 本用例只规划一次失败请求；使用真实配置关闭候选模型切换，保持原次数和期限断言。
    for root in mounted_case.roots.values():
        config_path = root / ".bkyd/workspace.jsonc"
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        payload["settings"]["workspace"]["llm"]["model_plans"]["default"]["fallbacks"] = []
        config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    lifespan_ready = asyncio.Event()
    model_entered, model_release = asyncio.Event(), asyncio.Event()
    goal_entered = asyncio.Event()
    containers: list[AppContainer] = []
    jobs: list[JobState] = []
    goal_paths: list[Path] = []
    locks: list[asyncio.Lock] = []
    replay, controller = inprocess_model_replay
    planned = []

    async def blocked_response(call_id, phase):
        assert phase == "model.response_ready" and call_id in planned
        model_entered.set()
        await model_release.wait()

    monkeypatch.setattr("app.testing.model_stream.transport.observe_phase", blocked_response)

    async def run_lifespan() -> None:
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            lifespan_ready.set()
            container = mounted_case.containers[0]
            containers.append(container)
            with workspace_context(
                container.workspace_id,
                container.workspace_root,
                session_catalog=container.session_catalog,
            ):
                case = RunnerCase(container, container.workspace_root)
                session_id, thread_id = await _session(case)
                # 400 经真实 SDK 终结失败，不把可重试的传输异常当成一次模型调用。
                planned.append(_plan_model_call(
                    replay, container, session_id, thread_id, response_status=400,
                ))
                goals, runtime = container.goal_service, container.persistent_task_runtime
                await goals.set(session_id, objective="关闭时必须保存真实 Goal 状态")
                real_get = goals.get

                async def get_goal(identity: str):
                    if close_requested.is_set() and asyncio.current_task() in runtime._inflight.values():
                        goal_entered.set()
                    return await real_get(identity)

                monkeypatch.setattr(goals, "get", get_goal)
                job = await _start_job(case, "user", session_id, thread_id)
                jobs.append(job)
                await asyncio.wait_for(model_entered.wait(), 5)
                assert ((await goals.get(session_id)).goal_id, "goal") in runtime.store.execution_owners(job.job_id)
                await goals.set(session_id, status=user_status)
                lock = goals.lock_for(session_id)
                await lock.acquire()
                locks.append(lock)
                goal_paths.append(runtime.store._store.path)
                ready.set()
                await close_requested.wait()
                if terminal_status == JobStatus.failed:
                    model_release.set()
                    await asyncio.wait_for(asyncio.shield(job.task), 5)
                    assert job.status == JobStatus.failed

    task = asyncio.create_task(run_lifespan())
    try:
        await _wait_for_lifespan_phase(task, lifespan_ready)
        await _wait_for_lifespan_phase(task, ready)
        close_requested.set()
        await asyncio.wait_for(goal_entered.wait(), 5)
        await asyncio.wait_for(asyncio.shield(jobs[0].task), 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        assert not task.done()
        assert jobs[0].status == terminal_status
        assert containers[0].session_catalog.resolver.catalog_store.connection is not None
    finally:
        # 屏障建立前失败时先阻止迟到的协程获取锁，避免清理掩盖原失败。
        if not ready.is_set():
            task.cancel()
        for lock in locks:
            lock.release()
        close_requested.set()
        model_release.set()
        if ready.is_set():
            await asyncio.wait_for(task, 8)
        else:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 8)
    with sqlite3.connect(goal_paths[0]) as connection:
        assert connection.execute("SELECT json_extract(application_json,'$.status') FROM persistent_tasks "
                                  "WHERE application_type='goal' AND retired_at IS NULL").fetchone()[0] == expected_status.value
    assert not containers[0].persistent_task_runtime._inflight
    assert not containers[0].job_service._finalization_tasks
    assert controller.transport.call_count == 1
    assert list(controller.transport.hit_counts.values()) == [1]
    assert_closed(mounted_case)


async def _wait_for_lifespan_phase(task: asyncio.Task[None], ready: asyncio.Event) -> None:
    notified = asyncio.create_task(ready.wait())
    try:
        done, _pending = await asyncio.wait(
            (task, notified), timeout=8, return_when=asyncio.FIRST_COMPLETED,
        )
        if task in done:
            await task
            raise AssertionError("lifespan 在测试屏障就绪前结束")
        if notified not in done:
            raise TimeoutError("lifespan 测试屏障在 8 秒内未就绪")
    finally:
        notified.cancel()
        await asyncio.gather(notified, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.usefixtures("maintenance_case")
@pytest.mark.parametrize("writer_failure", [False, True])
async def test_shutdown_waits_for_pre_body_cancel_finalization_writer(
    mounted_case: MountedCase,
    monkeypatch: pytest.MonkeyPatch,
    writer_failure: bool,
    inprocess_model_replay,
) -> None:
    ready, close_requested = asyncio.Event(), asyncio.Event()
    lifespan_ready = asyncio.Event()
    entered, release = threading.Event(), threading.Event()
    containers: list[AppContainer] = []
    jobs: list[JobState] = []
    body_error = ValueError("原始 lifespan 失败")
    writer_error = RuntimeError("真实 writer 边界失败")
    writers = []
    starts = []

    async def run_lifespan() -> None:
        async with main.lifespan(main.app) as _main_lifespan_state:
            await _main_lifespan_state["after_http_startup"]()
            lifespan_ready.set()
            container = mounted_case.containers[0]
            containers.append(container)
            real_start = container.job_service._start_job_task
            real_writer = container.checkpointer.mark_job_terminal_status
            writers.append(real_writer)

            def cancel_before_body(job: JobState) -> None:
                real_start(job)
                assert job.task is not None
                job.task.cancel()
                jobs.append(job)
                ready.set()

            def blocked_writer(**kwargs) -> bool:
                entered.set()
                if not release.wait(8):
                    raise TimeoutError("Job 终态 writer 测试屏障未释放")
                if writer_failure:
                    raise writer_error
                return real_writer(**kwargs)

            monkeypatch.setattr(container.job_service, "_start_job_task", cancel_before_body)
            monkeypatch.setattr(container.checkpointer, "mark_job_terminal_status", blocked_writer)
            with workspace_context(
                container.workspace_id,
                container.workspace_root,
                session_catalog=container.session_catalog,
            ):
                case = RunnerCase(container, container.workspace_root)
                session_id, thread_id = await _session(case)
                # 原入口仍可能等待读取dispatch快照；观察真实任务接纳，不能先等收尾写完。
                starts.append(asyncio.create_task(_start_job(case, "user", session_id, thread_id)))
            await close_requested.wait()
            if writer_failure:
                raise body_error

    task = asyncio.create_task(run_lifespan())
    try:
        await _wait_for_lifespan_phase(task, lifespan_ready)
        await _wait_for_lifespan_phase(task, ready)
        assert await asyncio.to_thread(entered.wait, 5)
        close_requested.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        assert jobs[0].task is not None and jobs[0].task.cancelled()
        assert jobs[0].status == JobStatus.cancelling
        assert containers[0].job_service._finalization_tasks
        assert containers[0].session_catalog.resolver.catalog_store.connection is not None
        assert not mounted_case.compiled
    finally:
        release.set()
        close_requested.set()
        if writer_failure:
            with pytest.raises(BaseExceptionGroup) as caught:
                await asyncio.wait_for(task, 8)

            def leaves(error):
                if isinstance(error, BaseExceptionGroup):
                    return [leaf for child in error.exceptions for leaf in leaves(child)]
                return [error]

            errors = leaves(caught.value)
            assert body_error in errors and writer_error in errors
            backend = main.app.state.workspace_lifespan
            assert backend is not None and not backend.closed
            assert containers[0].session_catalog.resolver.catalog_store.connection is not None
            assert not containers[0].resource_platform.process_root_scope.is_closed
            # 修复真实writer边界后沿同一关闭入口重试，不清空任何收尾错误或业务状态。
            monkeypatch.setattr(containers[0].checkpointer, "mark_job_terminal_status", writers[0])
            await asyncio.wait_for(backend.close(), 8)
            assert jobs[0].status == JobStatus.cancelled
            identity = containers[0].workspace_id
            assert mounted_case.closed.count((identity, "jobs")) == 2
        else:
            await asyncio.wait_for(task, 8)
        await asyncio.wait_for(asyncio.gather(*starts), 8)
    assert not containers[0].job_service._finalization_tasks
    assert not containers[0].persistent_task_runtime._inflight
    assert_closed(mounted_case, retried_jobs=containers[0].workspace_id if writer_failure else None)


@pytest.mark.asyncio
async def test_double_mount_event_trace_message_background_and_catalog_isolation(
    maintenance_case: MountedCase,
    monkeypatch: pytest.MonkeyPatch,
    inprocess_model_replay,
) -> None:
    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        a, b = maintenance_case.containers
        sessions = []
        for container in (a, b):
            with workspace_context(
                container.workspace_id, container.workspace_root,
                session_catalog=container.session_catalog,
            ):
                sessions.append((await _session(RunnerCase(container, container.workspace_root)))[0])
        session_a, session_b = sessions
        job_id = "job_same_id_on_both_mounts"
        subscriptions = [
            await container.job_event_bus.subscribe(job_id, subscriber_kind="double-mount-integration")
            for container in (a, b)
        ]
        writers = []
        message_subscriptions = []
        try:
            event_a = await a.job_event_bus.publish(job_id, EventType.JOB_CREATED, {
                "session_id": session_a, "thread_id": a.session_catalog.resolver.main_thread_id(session_a),
                "message": "仅 A 的事件", "agent_id": "default",
            })
            assert (await asyncio.wait_for(subscriptions[0].get(), 2)).event_id == event_a.event_id
            assert subscriptions[1].empty()
            event_b = await b.job_event_bus.publish(job_id, EventType.JOB_CREATED, {
                "session_id": session_b, "thread_id": b.session_catalog.resolver.main_thread_id(session_b),
                "message": "仅 B 的事件", "agent_id": "default",
            })
            assert (await asyncio.wait_for(subscriptions[1].get(), 2)).event_id == event_b.event_id
            assert subscriptions[0].empty()
            assert [event.event_id for event in a.trace_event_store.read_events(session_a)] == [event_a.event_id]
            assert [event.event_id for event in b.trace_event_store.read_events(session_b)] == [event_b.event_id]
            nodes = [
                container.session_catalog.resolver.resolve_session_node_for_runtime(session_id)
                for container, session_id in zip((a, b), sessions, strict=True)
            ]
            for container, node in zip((a, b), nodes, strict=True):
                assert node.is_relative_to(container.workspace_root / ".bkyd/sessions")
                assert (node / "logs/traces/trace.sqlite").is_file()
            for container, session_id in zip((a, b), sessions, strict=True):
                writer = await container.message_stream_store.open(thread_id=container.message_stream_store._path_resolver.main_thread_id(session_id),
                    session_id=session_id, turn_id=job_id, job_id=job_id,
                )
                writers.append(writer)
                message_subscriptions.append(await container.message_stream_store.subscribe(writer.turn_stream_id))
            await writers[0].commit("block.started", {
                "block_id": "same-block", "block_index": 0, "carrier_type": "text",
            }, block_id="same-block")
            assert (await asyncio.wait_for(message_subscriptions[0].get(), 2))["type"] == "block.started"
            assert message_subscriptions[1].queue.empty()
            await writers[0].commit("block.delta", {
                "block_id": "same-block", "carrier_type": "text", "operation": "append", "text": "仅 A",
            }, block_id="same-block")
            await writers[1].commit("block.started", {
                "block_id": "same-block", "block_index": 0, "carrier_type": "text",
            }, block_id="same-block")
            assert (await asyncio.wait_for(message_subscriptions[1].get(), 2))["type"] == "block.started"
            await writers[1].commit("block.delta", {
                "block_id": "same-block", "carrier_type": "text", "operation": "append", "text": "仅 B",
            }, block_id="same-block")
            for index, (container, other, session_id, node) in enumerate(zip(
                (a, b), (b, a), sessions, nodes, strict=True,
            )):
                await writers[index].commit("stream.completed", {"status": "completed"})
                state = await container.message_stream_store.get_state(writers[index].turn_stream_id)
                assert state["blocks"][0]["text"] == ("仅 A" if index == 0 else "仅 B")
                events = await container.message_stream_store.list_events(
                    session_id=session_id, turn_stream_id=writers[index].turn_stream_id,
                )
                assert events[-1]["type"] == "stream.completed"
                assert not (node / f"message_streams/{writers[index].turn_stream_id}.jsonl").exists()
                assert container.message_stream_store._stream_index(session_id).stream(writers[index].turn_stream_id).required_files == 0
                with pytest.raises(MessageStreamNotFoundError):
                    await other.message_stream_store.get_state(writers[index].turn_stream_id)

            started_a, started_b, finish_b = asyncio.Event(), asyncio.Event(), asyncio.Event()

            from datetime import UTC, datetime

            from app.domain.background_work import BackgroundTaskDescriptor
            from app.services.orchestration.background_work.system_time_emitter import (
                SystemTimeEmitterHandler,
            )

            real_step = SystemTimeEmitterHandler.step

            async def controlled_step(handler, handle):
                if handle.descriptor.payload["source_id"] == "A":
                    started_a.set()
                    await asyncio.Event().wait()
                else:
                    started_b.set()
                    await finish_b.wait()
                return await real_step(handler, handle)

            monkeypatch.setattr(SystemTimeEmitterHandler, "step", controlled_step)
            handles = []
            for container, session_id, source in ((a, session_a, "A"), (b, session_b, "B")):
                handles.append(await container.background_task_registry.spawn(
                    session_id=session_id, thread_id=container.session_catalog.resolver.main_thread_id(session_id),
                    agent_id="default", task_id="bgt_" + source,
                    descriptor=BackgroundTaskDescriptor(kind="emit_system_time_messages", version=1, payload={
                        "interval_seconds": 0.001, "message_count": 1, "source_id": source,
                        "started_at": datetime.now(UTC).isoformat(),
                    }),
                ))
            handle_a, handle_b = handles
            await asyncio.wait_for(asyncio.gather(started_a.wait(), started_b.wait()), 2)
            await a.background_task_registry.cancel(session_a, handle_a.task_id)
            task_b = b.background_task_registry.get_task(session_b, handle_b.task_id)
            assert task_b is not None and not task_b.done()
            assert b.background_task_registry.get_handle(session_b, handle_b.task_id).status == "running"
            finish_b.set()
            await asyncio.wait_for(task_b, 2)
            assert [(handle.task_id, handle.status) for handle in a.background_task_registry.list_summaries(session_a, include_history=True)] == [(handle_a.task_id, "cancelled")]
            assert [(handle.task_id, handle.status) for handle in b.background_task_registry.list_summaries(session_b, include_history=True)] == [(handle_b.task_id, "completed")]
            for container, session_id, expected in ((a, session_a, handle_a.task_id), (b, session_b, handle_b.task_id)):
                with container.background_task_registry._store.control(session_id, read_only=True) as control:
                    assert [item.task_id for item in control.list_background_tasks()] == [expected]
                assert not (container.session_catalog.resolver.resolve_session_node(session_id) / "resources/background_tasks.json").exists()

            store_a, store_b = (container.session_catalog.resolver.catalog_store for container in (a, b))
            before_a, before_b = store_a.current_generation(), store_b.current_generation()
            locked, reader_started, release = threading.Event(), threading.Event(), threading.Event()

            def hold_a():
                with store_a.write_transaction() as connection:
                    connection.execute("SELECT COUNT(*) FROM nodes")
                    locked.set()
                    assert release.wait(5), "A 事务未收到释放信号"

            def read_a():
                reader_started.set()
                return store_a.current_generation()

            def write_b():
                with store_b.write_transaction() as connection:
                    connection.execute("SELECT COUNT(*) FROM nodes")
                return store_b.current_generation()

            holding = asyncio.create_task(asyncio.to_thread(hold_a))
            await asyncio.wait_for(asyncio.to_thread(locked.wait), 2)
            reading = asyncio.create_task(asyncio.to_thread(read_a))
            try:
                await asyncio.wait_for(asyncio.to_thread(reader_started.wait), 2)
                assert await asyncio.wait_for(asyncio.to_thread(write_b), 2) == before_b + 1
                assert not reading.done(), "A 读绕过了同一 catalog 真实事务锁"
            finally:
                release.set()
                await asyncio.wait_for(holding, 2)
            assert await asyncio.wait_for(reading, 2) == before_a + 1
        finally:
            for container, subscription in zip((a, b), subscriptions, strict=True):
                await container.job_event_bus.unsubscribe(job_id, subscription, reason="double-mount-test-completed")
            for container, subscription in zip((a, b), message_subscriptions, strict=False):
                await container.message_stream_store.unsubscribe(subscription)
        trace_connections = [
            container.trace_event_store._writers[container.trace_event_store._shard(session_id)]._writer
            for container, session_id in zip((a, b), sessions, strict=True)
        ]
    for connection in trace_connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
    assert_closed(maintenance_case)


@pytest.mark.asyncio
async def test_subtree_delete_closes_trace_writer_before_directory_isolation(mounted_case: MountedCase) -> None:
    from datetime import UTC, datetime

    from app.schemas.event import AgentStartEvent, AgentStartPayload

    async with main.lifespan(main.app) as lifespan_state:
        await lifespan_state["after_http_startup"]()
        container = mounted_case.containers[0]
        with workspace_context(container.workspace_id, container.workspace_root, session_catalog=container.session_catalog):
            session_id = (await _session(RunnerCase(container, container.workspace_root)))[0]
            trace = container.trace_event_store
            await trace.append(session_id, AgentStartEvent(
                event_id="trace_before_delete", job_id="trace_delete", timestamp=datetime.now(UTC),
                payload=AgentStartPayload(message="删除前已持久化", agent_id="default"),
            ))
            connection = trace._writers[trace._shard(session_id)]._writer
            node = container.session_service.path_resolver.resolve_session_node(session_id)
            await container.session_service.path_resolver.delete_subtree(
                idempotency_key="delete-trace-writer", root_node_id=session_id,
            )
            assert not node.exists()
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
    assert_closed(mounted_case)


@pytest.fixture
async def plugin_refreshes(monkeypatch: pytest.MonkeyPatch):
    from app.gateway.server.service_plugins import WORKSPACE_PLUGIN_REFRESH_PATH
    from app.schemas.gateway.service_plugin import (
        WorkspacePluginConfigurationDTO,
        WorkspacePluginRefreshRequest,
    )
    from app.schemas.internal_v2.common import APIResponse
    from tests.support.mcp.http_endpoint import serve_http_app

    # 本用例覆盖 Backend 发布与交接，不连接开发者正在运行的 Gateway。
    gateway = FastAPI()
    received = []

    @gateway.post(WORKSPACE_PLUGIN_REFRESH_PATH)
    async def refresh(workspace_id: str, request: Request):
        payload = WorkspacePluginRefreshRequest.model_validate_json(await request.body())
        received.append((workspace_id, payload.bindings))
        return APIResponse(
            data=WorkspacePluginConfigurationDTO(workspace_id=workspace_id, state="waiting"),
            request_id=request.headers["X-Request-ID"],
        )

    async with serve_http_app(gateway) as address:
        monkeypatch.setenv("BACKYARD_GATEWAY_URL", address)
        yield received


@pytest.mark.asyncio
async def test_installed_defaults_follow_each_mounted_workspace_parent(
    maintenance_case: MountedCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inprocess_model_replay,
    team_bundled_package: dict[str, str], plugin_refreshes,
) -> None:
    from app.core.path_utils import get_backyard_home
    from app.core.workspace_identity import load_or_create_workspace_id
    from app.schemas.gateway.service_plugin import PluginBinding
    from app.services.infrastructure.config.source_document import parse_source_text
    from configs.installer import (
        install_bundled_plugins,
        install_workspace_configuration,
    )

    case = maintenance_case
    first, second = case.roots.values()
    custom = tmp_path / "custom"
    custom.mkdir()
    install_workspace_configuration(workspace_root=custom)
    case.roots[load_or_create_workspace_id(custom)] = custom
    mounts = [MountedWorkspace(identity, root) for identity, root in case.roots.items()]
    monkeypatch.setenv("BACKYARD_MOUNTED_WORKSPACES", json.dumps([mount.to_payload() for mount in mounts]))
    manifest = tmp_path / "runtime-manifest.json"
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(manifest))
    monkeypatch.setenv("BACKYARD_DISTRIBUTION", "standalone")
    install_bundled_plugins(backyard_home=get_backyard_home(), packages=[team_bundled_package])
    distribution = {"distribution": "standalone", "bundled_plugins": [team_bundled_package]}
    manifest.write_text(json.dumps({**distribution, "version": "1.0.23"}))
    inline = tmp_path / "workspace_inline.jsonc"
    old = parse_source_text(Path("configs/workspace_inline.jsonc").read_text())
    defaults = old["settings"]["workspace"]
    binding = PluginBinding(package_id="backyard.team", plugin_id="team",
                            package_version=team_bundled_package["package_version"], enabled=False)
    defaults["plugins"]["runtime"]["entries"] = [
        {**binding.model_dump(exclude={"workspace_id"}), "package_version": "@bundled"},
    ]
    defaults["runtime"]["debug"]["command_timeout_seconds"] = 17
    defaults["resources"]["skill_sources"]["bundled_groups"].remove("backyard-settings")
    tools = defaults["agents"]["default"]["tools"]["custom"]
    tools[:] = [item for item in tools if item.get("tool_id") != "read_settings"]
    inline.write_text(json.dumps(old))
    fixture = json.loads((first / ".bkyd/workspace.jsonc").read_text())
    llm = fixture["settings"]["workspace"]["llm"]
    originals = {}
    revisions = {}
    for root in case.roots.values():
        if root == custom:
            # 完整自定义根不继承内置配置，即使它的字段和旧版一致。
            document = old
            defaults["llm"] = llm
            defaults["agents"]["default"]["model_plan_id"] = "default"
        else:
            local = {"llm": llm, "agents": {"default": {"model_plan_id": "default"}}}
            if root == first:
                local["runtime"] = {"debug": {"command_timeout_seconds": 17}}
                local["plugins"] = defaults["plugins"]
            document = {"config_version": 7, "extends": "builtin:workspace", "settings": {"workspace": local}}
        document["profiles"] = fixture["profiles"]
        path = root / ".bkyd/workspace.jsonc"
        path.write_text("// 保留本地注释\n" + json.dumps(document))
        originals[path] = path.read_bytes()
        with WorkspaceStateStore(workspace_root=root) as store:
            service = ConfigService(workspace_root=root, workspace_state_store=store, inline_config_path=inline)
            try:
                service.validate_workspace_config()
                assert service.get_debug_runtime_config()["command_timeout_seconds"] == 17
                expected = [binding.model_copy(update={"workspace_id": load_or_create_workspace_id(root)})]
                assert service.get_workspace_plugin_binding_snapshot() == (expected, expected)
                revisions[root] = store.get_active_config_snapshot("workspace").active_revision
            finally:
                await service.close()

    manifest.write_text(json.dumps({**distribution, "version": "1.0.24"}))
    async with main.lifespan(main.app) as state:
        await state["after_http_startup"]()
        registry = main.app.state.workspace_container_registry
        for identity, root in case.roots.items():
            container = registry.get(identity)
            service = container.config_service
            proof = service.get_loaded_config_proof()
            assert proof["effective_digest"] == service.get_snapshot().revision
            assert (proof["loaded_commit_revision"] > revisions[root]) == (root != custom)
            assert service.get_debug_runtime_config()["command_timeout_seconds"] == (10 if root == second else 17)
            assert service.get_agent_runtime_config("default", "default")["models"][0]["model"] == "fixture-chat"
            assert ("backyard-settings" in service.get_bundled_skill_groups()) == (root != custom)
            tool_ids = {tool.get("tool_id") for tool in service.get_agent_tool_config("default")["custom"]}
            assert ("read_settings" in tool_ids) == (root != custom)
            expected = [binding.model_copy(update={"workspace_id": identity, "enabled": root == second})]
            assert service.get_workspace_plugin_binding_snapshot() == (expected, expected)
            if root == second:
                assert plugin_refreshes == [(identity, expected)]
        assert all(path.read_bytes() == contents for path, contents in originals.items())
    assert_closed(case)


@pytest.mark.asyncio
async def test_double_mount_consumes_each_explicit_candidate_and_ignores_process_candidate(
    mounted_case: MountedCase, monkeypatch: pytest.MonkeyPatch, inprocess_model_replay,
) -> None:
    mounts = []
    expected = []

    async def require_restart(*_args):
        raise ConfigRestartRequiredError("隔离工作区配置需要重启", changed_sections=("agents",))

    for identity, root in mounted_case.roots.items():
        with WorkspaceStateStore(workspace_root=root) as store:
            config = ConfigService(workspace_root=root, workspace_state_store=store)
            config.validate_workspace_config()
            agent_id = config.get_snapshot().to_dict()["default_agent"]
            prompt = f"仅挂载工作区 {identity} 的候选说明"
            # 由候选应用器要求重启，两个工作区分别消费自己的说明候选。
            (root / ".bkyd/workspace.jsonc").write_text(json.dumps({
                "config_version": 7, "extends": "builtin:workspace", "settings": {"workspace": {
                    "agents": {agent_id: {"instructions": {"system_prompt": prompt}}},
                }},
            }))
            with pytest.raises(ConfigRestartRequiredError):
                await config.reload(candidate_applier=require_restart)
            pending = store.get_pending_config_candidate(config_domain="workspace")
            assert pending is not None
            assert pending.candidate_ref and pending.target_generation and pending.fencing_token
            mounts.append(MountedWorkspace(
                identity, root.resolve(), config_candidate_ref=pending.candidate_ref,
                config_generation=pending.target_generation, config_fencing_token=pending.fencing_token,
            ))
            expected.append((agent_id, prompt, pending))
    assert expected[0][2].effective_digest != expected[1][2].effective_digest
    assert mounts[0].config_candidate_ref != mounts[1].config_candidate_ref
    assert mounts[0].config_generation != mounts[1].config_generation
    assert mounts[0].config_fencing_token != mounts[1].config_fencing_token
    monkeypatch.setenv("BACKYARD_CONFIG_CANDIDATE_REF", mounts[0].config_candidate_ref)
    monkeypatch.setenv("BACKYARD_CONFIG_GENERATION", mounts[0].config_generation)
    monkeypatch.setenv("BACKYARD_CONFIG_FENCING_TOKEN", mounts[0].config_fencing_token)
    monkeypatch.setenv("BACKYARD_MOUNTED_WORKSPACES", json.dumps([mount.to_payload() for mount in mounts]))
    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        for container, (agent_id, prompt, pending) in zip(mounted_case.containers, expected, strict=True):
            proof = container.config_service.get_loaded_config_proof()
            snapshot = container.config_service.get_snapshot().to_dict()
            assert snapshot["agents"][agent_id]["instructions"]["system_prompt"] == prompt
            assert proof["loaded_source"] == "pending"
            assert proof["candidate_id"] == pending.candidate_id
            assert proof["candidate_digest"] == pending.candidate_digest
            assert proof["effective_digest"] == pending.effective_digest
            assert proof["generation_id"] == pending.target_generation
            assert proof["fencing_token_digest"] == hashlib.sha256(pending.fencing_token.encode()).hexdigest()
    assert_closed(mounted_case)


@pytest.mark.asyncio
async def test_persistent_task_owners_and_management_are_isolated_between_mounts(mounted_case: MountedCase) -> None:
    from app.core.resource_uri import thread_resource_uri
    from tests.integration.backend.sessions.test_persistent_tasks import _configuration

    async with main.lifespan(main.app) as _main_lifespan_state:
        await _main_lifespan_state["after_http_startup"]()
        a, b = mounted_case.containers
        tasks = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://workspace.test",
                                     headers={"X-Local-Token": "local-dev-token"}) as client:
            for container in (a, b):
                base = f"/api/v1/workspaces/{container.workspace_id}"
                response = await client.post(base + "/sessions", json={"title": "隔离任务目标"})
                assert response.status_code == 200, response.text
                session_id = response.json()["data"]["session_id"]
                response = await client.get(base + f"/sessions/{session_id}/main-thread")
                assert response.status_code == 200, response.text
                thread_id = response.json()["data"]["thread_id"]
                response = await client.post(base + "/persistent-tasks", json={
                    "idempotency_key": "same-key-on-both-mounts",
                    "configuration": _configuration(thread_resource_uri(container.workspace_id, session_id, thread_id)),
                })
                assert response.status_code == 200, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"]
                tasks.append(response.json()["data"])
            task_a, task_b = tasks
            assert task_a["task_id"] != task_b["task_id"]
            for container, own, other in ((a, task_a, task_b), (b, task_b, task_a)):
                base = f"/api/v1/workspaces/{container.workspace_id}/persistent-tasks"
                response = await client.get(base)
                assert response.json()["data"]["items"] == [own]
                assert (await client.get(base + "/" + other["task_id"])).status_code == 404
                response = await client.post(base, json={"idempotency_key": "wrong-target", "configuration": other["configuration"]})
                assert response.status_code == 400, response.text
            response = await client.post(f"/api/v1/workspaces/{a.workspace_id}/persistent-tasks/{task_a['task_id']}/control",
                                         json={"expected_revision": 1, "action": "pause"})
            assert response.status_code == 200, response.text
            assert response.json()["data"]["lifecycle"] == "paused"
            response = await client.get(f"/api/v1/workspaces/{b.workspace_id}/persistent-tasks/{task_b['task_id']}")
            assert response.json()["data"] == task_b
            assert a.persistent_task_runtime.events is not b.persistent_task_runtime.events
            assert a.persistent_task_runtime.store._store.path != b.persistent_task_runtime.store._store.path
    assert_closed(mounted_case)
