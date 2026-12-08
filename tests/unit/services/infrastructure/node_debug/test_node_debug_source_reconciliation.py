'''Node Debug 源码对账模块的分支覆盖单元测试。

直接构造 NodeDebugSourceReconciliation，注入记录型假 command 回调和假
append_action，精确打靶 Inspector 失效清理、源码变化标记、pending 分支和
relocation 兜底文案，不依赖真实 Inspector 进程。
'''

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core import failures
from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugConfigurationDTO,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    portable_breakpoint,
)
from app.services.infrastructure.node_debug.breakpoint.source_reconciliation import (
    NodeDebugSourceReconciliation,
)
from app.services.infrastructure.node_debug.configuration.configuration_factory import (
    NodeDebugConfigurationFactory,
)
from app.services.infrastructure.node_debug.configuration.configuration_registry import (
    NodeDebugConfigurationRegistry,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.session.session_state import (
    NodeDebugSessionState,
)
from tests.support.node_debug_dependencies import TEST_THREAD_ID, node_debug_file_paths

_SESSION_ID = 'ses_019b9eda5cc6769489eea0a333326f77'
_THREAD_ID = TEST_THREAD_ID
_CONFIGURATION_ID = 'dbgcfg_' + '1' * 32


@dataclass(slots=True)
class CommandCall:
    '''一次假 command 调用记录。'''

    runtime: NodeDebugRuntime
    method: str
    params: dict[str, object] | None


@dataclass(slots=True)
class ActionRecord:
    '''一次假 append_action 记录。'''

    runtime: NodeDebugRuntime
    action: str
    message: str
    actor: str
    result: str


class RecordingCommand:
    '''记录调用的方法名与参数，并可按方法名抛出异常。'''

    def __init__(self, *, failing_methods: set[str] | None = None) -> None:
        self.calls: list[CommandCall] = []
        self.failing_methods: set[str] = failing_methods or set()
        self.failure: Exception | None = None

    async def __call__(
        self,
        runtime: NodeDebugRuntime,
        method: str,
        params: dict[str, object] | None = None,
    ) -> dict[str, object]:
        self.calls.append(CommandCall(runtime, method, params))
        if method in self.failing_methods:
            if self.failure is not None:
                raise self.failure
            raise RuntimeError(f'{method} 调用失败')
        return {}

    @property
    def methods(self) -> list[str]:
        return [call.method for call in self.calls]


class RecordingActionAppender:
    '''记录动作名、文案、actor 与 result。'''

    def __init__(self) -> None:
        self.records: list[ActionRecord] = []

    def __call__(
        self,
        runtime: NodeDebugRuntime,
        action: str,
        message: str,
        *,
        actor: str = 'human',
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        extension_catalog_binding: object = None,
        result: str = 'success',
    ) -> None:
        self.records.append(
            ActionRecord(runtime, action, message, actor, result)
        )

    def actions(self) -> list[str]:
        return [record.action for record in self.records]

    def find(self, action: str) -> ActionRecord:
        for record in self.records:
            if record.action == action:
                return record
        raise AssertionError(f'未找到动作 {action}，实际为 {self.actions()}')


@dataclass(slots=True)
class PersistCall:
    session_id: str
    thread_id: str


class RecordingSessionState(NodeDebugSessionState):
    '''在真实会话状态之上记录 pending 与持久化写入。'''

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.persist_calls: list[PersistCall] = []
        self.pending_action_calls: list[tuple[str, str, str, str, str]] = []

    def write_session_manifest(self, session_id: str, thread_id: str) -> None:
        self.persist_calls.append(PersistCall(session_id, thread_id))

    def append_pending_action(
        self,
        session_id: str,
        thread_id: str,
        action: str,
        message: str,
        *,
        actor: str,
        tool_name: str | None = None,
        tool_call_id: str | None = None,
        extension_catalog_binding: object = None,
        result: str = 'success',
    ) -> None:
        self.pending_action_calls.append((session_id, thread_id, action, message, actor))
        super().append_pending_action(
            session_id,
            thread_id,
            action,
            message,
            actor=actor,  # type: ignore[arg-type]
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            extension_catalog_binding=extension_catalog_binding,  # type: ignore[arg-type]
            result=result,  # type: ignore[arg-type]
        )


def _breakpoint(
    *,
    path: str,
    line: int = 2,
    source_digest: str | None,
    relocation_status: str = 'current',
    relocation_message: str | None = None,
    breakpoint_id: str = 'node-bp-source',
    source_line: str | None = 'const value = 1;',
) -> NodeDebugBreakpointDTO:
    return NodeDebugBreakpointDTO(
        breakpoint_id=breakpoint_id,
        path=path,
        line=line,
        original_line=line,
        source_line=source_line,
        source_digest=source_digest,
        relocation_status=relocation_status,  # type: ignore[arg-type]
        relocation_message=relocation_message,
        created_at=datetime.now(UTC),
    )


def _configuration(point: NodeDebugBreakpointDTO) -> NodeDebugConfigurationDTO:
    now = datetime.now(UTC)
    return NodeDebugConfigurationDTO(configuration_id=_CONFIGURATION_ID, name="配置",
        script_path="entry.mjs", breakpoints=[portable_breakpoint(point)], created_at=now, updated_at=now)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path: Path, text: str) -> str:
    path.write_text(text, encoding='utf-8')
    return _digest(path)


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    root = tmp_path / 'workspace'
    root.mkdir()
    return root


