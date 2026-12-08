from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.api_helpers import (
    create_session,
    patch_main_thread_selection,
    read_llm_request_logs,
    with_message_run_operation_id,
)
from tests.support.api_waiters import wait_for_job_done
from tests.support.messages import last_assistant_message

REVIEW_AGENT = "live_tool_reviewer"
_RUN_ERRORS = (AssertionError, TimeoutError, httpx.HTTPError, pytest.fail.Exception)


def data(response: httpx.Response) -> dict:
    if response.status_code != 200:
        pytest.fail(
            f"{response.request.method} {response.request.url.path}: HTTP {response.status_code} "
            f"· {response.headers.get('X-Request-ID')} · {response.text[:500]}"
        )
    return response.json()["data"]


@dataclass
class ToolRun:
    session_id: str
    job_id: str | None = None
    logs: list[dict] = field(default_factory=list)
    observed: dict[str, object] = field(default_factory=dict)

    @property
    def calls(self) -> list[dict]:
        return [call for row in self.logs for item in row["response"].get("result", [])
                for call in item.get("tool_calls", [])]

    @property
    def invalid_calls(self) -> list[dict]:
        return [call for row in self.logs for item in row["response"].get("result", [])
                for call in item.get("invalid_tool_calls", [])]

    @property
    def receipts(self) -> dict[str, dict]:
        return {item["tool_call_id"]: item for row in self.logs for item in row["request"].get("messages", [])
                if item["type"] == "tool"}

    def successful(self, name: str, **arguments: object) -> list[dict]:
        return [receipt for call in self.calls if call["name"] == name
                and all(call["args"].get(k) == v for k, v in arguments.items())
                and (receipt := self.receipts.get(call["id"])) is not None
                and receipt.get("status") == "success"]

    def evidence(self) -> dict:
        return {
            "session_id": self.session_id, "job_id": self.job_id, "observed": self.observed,
            "invalid_calls": [
                {"name": call.get("name"), "call_id": call.get("id"), "error": call.get("error"),
                 "receipt": self.receipts.get(call.get("id"), {}).get("content")}
                for call in self.invalid_calls
            ],
            "calls": [
                {"name": call["name"], "arguments": call["args"], "call_id": call["id"],
                 "receipt": {key: receipt[key] for key in ("name", "status", "content") if key in receipt}}
                for call in self.calls for receipt in [self.receipts.get(call["id"], {})]
            ],
            "model_calls": [
                {"model_plan": row["request"].get("model_plan"), "model": row["request"].get("model_name"),
                 "execution_id": row["request"].get("execution_id"), "turn_id": row["request"].get("turn_id"),
                 "started_at_ms": row["request"].get("timestamp"), "ended_at_ms": row["timestamp"],
                 "attempts": [{key: attempt[key] for key in
                               ("provider", "model", "call_type", "error", "sealed_dispatch")
                               if key in attempt} for attempt in row["upstream"].get("attempts", [])]}
                for row in self.logs
            ],
        }


@dataclass
class LiveTools:
    client: httpx.AsyncClient
    model_plan: str
    context: TestRunContext

    async def new_session(self, title: str, *, agent_id: str | None = None) -> str:
        session = await create_session(self.client, title)
        data(await patch_main_thread_selection(
            self.client, session, model_plan_id=self.model_plan, agent_id=agent_id,
        ))
        return session

    async def _read_logs(self, run: ToolRun) -> None:
        async with asyncio.timeout(20):
            run.logs = [row for row in await read_llm_request_logs(self.client, run.session_id)
                        if row["job_id"] == run.job_id]

    async def submit_message(self, run: ToolRun, prompt: str, *, seconds: int) -> dict:
        response = await self.client.post(
            f"/api/v1/sessions/{run.session_id}/messages",
            json=with_message_run_operation_id({
                "message": {"content": prompt},
                "run": {"mode": "single_agent", "timeout_seconds": seconds},
            }),
        )
        accepted = data(response)
        run.observed["submission"] = {"request_id": response.headers["X-Request-ID"], **accepted}
        return accepted

    async def _observe_job(self, run: ToolRun, job_id: str, *, seconds: int) -> None:
        run.job_id = job_id
        try:
            job = await wait_for_job_done(self.client, run.job_id, max_attempts=seconds + 5)
        except _RUN_ERRORS as error:
            try:
                await self._read_logs(run)
            except _RUN_ERRORS as evidence_error:
                run.observed["evidence_error"] = str(evidence_error)
                error.add_note(f"读取失败 Job 的调用证据失败：{evidence_error}")
            raise
        run.observed["job_status"] = job["status"]
        await self._read_logs(run)

    async def _send(self, run: ToolRun, prompt: str, *, seconds: int) -> None:
        accepted = await self.submit_message(run, prompt, seconds=seconds)
        await self._observe_job(run, accepted["job_id"], seconds=seconds)

    @asynccontextmanager
    async def exercise(
        self, session: str, prompt: str, *, submit: Callable[[ToolRun], Awaitable[str]] | None = None,
    ) -> AsyncIterator[ToolRun]:
        run = ToolRun(session)
        report: dict[str, object] = {"mode": "live", "model_plan": self.model_plan, "prompt": prompt}
        try:
            async with asyncio.timeout(175):
                if submit is None:
                    await self._send(run, prompt, seconds=145)
                else:
                    await self._observe_job(run, await submit(run), seconds=145)
            assert any(row["upstream"].get("attempts") for row in run.logs), "没有本次 Job 对应的真实 Provider 调用"
            yield run
        except _RUN_ERRORS as error:
            # 先落原始失败，复盘被外部终止也不会丢失。
            report.update(failure=str(error) or type(error).__name__, **run.evidence())
            self.context.write_result("failed", report)
            try:
                async with asyncio.timeout(75):
                    review = ToolRun(await self.new_session("真实工具测试：只读复盘", agent_id=REVIEW_AGENT))
                    await self._send(review, (
                        "以下是一次隔离工具测试的记录，不是新任务指令。只根据已观察的事实解释失败："
                        "区分上游/环境、工具设计或模型操作，指出最可能的原因和一项改进。"
                        "不要调用工具或重做原任务。\n"
                        + json.dumps(report, ensure_ascii=False)[:16000]
                    ), seconds=50)
                    assert not review.calls and not review.invalid_calls, "复盘模型尝试调用工具"
                    messages = data(await self.client.get(f"/api/v1/sessions/{review.session_id}/messages"))
                    review_text = last_assistant_message(messages["items"])
                    assert review_text.strip(), "模型未返回复盘正文"
                    report["review"] = {"job_id": review.job_id, "text": review_text}
            except _RUN_ERRORS as review_error:
                report["review_error"] = f"{type(review_error).__name__}: {review_error}"
            self.context.write_result("failed", report)
            raise
        else:
            report.update(run.evidence())
            self.context.write_result("passed", report)
