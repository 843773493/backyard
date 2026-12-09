from __future__ import annotations

import asyncio
import errno
import hashlib
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugConfigurationCreateRequest,
    NodeDebugSetBreakpointActionRequest,
    NodeDebugSetBreakpointParams,
    NodeDebugUpdateBreakpointActionRequest,
    NodeDebugUpdateBreakpointParams,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.node_debug.breakpoint.breakpoints import (
    BreakpointSource,
)
from app.services.infrastructure.node_debug.runtime_state import NodeDebugRuntime
from app.services.infrastructure.node_debug.service import NodeDebugService
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from configs.installer import install_workspace_configuration
from tests.support.canonical_id_at import thread_id_at
from tests.support.node_debug_dependencies import (
    TEST_THREAD_ID,
    node_debug_file_paths,
    permissive_node_debug_session_admission,
)

_CHILD_THREAD_ID = thread_id_at(datetime(2026, 10, 4, tzinfo=UTC))


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    install_workspace_configuration(workspace_root=root)
    return root


class _SessionCatalogResolverStub:
    def __init__(self, session_root: Path) -> None:
        self._session_root = session_root

    def resolve_session_node(self, session_id: str) -> Path:
        path = self._session_root / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def get_node(self, node_id: str) -> object:
        raise KeyError(node_id)

    def main_thread_id(self, session_id: str) -> str:
        return TEST_THREAD_ID

    def resolve_thread_node(self, session_id: str, thread_id: str) -> Path:
        path = self._session_root / session_id / "threads" / thread_id
        path.mkdir(parents=True, exist_ok=True)
        return path


def _breakpoint(path: str, line: int) -> NodeDebugBreakpointDTO:
    return NodeDebugBreakpointDTO(
        breakpoint_id="node-bp-test",
        path=path,
        line=line,
        original_line=line,
        created_at=datetime.now(UTC),
    )


class _BlockingPluginRun:
    process_instance_id = "op_" + "6" * 32

    def __init__(self) -> None:
        self.stop_called = asyncio.Event()
        self.release_stop = asyncio.Event()
        self.exited = False

    async def stop(self) -> dict[str, object]:
        self.stop_called.set()
        await self.release_stop.wait()
        self.exited = True
        return await self.status()

    async def status(self) -> dict[str, object]:
        return {"run_id": "op_stop", "process_instance_id": self.process_instance_id,
                "status": "exited" if self.exited else "running", "exit_code": 0}

    async def close(self) -> None:
        assert self.exited


def test_breakpoint_becomes_invalid_after_lines_are_inserted(tmp_path: Path) -> None:
    source = tmp_path / "worker.mjs"
    source.write_text(
        "export function compute(value) {\n  const doubled = value * 2;\n  return doubled;\n}\n",
        encoding="utf-8",
    )
    anchored = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).anchor(_breakpoint("worker.mjs", 2))

    source.write_text(
        "// 新增说明\nconst offset = 0;\nexport function compute(value) {\n  const doubled = value * 2;\n  return doubled + offset;\n}\n",
        encoding="utf-8",
    )
    invalidated = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).reconcile(anchored)

    assert invalidated.line == 2
    assert invalidated.original_line == 2
    assert invalidated.relocation_status == "pending_update"
    assert invalidated.relocation_message is not None
    assert "未自动重定位" in invalidated.relocation_message
    assert invalidated.verified is False


def test_invalidated_breakpoint_does_not_auto_recover(tmp_path: Path) -> None:
    source = tmp_path / "worker.mjs"
    source.write_text("const value = 1;\nrun(value);\n", encoding="utf-8")
    anchored = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).anchor(_breakpoint("worker.mjs", 2))

    source.write_text("// changed\nconst value = 1;\nrun(value);\n", encoding="utf-8")
    invalidated = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).reconcile(anchored)
    restored = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).reconcile(invalidated)

    assert restored == invalidated
    assert restored.line == 2
    assert restored.relocation_status == "pending_update"


