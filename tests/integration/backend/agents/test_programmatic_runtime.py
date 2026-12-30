"""在真实 Monty 子进程中验证边界、资源回收与宿主调用隔离。"""

import asyncio
import json
from contextlib import AsyncExitStack

import psutil
import pytest

from app.agents.tools import programmatic_runtime as runtime
from app.agents.tools.programmatic_runtime import (
    ProgramError,
    ProgramInterrupted,
    ProgramPool,
    execute_program,
)
from app.core.process_exit import wait_process_exit


@pytest.fixture
async def pool():
    value = ProgramPool()
    try:
        yield value
    finally:
        await value.close()


async def unexpected(name, arguments):
    raise AssertionError(f"不可派发: {name} {arguments}")


async def test_monty_methods_json_gather_and_sequential_uri(pool):
    calls = []

    async def dispatch(name, arguments):
        calls.append((name, arguments))
        if name == "find":
            return {"status": "succeeded", "result": {"uri": "backyard-file://owner/" + arguments["key"]}}
        return {"status": "error", "error": "revoked"}

    result = await execute_program("""
import asyncio
import json
found = await asyncio.gather(*[call("find", {"key": k}) for k in ["b", "a"]])
uris = sorted([item["result"].get("uri") for item in found])
last = await call("read", {"uri": uris[0]})
keys = sorted(last.keys())
json.dumps([len(found), str(type(uris)), repr(keys), f"{last['status']}:{last.get('error')}"])
""", pool=pool, dispatch=dispatch)
    assert json.loads(result) == [2, "<class 'list'>", "['error', 'status']", "error:revoked"]
    assert calls == [("find", {"key": "b"}), ("find", {"key": "a"}), ("read", {"uri": "backyard-file://owner/a"})]


async def test_checkout_cancellation_fresh_session_idle_and_shutdown(pool, monkeypatch):
    monkeypatch.setattr(runtime, "IDLE_SECONDS", 0.1)
    async with AsyncExitStack() as cleanup:
        sessions = [await cleanup.enter_async_context(pool.checkout()) for _ in range(4)]
        pids = {session.worker_pid for session in sessions}
        assert len(pids) == 4
        await sessions[0].feed_run("private = 'first'")
        blocked = asyncio.create_task(execute_program("1", pool=pool, dispatch=unexpected))
        await asyncio.sleep(0.05)
        assert not blocked.done()
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked
    for _ in range(4):
        with pytest.raises(ProgramError, match="NameError"):
            await execute_program("private", pool=pool, dispatch=unexpected)
    async with asyncio.timeout(6):
        await asyncio.gather(*(wait_process_exit(pid) for pid in pids))
    async with pool.checkout() as session:
        restarted = session.worker_pid
        assert restarted not in pids
    await pool.close()
    assert not psutil.pid_exists(restarted)
    with pytest.raises(ProgramError, match="关闭"):
        await execute_program("1", pool=pool, dispatch=unexpected)


async def test_sandbox_rejects_host_access_and_syntax_before_dispatch(pool, tmp_path, monkeypatch):
    secret = tmp_path / "not_a_builtin.py"
    secret.write_text("value = 'local'", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for code in (f"open({str(secret)!r}).read()", "import not_a_builtin", "import socket",
                 "import os\nos.getenv('HOME')", "import subprocess", "import sys\nsys.path",
                 "await call('write', {})\nif :", "await call('run_code', {})"):
        with pytest.raises(ProgramError):
            await execute_program(code, pool=pool, dispatch=unexpected)
    assert secret.read_text() == "value = 'local'"


async def test_independent_limits(pool, monkeypatch, capsys):
    async def dispatch(name, arguments):
        return {"content": "x" * arguments["size"]}

    assert await execute_program("v = await call('read', {'size':300000})\nlen(v['content'])",
                                 pool=pool, dispatch=dispatch) == 300000
    for code, error in [
        ("1" * 32001, "源码"),
        ("'x' * 100000000", "MemoryError"),
        ("while True: pass", "TimeoutError"),
        ("print('sensitive' * 2000)", "MemoryError"),
        ("'中' * 90000", "返回值"),
        ("await call('read', {'size':2100000})", "子调用结果"),
        ("await call('read', {'unused':'x'*2100000})", "子调用参数"),
        ("for i in range(5):\n    x = await call('read', {'size':1800000})", "累计中间"),
    ]:
        with pytest.raises(ProgramError, match=error):
            await execute_program(code, pool=pool, dispatch=dispatch)
    assert "sensitive" not in capsys.readouterr().out

    async def wait(*_):
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "MAX_TOTAL_SECONDS", .1)
    with pytest.raises(ProgramError, match="总等待"):
        await execute_program("await call('wait', {})", pool=pool, dispatch=wait)


async def test_worker_lost_with_host_call_in_flight(pool):
    entered, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def dispatch(name, args):
        calls.append(name)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    run = asyncio.create_task(execute_program("await call('blocked', {})\nawait call('late', {})",
                                              pool=pool, dispatch=dispatch))
    await asyncio.wait_for(entered.wait(), 5)
    child, = (p for p in psutil.Process().children() if p.name() in {"monty", "monty.exe"})
    child.kill()
    with pytest.raises(ProgramInterrupted):
        await asyncio.wait_for(run, 5)
    assert cancelled.is_set() and calls == ["blocked"]
    assert await execute_program("21 * 2", pool=pool, dispatch=unexpected) == 42


async def test_unawaited_and_cancelled_calls_do_not_outlive_parent(pool):
    writes = []
    entered = asyncio.Event()

    async def dispatch(name, args):
        entered.set()
        await asyncio.sleep(.05)
        writes.append(name)
        return {}

    await execute_program("call('dangling', {})\n0", pool=pool, dispatch=dispatch)
    with pytest.raises(ProgramError):
        await execute_program("call('early_error', {})\nraise ValueError('stop')", pool=pool, dispatch=dispatch)
    entered.clear()
    running = asyncio.create_task(execute_program("await call('cancelled', {})", pool=pool, dispatch=dispatch))
    await asyncio.wait_for(entered.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.sleep(.1)
    assert not writes