@pytest.fixture
def entry_source(workspace_root: Path) -> Path:
    source = workspace_root / 'entry.mjs'
    _write(source, 'const answer = 42;\nconsole.log(answer);\n')
    return source


@pytest.fixture
def session_state(workspace_root: Path) -> RecordingSessionState:
    registry = NodeDebugConfigurationRegistry(
        store=None,
        configuration_factory=NodeDebugConfigurationFactory(
            file_paths=node_debug_file_paths(workspace_root),
        ),
    )
    return RecordingSessionState(configuration_registry=registry, runtimes={})


@pytest.fixture
def command() -> RecordingCommand:
    return RecordingCommand()


@pytest.fixture
def appender() -> RecordingActionAppender:
    return RecordingActionAppender()


@pytest.fixture
def reconciler(
    workspace_root: Path,
    session_state: RecordingSessionState,
    command: RecordingCommand,
    appender: RecordingActionAppender,
) -> NodeDebugSourceReconciliation:
    return NodeDebugSourceReconciliation(
        file_paths=node_debug_file_paths(workspace_root),
        session_state=session_state,
        command=command,
        append_action=appender,
    )


def _runtime(
    workspace_root: Path,
    *,
    status: str = 'running',
    breakpoints: list[NodeDebugBreakpointDTO] | None = None,
    inspector_ids: dict[str, str] | None = None,
    socket: object | None = None,
) -> NodeDebugRuntime:
    runtime = NodeDebugRuntime(
        session_id=_SESSION_ID,
        thread_id=_THREAD_ID,
        configuration_id=_CONFIGURATION_ID,
        workspace_root=workspace_root,
        script_path=workspace_root / 'entry.mjs',
        relative_script_path='entry.mjs',
        status=status,  # type: ignore[arg-type]
    )
    runtime.breakpoints = {
        item.breakpoint_id: item for item in (breakpoints or [])
    }
    runtime.inspector_breakpoint_ids = dict(inspector_ids or {})
    runtime.inspector.socket = socket  # type: ignore[assignment]
    return runtime