def test_breakpoint_marks_ambiguous_and_deleted_source(tmp_path: Path) -> None:
    source = tmp_path / "worker.mjs"
    source.write_text("const value = 1;\nrun(value);\n", encoding="utf-8")
    anchored = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).anchor(_breakpoint("worker.mjs", 2))

    source.write_text("run(value);\nrun(value);\n", encoding="utf-8")
    ambiguous = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).reconcile(anchored)
    assert ambiguous.relocation_status == "pending_update"

    source.unlink()
    deleted = BreakpointSource(source, uri=node_debug_file_paths(tmp_path).reference(source)).reconcile(ambiguous)
    assert deleted.relocation_status == "source_deleted"


@pytest.mark.parametrize("entrypoint", ["anchor", "reconcile"])
def test_breakpoint_anchor_and_digest_use_one_source_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    source = tmp_path / "worker.mjs"
    first = b"const value = 1;\r\nrun(value);\r\n"
    source.write_bytes(first)
    uri = node_debug_file_paths(tmp_path).reference(source)
    calls = []
    read_bytes = Path.read_bytes

    def changing_source_read(path: Path) -> bytes:
        if path != source:
            return read_bytes(path)
        calls.append(path)
        return first if len(calls) == 1 else b"changed();\n"

    monkeypatch.setattr(Path, "read_bytes", changing_source_read)
    operation = getattr(BreakpointSource(source, uri=uri), entrypoint)
    anchored = operation(_breakpoint(source.name, 2))
    assert calls == [source]
    assert anchored.source_line == "run(value);"
    assert anchored.previous_line == "const value = 1;"
    assert anchored.source_digest == hashlib.sha256(first).hexdigest()


def test_source_digest_keeps_missing_and_binary_source_semantics(tmp_path: Path) -> None:
    source = tmp_path / "worker.mjs"
    uri = node_debug_file_paths(tmp_path).reference(source)
    assert BreakpointSource(source, uri=uri).digest is None
    source.write_bytes(b"\xff\x00")
    digest = hashlib.sha256(b"\xff\x00").hexdigest()
    assert BreakpointSource(source, uri=uri).digest == digest
    anchored = _breakpoint(source.name, 1).model_copy(update={
        "source_digest": digest, "source_line": "previous source",
    })
    assert BreakpointSource(source, uri=uri).reconcile(anchored) == anchored
    source.write_bytes(b"\xfe\x00")
    assert BreakpointSource(source, uri=uri).reconcile(anchored).relocation_status == "pending_update"
    source.unlink()
    assert BreakpointSource(source, uri=uri).reconcile(anchored).relocation_status == "source_deleted"


@pytest.mark.parametrize("stage", ["stat", "read_bytes"])
@pytest.mark.parametrize("error_code", [errno.EACCES, errno.EIO, errno.ELOOP])
def test_source_io_failure_is_not_treated_as_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, error_code: int,
) -> None:
    source = tmp_path / "worker.mjs"
    source.write_text("run();\n", encoding="utf-8")
    uri = node_debug_file_paths(tmp_path).reference(source)
    original = OSError(error_code, "native failure", str(source))
    operation = getattr(Path, stage)

    def fail_source_io(path: Path, *args: object, **kwargs: object):
        if path == source:
            raise original
        return operation(path, *args, **kwargs)

    monkeypatch.setattr(Path, stage, fail_source_io)
    with pytest.raises(type(original)) as failure:
        BreakpointSource(source, uri=uri)
    assert failure.value.errno == error_code
    assert failure.value.__cause__ is original
    assert uri in str(failure.value)
    assert str(tmp_path) not in str(failure.value)
    assert failure.value.filename is None


