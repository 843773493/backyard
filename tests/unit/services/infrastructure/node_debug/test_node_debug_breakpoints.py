from __future__ import annotations

import asyncio
import errno
import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugBreakpointPatchRequest,
    NodeDebugConfigurationDraftRequest,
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

    initial = service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(
        name="共享断点", script_path="shared.mjs", breakpoints=[{"path": "shared.mjs", "line": 2}],
    ))
    digest = hashlib.sha256((workspace_root / "shared.mjs").read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="源码断点已存在"):
        await service.patch_configuration_breakpoints(
            initial.configuration_id, NodeDebugBreakpointPatchRequest(
                expected_revision=initial.revision, source_digest=digest,
                add=[{"path": "shared.mjs", "line": 2, "condition": "value > 0"}],
            ),
        )
    assert service.get_workspace_configuration(initial.configuration_id) == initial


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

    created = service.create_workspace_configuration(NodeDebugConfigurationDraftRequest(
        name="可编辑断点", script_path="editable.mjs", breakpoints=[{"path": "editable.mjs", "line": 2}],
    ))
    breakpoint_id = created.breakpoints[0].breakpoint_id
    updated = await service.patch_configuration_breakpoints(
        created.configuration_id, NodeDebugBreakpointPatchRequest(
            expected_revision=created.revision,
            source_digest=created.breakpoints[0].source_digest,
            update=[{
                "breakpoint_id": breakpoint_id, "condition": "value > 10",
                "hit_condition": 3, "log_message": "value={value}",
            }],
        ),
    )

    assert len(updated.breakpoints) == 1
    assert updated.breakpoints[0].breakpoint_id == breakpoint_id
    assert updated.breakpoints[0].condition == "value > 10"
    assert updated.breakpoints[0].hit_condition == 3
    assert updated.breakpoints[0].log_message == "value={value}"
    assert updated.revision == created.revision + 1
