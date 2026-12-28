"""用真实聊天创建定时条件任务，不通过测试接口改钟或触发。"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from tests.e2e.system.agent.live_tools.harness import LiveTools, ToolRun, data
from tests.support.api_helpers import read_llm_request_logs
from tests.support.api_waiters import wait_for_job_done

TASKS = "/api/v1/persistent-tasks"
MINUTE = timedelta(minutes=1)


@pytest.mark.upstream("model", "live_tools", live_only=True)
@pytest.mark.asyncio
async def test_chat_schedules_file_summary(live_tools: LiveTools, e2e_workspace_root_path: str) -> None:
    client = live_tools.client
    session = await live_tools.new_session("定时等待文件并回报摘要")
    messages_path = f"/api/v1/sessions/{session}/messages"
    target = Path(e2e_workspace_root_path) / "test.md"
    decoy = target.with_name("test.pending.md")
    facts = (f"松林-{uuid4().hex[:8]}", f"北港-{uuid4().hex[:8]}")
    target.write_text(target.read_text(encoding="utf-8") + f"\n验收批次：{facts[0]}。交付站点：{facts[1]}。\n",
                      encoding="utf-8")
    # 预留真实创建轮的时限，并在预约前留出至少一个完整检查间隔，能识别忽略开始时间的任务。
    start = datetime.now(UTC).replace(second=0, microsecond=0) + 5 * MINUTE
    second = start + MINUTE
    async with live_tools.exercise(
        session,
        f"开个持久任务，从 UTC {start:%Y-%m-%d %H:%M} 开始，每隔 1 分钟检查工作区根目录的 test.md 是否出现。"
        "如果出现，就读一下这个文件，把内容简要总结发到当前聊天里；发一次就结束。现在不用读，也不要提前发总结。",
    ) as creation:
        tasks = data(await client.get(TASKS, params={"session_id": session}))["items"]
        creation.observed.update(tasks=tasks, starts_at=start.isoformat())
        assert len(tasks) == 1, tasks
        task = tasks[0]
        assert task["lifecycle"] == "active" and task["configuration"] is not None, task
        before = data(await client.get(messages_path))["items"]
        assert not any(fact in message["content"] for message in before for fact in facts)
        runs_path = f"{TASKS}/{task['task_id']}/runs"

        async def runs() -> list[dict]:
            rows = data(await client.get(runs_path))["items"]
            creation.observed["scheduled_runs"] = rows
            assert all(row["trigger_type"] in {"interval", "cron"} and not row["check_only"] for row in rows), rows
            assert not any(row["phase"] in {"failed", "suppressed", "skipped"} for row in rows), rows
            return rows

        def scheduled(row: dict) -> datetime:
            return datetime.fromisoformat(row["scheduled_for"])

        def has_action(row: dict) -> bool:
            return row["delivery"] is not None or row["phase"] == "delivering"

        # 目标已存在时不能提前执行；到第一个检查点时只剩近名文件。
        hide_at = start - timedelta(seconds=5)
        assert datetime.now(UTC) <= hide_at - MINUTE, "创建太晚，无法验证预约前曾有完整检查间隔"
        while datetime.now(UTC) < hide_at:
            assert not any(map(has_action, await runs()))
            await asyncio.sleep(max(0, min(2, (hide_at - datetime.now(UTC)).total_seconds())))
        target.rename(decoy)
        async with asyncio.timeout((second - datetime.now(UTC)).total_seconds() - 3):
            while True:
                rows = await runs()
                assert not any(map(has_action, rows)), rows
                checks = [row for row in rows if scheduled(row) >= start and row["phase"] == "checked"]
                if checks:
                    assert len(checks) == 1, checks
                    missed = checks[0]
                    assert missed["decision"]["decision"] == "wait", missed
                    break
                await asyncio.sleep(1)
        assert data(await client.get(messages_path))["items"] == before, "缺件时不应出现新聊天消息"

        decoy.rename(target)
        creation.observed["file_restored_at"] = datetime.now(UTC).isoformat()
        async with asyncio.timeout(75):
            while True:
                rows = await runs()
                actions = list(filter(has_action, rows))
                assert all(scheduled(row) >= second for row in actions), actions
                if actions and actions[0]["delivery"]:
                    assert len(actions) == 1, actions
                    matched = actions[0]
                    assert scheduled(matched) - scheduled(missed) == MINUTE, (missed, matched)
                    break
                await asyncio.sleep(1)

        receipt = matched["delivery"]
        assert receipt["state"] == "accepted" and receipt["job_id"] and receipt["execution_id"], receipt
        summary_run = ToolRun(session, job_id=receipt["job_id"])
        job = await wait_for_job_done(client, receipt["job_id"], max_attempts=125)
        summary_run.logs = [row for row in await read_llm_request_logs(client, session)
                            if row["job_id"] == receipt["job_id"]]
        creation.observed["summary_execution"] = summary_run.evidence()
        assert any(row["upstream"].get("attempts") for row in summary_run.logs), "摘要没有对应的真实模型调用"
        model_input = json.dumps([row["request"]["messages"] for row in summary_run.logs], ensure_ascii=False)
        assert all(fact in model_input for fact in facts), "实际摘要执行未收到文件事实"
        # 通过实际 Transcript 历史查询，而非把建任务回复或模型调用日志当成用户可见结果。
        history = data(await client.post(f"/api/v1/sessions/{session}/threads/{job['thread_id']}/history",
                                         json={"direction": "tail", "include": ["user", "final_response"]}))
        turns = [row for row in history["items"] if row["execution_id"] == receipt["execution_id"]]
        assert len(turns) == 1 and turns[0]["job_id"] == receipt["job_id"], turns
        summary = turns[0]["final_response"]
        creation.observed["summary"] = summary
        assert all(fact in summary for fact in facts), summary
        # 不限定用 after_delivery 结束，还是通过匹配策略保证不重复回报。
        quiet_until = scheduled(matched) + MINUTE + timedelta(seconds=5)
        while True:
            assert [row["run_id"] for row in await runs() if has_action(row)] == [matched["run_id"]]
            if datetime.now(UTC) >= quiet_until:
                break
            await asyncio.sleep(2)