@pytest.mark.asyncio
async def test_stopping_state_remains_visible_until_process_exits(workspace_root: Path) -> None:
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    plugin = _BlockingPluginRun()
    runtime = NodeDebugRuntime(
        session_id="session-stopping",
        thread_id=TEST_THREAD_ID,
        configuration_id="configuration-stopping",
        workspace_root=workspace_root,
        script_path=workspace_root / "entry.mjs",
        relative_script_path="entry.mjs",
        run_id="op_stop",
        process_instance_id=plugin.process_instance_id,
        plugin_runtime=plugin,  # type: ignore[arg-type]
        status="running",
    )

    stop_task = asyncio.create_task(service._lifecycle.stop_runtime(runtime))
    await asyncio.wait_for(plugin.stop_called.wait(), timeout=1)
    assert runtime.status == "stopping" and not stop_task.done()
    plugin.release_stop.set()
    assert await stop_task == "stopped"
    assert plugin.exited and runtime.plugin_runtime is None
    assert runtime.status == "stopping"


@pytest.mark.asyncio
async def test_pending_breakpoints_are_restored_from_session_store(
    tmp_path: Path, workspace_root: Path,
) -> None:
    source = workspace_root / "entry.mjs"
    source.write_text("const answer = 42;\nconsole.log(answer);\n", encoding="utf-8")
    resolver = _SessionCatalogResolverStub(tmp_path / "sessions")
    store = NodeDebugSessionStore(resolver)
    session_id = "session-debug-store"

    first = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    created = await first.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id=session_id,
            thread_id=TEST_THREAD_ID,
            name="入口调试",
            script_path="entry.mjs",
        )
    )
    first_state = await first.apply_action(
        command=NodeDebugSetBreakpointActionRequest(
            session_id=session_id,
            thread_id=TEST_THREAD_ID,
            action="set_breakpoint",
            params=NodeDebugSetBreakpointParams(
                path="entry.mjs",
                line=2,
                condition="answer > 0",
                hit_condition=2,
                log_message="answer={answer}",
            ),
        ),
    )
    assert first_state.configuration_revision > 0
    assert first_state.active_configuration_id == created.active_configuration_id

    restored = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    restored_state = await restored.get_state(session_id, TEST_THREAD_ID)
    assert restored_state.status == "idle"
    assert restored_state.breakpoints[0].path == "entry.mjs"
    assert restored_state.breakpoints[0].line == 2
    assert restored_state.breakpoints[0].condition == "answer > 0"
    assert restored_state.breakpoints[0].hit_condition == 2
    assert restored_state.breakpoints[0].log_message == "answer={answer}"
    assert restored_state.configuration_revision == first_state.configuration_revision


@pytest.mark.asyncio
async def test_multiple_configurations_are_isolated_and_portable(
    tmp_path: Path, workspace_root: Path,
) -> None:
    (workspace_root / "first.mjs").write_text(
        "console.log('first');\n", encoding="utf-8"
    )
    (workspace_root / "second.mjs").write_text(
        "console.log('second');\n", encoding="utf-8"
    )
    resolver = _SessionCatalogResolverStub(tmp_path / "sessions")
    store = NodeDebugSessionStore(resolver)
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    first = await service.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id="source-session",
            thread_id=TEST_THREAD_ID,
            name="第一套",
            script_path="first.mjs",
        )
    )
    first_id = first.active_configuration_id
    assert first_id is not None
    await service.apply_action(
        command=NodeDebugSetBreakpointActionRequest(
            session_id="source-session",
            thread_id=TEST_THREAD_ID,
            action="set_breakpoint",
            params=NodeDebugSetBreakpointParams(path="first.mjs", line=1),
        ),
    )
    second = await service.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id="source-session",
            thread_id=TEST_THREAD_ID,
            name="第二套",
            script_path="second.mjs",
        )
    )
    second_id = second.active_configuration_id
    assert second_id is not None and second_id != first_id
    assert second.breakpoints == []
    assert second.script_path == "second.mjs"

    restored_first = await service.activate_configuration(
        "source-session",
        first_id,
        thread_id=TEST_THREAD_ID,
    )
    assert [breakpoint.path for breakpoint in restored_first.breakpoints] == [
        "first.mjs"
    ]
    assert restored_first.script_path == "first.mjs"

    copied = await service.copy_configuration(
        source_session_id="source-session",
        target_session_id="target-session",
        configuration_id=first_id,
        source_thread_id=TEST_THREAD_ID,
        target_thread_id=TEST_THREAD_ID,
        activate=True,
    )
    target = await service.get_state("target-session", TEST_THREAD_ID)
    assert target.active_configuration_id == copied.configuration_id
    assert target.active_configuration_name == "第一套"
    assert copied.model_dump().keys().isdisjoint({"session_id", "pid", "actions"})
    assert (
        copied.breakpoints[0]
        .model_dump()
        .keys()
        .isdisjoint({"verified", "actual_line", "inspector_id"})
    )
    target_thread_node = resolver.resolve_thread_node(
        "target-session", resolver.main_thread_id("target-session")
    )
    copied_path = (
        target_thread_node
        / "debug"
        / "node"
        / "configurations"
        / f"{copied.configuration_id}.json"
    )
    assert copied_path.is_file()


