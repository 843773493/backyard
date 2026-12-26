from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Generator
from pathlib import Path

import commentjson
import httpx
import pytest

from app.core.path_utils import get_session_path_resolver
from configs.installer import install_bundled_plugins
from plugins.team.tools import TEAM_TOOL_SPECS
from tests.support.api_helpers import (
    wait_for_opened_message,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.ports import e2e_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.trace import get_trace_payload
from tests.support.workspaces import install_test_workspace_config


@pytest.fixture(scope="module")
def e2e_backend_composition(
    e2e_workspace_root_path: str, team_runtime_manifest_path: Path, team_bundled_package: dict[str, str],
) -> tuple[str, dict[str, str]]:
    # 模块级 Backend 在各测试的环境装具前启动，使用与外接 Gateway 相同的隔离 Home。
    home = Path(e2e_workspace_root_path).resolve().parent / "backyard-home"
    install_bundled_plugins(backyard_home=home, packages=[team_bundled_package])
    return "app.main:app", {"BACKYARD_RUNTIME_MANIFEST": str(team_runtime_manifest_path)}


@pytest.fixture(scope="module")
def e2e_workspace_config_path(
    e2e_workspace_root_path: str,
    e2e_config_path: str,
) -> str:
    """本场景需要可靠工具调用，避开只返回 reasoning 的默认测试模型。"""
    target_path = install_test_workspace_config(
        workspace_root=Path(e2e_workspace_root_path),
        config_path=Path(e2e_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    payload = commentjson.loads(target_path.read_text(encoding="utf-8"))
    payload["settings"]["workspace"]["llm"]["model_plans"]["default"]["primary"] = {
        "provider_id": "backup_3", "model_id": "default",
    }
    target_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(target_path)


@pytest.fixture(scope="module")
def team_gateway(
    request: pytest.FixtureRequest,
    e2e_backend_process: object,
    e2e_workspace_root_path: str,
    client_base_url: str,
    team_runtime_manifest_path: Path,
) -> Generator[GatewayProcess, None, None]:
    """本文件通过真实 Gateway 代理独立 Workspace 后端。"""
    port = e2e_ports_for_file(Path(request.node.fspath)).port(1)
    gateway = start_gateway_process(
        workspace_root=Path(e2e_workspace_root_path),
        default_backend_url=client_base_url,
        port=port,
        extra_env={"BACKYARD_RUNTIME_MANIFEST": str(team_runtime_manifest_path)},
    )
    try:
        yield gateway
    finally:
        close_gateway_process(gateway)


@pytest.fixture
async def client(team_gateway: GatewayProcess) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{team_gateway.port}",
        headers=LOCAL_TOKEN_HEADERS,
        timeout=30,
    ) as gateway_client:
        yield gateway_client


async def _create_session(client: httpx.AsyncClient, title: str) -> str:
    response = await client.post("/api/v1/sessions", json={"title": title})
    assert response.status_code == 200, response.text
    return response.json()["data"]["session_id"]


async def _run_turn(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    prompt: str,
    max_attempts: int = 180,
) -> str:
    response = await client.post(
        f"/api/v1/sessions/{session_id}/messages",
        json=with_message_run_operation_id({
            "message": {"content": prompt},
            "run": {"mode": "single_agent", "agent_id": "default"},
        }),
    )
    assert response.status_code == 200, response.text
    job_id = (await wait_for_opened_message(client, response.json()["data"]))["job_id"]
    await wait_for_job_done(client, job_id, max_attempts=max_attempts)
    return job_id


async def _job_traces(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    job_id: str,
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    cursor = None
    while True:
        params = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        response = await client.get(
            f"/api/v1/sessions/{session_id}/traces", params=params
        )
        assert response.status_code == 200, response.text
        page = response.json()["data"]
        events.extend(event for event in page["items"] if event["job_id"] == job_id)
        if not page["has_more"]:
            return events
        next_cursor = page["next_cursor"]
        assert next_cursor and next_cursor != cursor, page
        cursor = next_cursor


async def _job_tool_names(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    job_id: str,
) -> list[str]:
    return [
        str(get_trace_payload(event)["tool_name"])
        for event in await _job_traces(client, session_id=session_id, job_id=job_id)
        if event["type"] == "tool_call_start"
    ]


async def _job_tool_result(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    job_id: str,
    tool_name: str,
) -> dict[str, object]:
    results = [
        get_trace_payload(event)
        for event in await _job_traces(client, session_id=session_id, job_id=job_id)
        if event["type"] == "tool_call_end"
        and get_trace_payload(event).get("tool_name") == tool_name
    ]
    assert len(results) == 1, f"{tool_name} 必须恰有一次真实结果: {results}"
    result = results[0]
    assert result["status"] == "success" and not result["failed"], result
    payload = json.loads(result["result"])
    assert isinstance(payload, dict), payload
    return payload


async def _run_required_tool_turn(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    prompt: str,
    required_tool: str,
) -> str:
    if any(spec.name == required_tool for spec in TEAM_TOOL_SPECS):
        prompt = ("下述团队工具请先用 search_tools 查询定义，再用 invoke_extension_tool 调用。"
                  "后续步骤如需使用其它团队工具也按这个入口执行。\n" + prompt)
    job_id = await _run_turn(client, session_id=session_id, prompt=prompt)
    tool_names = await _job_tool_names(
        client, session_id=session_id, job_id=job_id
    )
    assert required_tool in tool_names, (
        f"会话未调用要求的工具 {required_tool}: {tool_names}"
    )
    return job_id


def _team_control_path(workspace_root: Path, session_id: str) -> Path:
    session_node = get_session_path_resolver(
        workspace_root / ".bkyd" / "sessions"
    ).resolve_session_node(session_id)
    path = session_node / "session-control.sqlite"
    assert path.is_file(), path
    assert not (session_node / "teams").exists()
    return path


def _read_team_board(control_path: Path, session_id: str, team_id: str) -> dict[str, object]:
    with sqlite3.connect(f"{control_path.as_uri()}?mode=ro", uri=True) as connection:
        row = connection.execute(
            "SELECT board_json FROM collaboration_boards WHERE team_id=?",
            (team_id,),
        ).fetchone()
    assert row is not None, f"权威 ledger 中没有团队: {team_id}"
    board = json.loads(row[0])
    assert (board["session_id"], board["team_id"]) == (session_id, team_id)
    return board


async def _child_threads(
    client: httpx.AsyncClient, session_id: str
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    cursor = None
    while True:
        response = await client.get(
            f"/api/v1/sessions/{session_id}/child-threads", params={"cursor": cursor} if cursor else {},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["parent_session_id"] == session_id
        items.extend(data["items"])
        cursor = data["next_cursor"]
        if not cursor:
            assert data["total"] == len(items) == len({item["thread_id"] for item in items})
            return items


async def _session_ids(client: httpx.AsyncClient) -> set[str]:
    response = await client.get("/api/v1/session-catalog/export")
    assert response.status_code == 200, response.text
    return {
        item["node_id"]
        for item in response.json()["data"]["items"]
        if item["kind"] == "session"
    }


async def _wait_for_review_completion(
    client: httpx.AsyncClient,
    *,
    control_path: Path,
    team_id: str,
    session_id: str,
    reviewer_thread_id: str,
    task_id: str,
    max_attempts: int = 180,
) -> dict[str, object]:
    assigned_job_id = None
    for _ in range(max_attempts):
        board = _read_team_board(control_path, session_id, team_id)
        task = next(task for task in board["tasks"] if task["task_id"] == task_id)
        assert task["assignee_thread_id"] == reviewer_thread_id
        assigned_job_id = task["assigned_job_id"]
        if assigned_job_id and task["status"] == "completed":
            job = await wait_for_job_done(
                client, assigned_job_id, max_attempts=max_attempts
            )
            assert job["session_id"] == session_id
            assert job["thread_id"] == reviewer_thread_id
            return task
        if task["status"] in {"failed", "cancelled"}:
            pytest.fail(f"审查任务失败: {task}")
        await asyncio.sleep(1)
    if assigned_job_id:
        response = await client.get(f"/api/v1/jobs/{assigned_job_id}")
        pytest.fail(f"审查任务未写回 completed，Job 状态: {response.text}")
    pytest.fail("团队面板没有记录审查任务的 assigned_job_id")


@pytest.mark.asyncio
async def test_parent_creates_reviewer_and_drives_review_cycle(
    client: httpx.AsyncClient,
    e2e_workspace_root_path: str,
) -> None:
    workspace_root = Path(e2e_workspace_root_path)
    target = workspace_root / "team-created-review.txt"
    target.write_text("before\n", encoding="utf-8")
    session_id = await _create_session(client, "团队 E2E：自动审查线程")
    sessions_before = await _session_ids(client)
    assert await _child_threads(client, session_id) == []
    team_name = "E2E 自动创建审查成员"

    await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="apply_patch",
        prompt=(
            "必须真实调用 apply_patch，把 team-created-review.txt 的唯一一行 before 改成 after。"
            "不要调用 read_file、glob 或其他工具；成功后只回复 PATCH_OK。"
        ),
    )
    assert target.read_text(encoding="utf-8") == "after\n"
    team_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="create_team",
        prompt=(
            f"只调用 create_team 创建名称为“{team_name}”的团队。"
            "工具成功后只回复 TEAM_OK。"
        ),
    )
    board = await _job_tool_result(
        client, session_id=session_id, job_id=team_job_id, tool_name="create_team"
    )
    assert board["session_id"] == session_id and board["name"] == team_name
    team_id = board["team_id"]
    control_path = _team_control_path(workspace_root, session_id)
    member_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="create_team_member",
        prompt=(
            f"只调用 create_team_member：team_id={team_id}，role=reviewer，"
            "work_mode=read_only，startup_prompt=确认只读审查角色后只回复 REVIEWER_READY，"
            "instructions=只读审查且禁止修改文件。成功后只回复 MEMBER_OK。"
        ),
    )
    assert "task" not in await _job_tool_names(
        client, session_id=session_id, job_id=member_job_id
    )
    operation = await _job_tool_result(
        client, session_id=session_id, job_id=member_job_id, tool_name="create_team_member"
    )
    reviewer_thread_id = operation["child_thread_id"]
    member = operation["member"]
    assert member["thread_id"] == reviewer_thread_id
    assert member["role"] == "reviewer" and member["source"] == "joined"
    assert operation["team_id"] == team_id and "board" not in operation
    children = await _child_threads(client, session_id)
    assert len(children) == 1
    assert children[0]["thread_id"] == reviewer_thread_id
    assert children[0]["delegation_id"] is None
    # 成员与任务均以 Session control ledger 为权威，board 不保存第二份成员投影。
    assert _read_team_board(control_path, session_id, team_id)["members"] == []

    assign_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="assign_team_task",
        prompt=(
            f"只调用 assign_team_task：team_id={team_id}，"
            f"assignee_thread_id={reviewer_thread_id}，title=审查协调者修改，phase=review，"
            "cycle=1，start_assignee=true，depends_on_task_ids=[]。description 必须要求先调用 "
            "get_team_board，再读取 team-created-review.txt，确认内容精确为 after，"
            "然后调用 update_team_task，以 completed 和包含 AUTO_REVIEW_OK 的 summary 写回。"
            "分派后只回复 ASSIGNED_OK。"
        ),
    )
    assignment = await _job_tool_result(
        client, session_id=session_id, job_id=assign_job_id, tool_name="assign_team_task"
    )
    task = await _wait_for_review_completion(
        client,
        control_path=control_path,
        team_id=team_id,
        session_id=session_id,
        reviewer_thread_id=reviewer_thread_id,
        task_id=assignment["task"]["task_id"],
    )
    assert task["assigned_job_id"] == assignment["dispatched_job_id"]
    assert "AUTO_REVIEW_OK" in task["summary"]
    reviewer_tools = await _job_tool_names(
        client, session_id=session_id, job_id=task["assigned_job_id"]
    )
    assert "get_team_board" in reviewer_tools
    assert "update_team_task" in reviewer_tools
    assert target.read_text(encoding="utf-8") == "after\n"
    assert await _session_ids(client) == sessions_before


@pytest.mark.asyncio
async def test_parent_reuses_refined_reviewer_child_without_creating_another(
    client: httpx.AsyncClient,
    e2e_workspace_root_path: str,
) -> None:
    workspace_root = Path(e2e_workspace_root_path)
    target = workspace_root / "team-refined-review.txt"
    target.write_text("draft\n", encoding="utf-8")
    session_id = await _create_session(client, "团队 E2E：复用审查线程")
    sessions_before = await _session_ids(client)
    assert await _child_threads(client, session_id) == []
    team_name = "E2E 复用既有审查成员"
    team_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="create_team",
        prompt=f"只调用 create_team 创建名称为“{team_name}”的团队，成功后只回复 TEAM_OK。",
    )
    board = await _job_tool_result(
        client, session_id=session_id, job_id=team_job_id, tool_name="create_team"
    )
    team_id = board["team_id"]
    control_path = _team_control_path(workspace_root, session_id)
    member_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="create_team_member",
        prompt=(
            f"只调用 create_team_member：team_id={team_id}，role=reviewer，"
            "work_mode=read_only，startup_prompt=确认只读审查角色后只回复 REVIEWER_READY，"
            "instructions=只读审查且禁止修改文件。成功后只回复 MEMBER_OK。"
        ),
    )
    member = await _job_tool_result(
        client, session_id=session_id, job_id=member_job_id, tool_name="create_team_member"
    )
    reviewer_thread_id = member["child_thread_id"]
    children_before = await _child_threads(client, session_id)
    assert len(children_before) == 1
    assert children_before[0]["thread_id"] == reviewer_thread_id
    assert children_before[0]["delegation_id"] is None

    rules_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="assign_team_task",
        prompt=(
            f"只调用 assign_team_task：team_id={team_id}，assignee_thread_id={reviewer_thread_id}，"
            "title=精炼审查规则，phase=review，cycle=1，start_assignee=true，depends_on_task_ids=[]。"
            "description=先调用 get_team_board，记住 RULE_V1：只有目标文件内容精确匹配验收值才通过；"
            "RULE_V2：审查前必须读取团队面板，完成后写回任务状态。接受两条规则后调用 "
            "update_team_task，以 completed 和包含 RULES_READY 的 summary 写回。"
            "分派后只回复 RULES_ASSIGNED。"
        ),
    )
    rules_assignment = await _job_tool_result(
        client, session_id=session_id, job_id=rules_job_id, tool_name="assign_team_task"
    )
    rules_task = await _wait_for_review_completion(
        client,
        control_path=control_path,
        team_id=team_id,
        session_id=session_id,
        reviewer_thread_id=reviewer_thread_id,
        task_id=rules_assignment["task"]["task_id"],
    )
    assert "RULES_READY" in rules_task["summary"]
    await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="apply_patch",
        prompt=(
            "必须真实调用 apply_patch，把 team-refined-review.txt 的唯一一行 draft 改成 final。"
            "不要调用 read_file、glob 或其他工具；成功后只回复 PATCH_OK。"
        ),
    )
    assert target.read_text(encoding="utf-8") == "final\n"
    review_job_id = await _run_required_tool_turn(
        client,
        session_id=session_id,
        required_tool="assign_team_task",
        prompt=(
            f"只调用 assign_team_task：team_id={team_id}，assignee_thread_id={reviewer_thread_id}，"
            "title=使用既有规则复审，phase=review，cycle=2，start_assignee=true，"
            f"depends_on_task_ids=[\"{rules_task['task_id']}\"]。description 必须要求先调用 "
            "get_team_board，核对前一审查规则任务已经 completed，沿用此前 RULE_V1 与 RULE_V2，"
            "读取 team-refined-review.txt，确认内容精确为 final，然后调用 update_team_task，"
            "以 completed 和包含 REUSED_REVIEW_OK 的 summary 写回。分派后只回复 ASSIGNED_OK。"
        ),
    )
    review_tools = await _job_tool_names(
        client, session_id=session_id, job_id=review_job_id
    )
    assert "create_team_member" not in review_tools
    assert "task" not in review_tools
    assignment = await _job_tool_result(
        client, session_id=session_id, job_id=review_job_id, tool_name="assign_team_task"
    )
    task = await _wait_for_review_completion(
        client,
        control_path=control_path,
        team_id=team_id,
        session_id=session_id,
        reviewer_thread_id=reviewer_thread_id,
        task_id=assignment["task"]["task_id"],
    )
    assert "REUSED_REVIEW_OK" in task["summary"]
    assert task["assigned_job_id"] != rules_task["assigned_job_id"]
    assert task["depends_on_task_ids"] == [rules_task["task_id"]]
    reviewer_tools = await _job_tool_names(
        client, session_id=session_id, job_id=task["assigned_job_id"]
    )
    assert "get_team_board" in reviewer_tools
    assert "update_team_task" in reviewer_tools
    children_after = await _child_threads(client, session_id)
    assert {child["thread_id"] for child in children_after} == {reviewer_thread_id}
    assert children_after[0]["delegation_id"] is None
    assert await _session_ids(client) == sessions_before
    assert target.read_text(encoding="utf-8") == "final\n"