@pytest.mark.parametrize("location", [
    "/private/breakpoint-cleanup-secret", r"C:\private\breakpoint-cleanup-secret",
    r"\\server\private\breakpoint-cleanup-secret",
], ids=["posix", "drive", "unc"])
@pytest.mark.parametrize("sink_fails", [False, True])
async def test_breakpoint_invalidation_failure_degrades_without_blocking(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    session_state: RecordingSessionState,
    command: RecordingCommand,
    appender: RecordingActionAppender,
    location: str, sink_fails: bool, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Inspector 清理失败时降级为 error 动作，且不阻断后续持久化。"""
    # 断点锚定的摘要与磁盘不一致，触发 pending_update 失效。
    stale = _breakpoint(path="entry.mjs", source_digest="stale-digest")
    runtime = _runtime(
        workspace_root,
        status="running",
        breakpoints=[stale],
        inspector_ids={stale.breakpoint_id: "inspector-bp-1"},
        socket=object(),
    )
    command.failing_methods.add("Debugger.removeBreakpoint")
    original = PermissionError(13, "清理原生断点失败；" + "完整诊断" * 80, location)
    command.failure = original
    if sink_fails:
        def failed_sink(*args: object, **kwargs: object) -> None:
            raise OSError("日志sink失败 /private/breakpoint-log-secret")

        monkeypatch.setattr(failures.logger, "error", failed_sink)

    with caplog.at_level(logging.ERROR):
        await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    assert command.methods == ["Debugger.removeBreakpoint"]
    assert command.calls[0].params == {"breakpointId": "inspector-bp-1"}
    failure = appender.find("breakpoint_invalidation_failed")
    assert failure.actor == "system"
    assert failure.result == "error"
    expected = (
        f"清理失效 Inspector 断点失败: session_id={_SESSION_ID}, thread_id={_THREAD_ID}, "
        f"breakpoint_id={stale.breakpoint_id}: stage=node-debug-breakpoint-invalidation, "
        "error=PermissionError, errno=13"
    )
    assert failure.message == expected + (", diagnostic_sink_error=OSError" if sink_fails else "")
    assert "breakpoint-cleanup-secret" not in failure.message
    assert "breakpoint-log-secret" not in failure.message
    if sink_fails:
        assert any("breakpoint-log-secret" in note for note in original.__notes__)
    else:
        assert sum(str(original) in record.getMessage() for record in caplog.records) == 1
    # 失效清理失败不能阻断后续流程：断点对账动作与持久化都照常进行。
    assert "breakpoint_reconciled" in appender.actions()
    assert (
        runtime.breakpoints[stale.breakpoint_id].relocation_status == "pending_update"
    )
    assert runtime.inspector_breakpoint_ids == {}
    assert session_state.persist_calls == [
        PersistCall(_SESSION_ID, _THREAD_ID)
    ]
    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)
    assert command.methods == ["Debugger.removeBreakpoint"]
    assert appender.actions().count("breakpoint_invalidation_failed") == 1


async def test_invalidated_breakpoint_without_inspector_id_is_not_removed(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    command: RecordingCommand,
    appender: RecordingActionAppender,
) -> None:
    """失效断点在运行时没有 Inspector 绑定 id 时不得调用 removeBreakpoint。"""
    stale = _breakpoint(path="entry.mjs", source_digest="stale-digest")
    runtime = _runtime(
        workspace_root,
        status="running",
        breakpoints=[stale],
        socket=object(),
    )

    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    assert (
        runtime.breakpoints[stale.breakpoint_id].relocation_status == "pending_update"
    )
    assert command.calls == []
    assert "breakpoint_invalidation_failed" not in appender.actions()
    assert "breakpoint_reconciled" in appender.actions()


async def test_relocation_message_falls_back_to_default_text(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    appender: RecordingActionAppender,
) -> None:
    """relocation_message 为空时回退为默认位置文案。"""
    # 首次锚定：没有摘要和源码行，anchor_breakpoint 不产生 relocation_message。
    unanchored = _breakpoint(
        path="entry.mjs",
        source_digest=None,
        breakpoint_id="node-bp-anchor",
        source_line=None,
    )
    runtime = _runtime(workspace_root, status="running", breakpoints=[unanchored])

    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    reconciled = appender.find("breakpoint_reconciled")
    assert reconciled.message == "断点状态已更新: entry.mjs:2"
    assert reconciled.actor == "system"
    assert reconciled.result == "success"
    assert (
        runtime.breakpoints[unanchored.breakpoint_id].source_line
        == "console.log(answer);"
    )


async def test_missing_inspector_socket_skips_breakpoint_removal(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    command: RecordingCommand,
    appender: RecordingActionAppender,
) -> None:
    """inspector.socket 为 None 时应跳过 removeBreakpoint 调用。"""
    stale = _breakpoint(path="entry.mjs", source_digest="stale-digest")
    runtime = _runtime(
        workspace_root,
        status="running",
        breakpoints=[stale],
        inspector_ids={stale.breakpoint_id: "inspector-bp-1"},
        socket=None,
    )

    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    assert command.calls == []
    assert "breakpoint_invalidation_failed" not in appender.actions()
    assert runtime.inspector_breakpoint_ids == {}
    assert (
        runtime.breakpoints[stale.breakpoint_id].relocation_status == "pending_update"
    )


async def test_source_change_marks_restart_and_appends_action(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    session_state: RecordingSessionState,
    appender: RecordingActionAppender,
) -> None:
    """活跃运行时的磁盘源码变化应置位 requires_restart 并追加 source_changed。"""
    runtime = _runtime(workspace_root, status="paused")
    runtime.loaded_source_digests = {"entry.mjs": "digest-at-launch"}

    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    assert runtime.requires_restart is True
    assert runtime.source_changed_paths == {"entry.mjs"}
    changed = appender.find("source_changed")
    assert changed.message == (
        "磁盘源码已变化，相关断点已失效；如需运行新源码可重启调试: entry.mjs"
    )
    assert changed.actor == "system"
    assert changed.result == "success"
    assert session_state.persist_calls == [
        PersistCall(_SESSION_ID, _THREAD_ID)
    ]


async def test_second_reconcile_does_not_repeat_source_changed_action(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    session_state: RecordingSessionState,
    appender: RecordingActionAppender,
) -> None:
    """源码已标记过时二次对账不得重复追加 source_changed。"""
    runtime = _runtime(workspace_root, status="starting")
    runtime.loaded_source_digests = {"entry.mjs": "digest-at-launch"}

    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)
    await reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, None)

    assert appender.actions().count("source_changed") == 1
    assert len(session_state.persist_calls) == 1
    assert runtime.source_changed_paths == {"entry.mjs"}


async def test_idle_observation_reads_configuration_and_records_anchor_update(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    session_state: RecordingSessionState,
    appender: RecordingActionAppender,
) -> None:
    """runtime 为 None 时对账待安装断点并写入 pending 动作。"""
    unanchored = _breakpoint(
        path="entry.mjs",
        source_digest=None,
        breakpoint_id="node-bp-pending",
        source_line=None,
    )
    configuration = _configuration(unanchored)
    stored = await reconciler.reconcile(_SESSION_ID, _THREAD_ID, None, configuration)

    assert stored[0].line == 2
    assert stored[0].source_line == "console.log(answer);"
    assert session_state.pending_action_calls == [
        (
            _SESSION_ID,
            _THREAD_ID,
            "breakpoint_reconciled",
            "断点状态已更新: entry.mjs:2",
            "system",
        )
    ]
    assert appender.records == []
    assert session_state.persist_calls == []


async def test_source_digests_cover_script_and_breakpoints(
    workspace_root: Path,
    entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
) -> None:
    """source_digests 汇总脚本与全部断点源码的当前摘要。"""
    other = workspace_root / "helper.mjs"
    other_digest = _write(other, "export const helper = 1;\n")
    entry_digest = _digest(entry_source)
    missing = _breakpoint(
        path="gone.mjs", source_digest=None, breakpoint_id="node-bp-missing"
    )
    runtime = _runtime(
        workspace_root,
        status="running",
        breakpoints=[
            _breakpoint(path="helper.mjs", source_digest=other_digest),
            missing,
        ],
    )

    assert reconciler.observe_sources(list(runtime.breakpoints.values()), (runtime.relative_script_path,))[1] == {
        "entry.mjs": entry_digest,
        "helper.mjs": other_digest,
        "gone.mjs": None,
    }


@pytest.mark.parametrize("live", [False, True])
async def test_source_observation_yields_and_settles_before_unlock(
    workspace_root: Path, entry_source: Path,
    reconciler: NodeDebugSourceReconciliation,
    session_state: RecordingSessionState,
    monkeypatch: pytest.MonkeyPatch, live: bool,
) -> None:
    """慢读源码不占用事件循环；取消后须结算读取才能释放状态锁。"""
    started, release = threading.Event(), threading.Event()
    observe = reconciler.observe_sources

    def slow_observe(
        breakpoints: list[NodeDebugBreakpointDTO], loaded_paths: Iterable[str],
    ) -> tuple[list[NodeDebugBreakpointDTO], dict[str, str | None]]:
        started.set()
        assert release.wait(2)
        return observe(breakpoints, loaded_paths)

    monkeypatch.setattr(reconciler, "observe_sources", slow_observe)
    breakpoint = _breakpoint(path="entry.mjs", source_digest="stale")
    runtime = _runtime(workspace_root, breakpoints=[breakpoint]) if live else None
    configuration = _configuration(breakpoint) if not live else None
    reading = asyncio.create_task(reconciler.reconcile(_SESSION_ID, _THREAD_ID, runtime, configuration))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        reading.cancel()
        await asyncio.sleep(0)
        assert not reading.done()
        if runtime is not None:
            assert runtime.state_lock.locked()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await reading
    assert session_state.persist_calls == []
    if runtime is not None:
        assert not runtime.state_lock.locked()
        assert list(runtime.breakpoints.values()) == [breakpoint]
    else:
        assert configuration.breakpoints == [portable_breakpoint(breakpoint)]


async def test_runtime_staleness_cannot_invalidate_current_configuration(
    workspace_root: Path, entry_source: Path, reconciler: NodeDebugSourceReconciliation,
) -> None:
    current = _breakpoint(path="entry.mjs", source_digest=_digest(entry_source), source_line="console.log(answer);")
    stale_runtime = current.model_copy(update={"relocation_status": "pending_update", "relocation_message": "需要重启"})
    for session_id, thread_id in [(_SESSION_ID, _THREAD_ID), (None, None)]:
        runtime = _runtime(workspace_root, breakpoints=[stale_runtime])
        runtime.loaded_source_digests = {"entry.mjs": "旧源码"}
        configuration = _configuration(current)

        observed = await reconciler.reconcile(session_id, thread_id, runtime, configuration)

        assert observed == [current]
        assert runtime.requires_restart
        assert runtime.breakpoints[current.breakpoint_id] == stale_runtime