@pytest.mark.asyncio
async def test_main_and_child_thread_have_independent_debug_state(
    tmp_path: Path, workspace_root: Path,
) -> None:
    (workspace_root / "main.mjs").write_text("console.log('main');\n", encoding="utf-8")
    (workspace_root / "child.mjs").write_text("console.log('child');\n", encoding="utf-8")
    resolver = _SessionCatalogResolverStub(tmp_path / "sessions")
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=NodeDebugSessionStore(resolver),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    main = await service.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id="shared-session",
            thread_id=TEST_THREAD_ID,
            name="主线程方案",
            script_path="main.mjs",
        )
    )
    child = await service.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id="shared-session",
            thread_id=_CHILD_THREAD_ID,
            name="子线程方案",
            script_path="child.mjs",
        )
    )

    assert main.thread_id == TEST_THREAD_ID
    assert child.thread_id == _CHILD_THREAD_ID
    assert main.active_configuration_name == "主线程方案"
    assert child.active_configuration_name == "子线程方案"
    assert (await service.get_state("shared-session", TEST_THREAD_ID)).script_path == "main.mjs"
    assert (
        await service.get_state("shared-session", _CHILD_THREAD_ID)
    ).script_path == "child.mjs"
    assert (
        tmp_path
        / "sessions"
        / "shared-session"
        / "threads"
        / _CHILD_THREAD_ID
        / "debug"
        / "node"
        / "manifest.json"
    ).is_file()


@pytest.mark.asyncio
async def test_legacy_single_configuration_file_is_not_loaded(tmp_path: Path, workspace_root: Path) -> None:
    resolver = _SessionCatalogResolverStub(tmp_path / "sessions")
    session_node = resolver.resolve_session_node("legacy-session")
    legacy_file = session_node / "debug" / "node.json"
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_text(
        '{"session_id":"legacy-session","script_path":"old.mjs"}',
        encoding="utf-8",
    )

    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=NodeDebugSessionStore(resolver),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )
    state = await service.get_state("legacy-session", TEST_THREAD_ID)
    assert state.configurations == []
    assert state.active_configuration_id is None


@pytest.mark.asyncio
async def test_configuration_file_can_be_copied_directly_into_loaded_session(
    tmp_path: Path, workspace_root: Path,
) -> None:
    (workspace_root / "portable.mjs").write_text(
        "console.log('portable');\n",
        encoding="utf-8",
    )
    sessions_root = tmp_path / "sessions"
    resolver = _SessionCatalogResolverStub(sessions_root)
    store = NodeDebugSessionStore(resolver)
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_store=store,
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    source_state = await service.create_configuration(
        NodeDebugConfigurationCreateRequest(
            session_id="source-session",
            thread_id=TEST_THREAD_ID,
            name="可复制方案",
            script_path="portable.mjs",
        )
    )
    configuration_id = source_state.active_configuration_id
    assert configuration_id is not None

    empty_target = await service.get_state("target-session", TEST_THREAD_ID)
    assert empty_target.configurations == []
    source_thread_node = resolver.resolve_thread_node(
        "source-session", resolver.main_thread_id("source-session")
    )
    target_thread_node = resolver.resolve_thread_node(
        "target-session", resolver.main_thread_id("target-session")
    )
    source_file = (
        source_thread_node
        / "debug"
        / "node"
        / "configurations"
        / f"{configuration_id}.json"
    )
    target_directory = (
        target_thread_node / "debug" / "node" / "configurations"
    )
    target_directory.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_file, target_directory / source_file.name)

    discovered = await service.get_state("target-session", TEST_THREAD_ID)
    assert [item.configuration_id for item in discovered.configurations] == [
        configuration_id
    ]
    assert discovered.active_configuration_id is None
    activated = await service.activate_configuration(
        "target-session",
        configuration_id,
        thread_id=TEST_THREAD_ID,
    )
    assert activated.active_configuration_name == "可复制方案"
    assert activated.script_path == "portable.mjs"


@pytest.mark.asyncio
async def test_duplicate_breakpoint_is_rejected_for_shared_operators(
    tmp_path: Path, workspace_root: Path,
) -> None:
    (workspace_root / "shared.mjs").write_text(
        "const value = 23;\nconsole.log(value);\n",
        encoding="utf-8",
    )
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    await service.apply_action(
        command=NodeDebugSetBreakpointActionRequest(
            session_id="shared-session",
            thread_id=TEST_THREAD_ID,
            action="set_breakpoint",
            params=NodeDebugSetBreakpointParams(path="shared.mjs", line=2),
        ),
        actor="human",
    )
    with pytest.raises(ValueError, match="源码断点已存在"):
        await service.apply_action(
            command=NodeDebugSetBreakpointActionRequest(
                session_id="shared-session",
                thread_id=TEST_THREAD_ID,
                action="set_breakpoint",
                params=NodeDebugSetBreakpointParams(
                    path="shared.mjs",
                    line=2,
                    condition="value > 0",
                ),
            ),
            actor="ai",
        )

    state = await service.get_state("shared-session", TEST_THREAD_ID)
    assert [(item.path, item.line) for item in state.breakpoints] == [("shared.mjs", 2)]


@pytest.mark.asyncio
async def test_pending_breakpoint_can_be_atomically_changed_to_logpoint(
    tmp_path: Path, workspace_root: Path,
) -> None:
    (workspace_root / "editable.mjs").write_text(
        "const value = 23;\nconsole.log(value);\n",
        encoding="utf-8",
    )
    service = NodeDebugService(
        workspace_root=workspace_root,
        file_paths=node_debug_file_paths(workspace_root),
        config_service=ConfigService(workspace_root=workspace_root),
        session_admission=permissive_node_debug_session_admission(),
        external_resource_leases=ExternalResourceLeaseLedger(),
    )

    created = await service.apply_action(
        command=NodeDebugSetBreakpointActionRequest(
            session_id="editable-session",
            thread_id=TEST_THREAD_ID,
            action="set_breakpoint",
            params=NodeDebugSetBreakpointParams(path="editable.mjs", line=2),
        ),
    )
    breakpoint_id = created.breakpoints[0].breakpoint_id
    updated = await service.apply_action(
        command=NodeDebugUpdateBreakpointActionRequest(
            session_id="editable-session",
            thread_id=TEST_THREAD_ID,
            action="update_breakpoint",
            params=NodeDebugUpdateBreakpointParams(
                breakpoint_id=breakpoint_id,
                condition="value > 10",
                hit_condition=3,
                log_message="value={value}",
            ),
        ),
    )

    assert len(updated.breakpoints) == 1
    assert updated.breakpoints[0].breakpoint_id == breakpoint_id
    assert updated.breakpoints[0].condition == "value > 10"
    assert updated.breakpoints[0].hit_condition == 3
    assert updated.breakpoints[0].log_message == "value={value}"
    assert updated.actions[-1].action == "update_breakpoint"
