"""调试存储的失败诊断保留逻辑归属，不暴露原生位置或损坏正文。"""

from __future__ import annotations

import errno
import json
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest

from app.core.filesystem import _atomic, native_io_path
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDTO,
    NodeDebugLaunchClaimDTO,
    NodeDebugSessionManifestDTO,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)
from tests.support.node_debug_dependencies import node_debug_binding_snapshot
from tests.unit.core.catalog_workspace_helper import build_catalog_workspace

_CONFIGURATION_ID = "dbgcfg_" + "1" * 32
_OTHER_CONFIGURATION_ID = "dbgcfg_" + "2" * 32
_READERS = ("manifest", "claim", "listed")
ReaderKind = Literal["manifest", "claim", "listed"]


@dataclass(frozen=True)
class DebugStore:
    store: NodeDebugSessionStore
    session_id: str
    thread_id: str
    directory: Path
    workspace_debug: Path

    def reader(self, kind: ReaderKind) -> tuple[Path, Callable[[], object]]:
        owner = (self.session_id, self.thread_id)
        if kind == "manifest":
            return self.directory / "manifest.json", lambda: self.store.read_manifest(*owner)
        if kind == "claim":
            return self.directory / "launch-claim.json", lambda: self.store.read_launch_claim(*owner)
        path = self.workspace_debug / "configurations" / f"{_CONFIGURATION_ID}.json"
        return path, self.store.list_configurations


@pytest.fixture
async def debug_store(tmp_path: Path) -> AsyncIterator[DebugStore]:
    with build_catalog_workspace(tmp_path) as workspace:
        session_id = await workspace.create_session("调试存储诊断")
        thread_id = workspace.resolver.main_thread_id(session_id)
        workspace_debug = workspace.workspace_root / ".boxteam/debug/node"
        store = NodeDebugSessionStore(workspace.resolver, workspace_debug_directory=workspace_debug)
        now = datetime.now(UTC)
        store.write_configuration(NodeDebugConfigurationDTO(
            configuration_id=_CONFIGURATION_ID, name="主方案", created_at=now, updated_at=now,
        ))
        store.write_manifest(NodeDebugSessionManifestDTO(
            session_id=session_id, thread_id=thread_id, updated_at=now,
        ))
        store.write_launch_claim(NodeDebugLaunchClaimDTO(
            session_id=session_id, thread_id=thread_id, process_instance_id="process-1",
            run_id="run_test", phase="settled",
            debugger_binding=node_debug_binding_snapshot(), script_path="entry.mjs",
            args=[], node_executable="node", working_directory="", launch_profile_name=None,
            breakpoints=[],
            created_at=now, updated_at=now,
        ))
        directory = native_io_path(workspace.resolver.resolve_thread_node(session_id, thread_id) / "debug/node")
        yield DebugStore(store, session_id, thread_id, directory, workspace_debug)



def test_cold_store_reads_updates_and_deletes_workspace_configuration(debug_store: DebugStore) -> None:
    owner = (debug_store.session_id, debug_store.thread_id)
    configuration_path, _ = debug_store.reader("listed")
    cold = NodeDebugSessionStore(debug_store.store.path_resolver, workspace_debug_directory=debug_store.workspace_debug)
    assert cold.read_manifest(*owner) == debug_store.store.read_manifest(*owner)
    assert cold.read_launch_claim(*owner) == debug_store.store.read_launch_claim(*owner)
    configuration, = cold.list_configurations()
    assert configuration == NodeDebugConfigurationDTO.model_validate_json(configuration_path.read_bytes())
    updated = configuration.model_copy(update={"name": "更新方案"})
    cold.write_configuration(updated)
    reopened = NodeDebugSessionStore(cold.path_resolver, workspace_debug_directory=debug_store.workspace_debug)
    assert reopened.list_configurations() == [updated]
    reopened.delete_configuration(_CONFIGURATION_ID)
    assert reopened.list_configurations() == []
    assert not configuration_path.exists()


def _assert_private_failure(error: Exception, fixture: DebugStore, original: bytes, path: Path) -> None:
    message = str(error)
    if path.parent.name == "configurations":
        assert _CONFIGURATION_ID in message
    else:
        assert fixture.session_id in message and fixture.thread_id in message
    assert str(fixture.directory) not in message
    assert str(path) not in message
    assert path.read_bytes() == original, "诊断不能覆写或修复损坏原件"


_CORRUPTIONS = {
    # claim 的读取形态容忍未知字段（跨版本存活），manifest/configurations 仍保持闭集。
    "manifest": ["json", "schema", "extra"],
    "claim": ["json", "schema"],
    "listed": ["json", "schema", "extra"],
}


@pytest.mark.parametrize(
    "kind,corruption",
    [(kind, corruption) for kind in _READERS for corruption in _CORRUPTIONS[kind]],
)
def test_read_failure_preserves_owner_and_cause_without_path_or_input(
    debug_store: DebugStore, kind: ReaderKind, corruption: str,
) -> None:
    path, read = debug_store.reader(kind)
    if corruption == "json":
        original = b"{"
    else:
        payload = json.loads(path.read_bytes())
        if corruption == "schema":
            payload["updated_at"] = [str(debug_store.directory / "private-input")]
        else:
            payload[str(debug_store.directory / "private-input")] = "invalid"
        original = json.dumps(payload).encode()
    path.write_bytes(original)
    with pytest.raises(RuntimeError) as caught:
        read()
    _assert_private_failure(caught.value, debug_store, original, path)
    assert "private-input" not in str(caught.value)
    assert caught.value.__cause__ is not None
    assert {
        "json": "json_invalid", "schema": "updated_at", "extra": "extra_forbidden",
    }[corruption] in str(caught.value)


def test_claim_read_ignores_unknown_persisted_field(debug_store: DebugStore) -> None:
    """claim 跨版本存活：未知字段不能让读取失败，也不进入返回模型。"""
    path, read = debug_store.reader("claim")
    payload = json.loads(path.read_bytes())
    payload["configuration_id"] = _CONFIGURATION_ID
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    claim = read()
    assert isinstance(claim, NodeDebugLaunchClaimDTO)
    assert claim.session_id == debug_store.session_id
    assert claim.thread_id == debug_store.thread_id
    assert path.read_bytes() == original, "读取不得改写落盘原件"


@pytest.mark.parametrize("kind", _READERS)
def test_read_error_exposes_stage_errno_and_owner_without_native_location(
    debug_store: DebugStore, kind: ReaderKind, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, read = debug_store.reader(kind)
    original = path.read_bytes()
    read_bytes = Path.read_bytes

    def denied(candidate: Path) -> bytes:
        if candidate == path:
            raise PermissionError(errno.EACCES, "denied", str(candidate))
        return read_bytes(candidate)

    with monkeypatch.context() as context:
        context.setattr(Path, "read_bytes", denied)
        with pytest.raises(PermissionError) as caught:
            read()
    _assert_private_failure(caught.value, debug_store, original, path)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert "read" in str(caught.value) and "errno=13" in str(caught.value)


@pytest.mark.parametrize("kind", _READERS)
@pytest.mark.parametrize("dangling", [False, True])
def test_symbolic_file_is_rejected_without_reading_or_publishing_native_target(
    debug_store: DebugStore, kind: ReaderKind, dangling: bool,
) -> None:
    path, read = debug_store.reader(kind)
    original = path.read_bytes()
    target = debug_store.directory / "private-target"
    if not dangling:
        target.write_bytes(original)
    path.unlink()
    path.symlink_to(target)
    with pytest.raises(RuntimeError) as caught:
        read()
    assert (_CONFIGURATION_ID if kind == "listed" else debug_store.thread_id) in str(caught.value)
    assert str(debug_store.directory) not in str(caught.value)
    assert path.is_symlink()
    assert target.exists() is not dangling
    if not dangling:
        assert target.read_bytes() == original


@pytest.mark.parametrize("kind", ["manifest", "claim", "configuration", "registered", "listed"])
def test_owner_or_configuration_mismatch_keeps_identity_without_file_location(
    debug_store: DebugStore, kind: ReaderKind,
) -> None:
    path, read = debug_store.reader(kind)
    payload = json.loads(path.read_bytes())
    payload["session_id" if kind in {"manifest", "claim"} else "configuration_id"] = (
        "ses_00000000400070008000000000000002" if kind in {"manifest", "claim"} else _OTHER_CONFIGURATION_ID
    )
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    with pytest.raises(RuntimeError) as caught:
        read()
    _assert_private_failure(caught.value, debug_store, original, path)



@pytest.mark.parametrize("kind", _READERS)
def test_directory_in_place_of_file_fails_without_native_location(
    debug_store: DebugStore, kind: ReaderKind,
) -> None:
    path, read = debug_store.reader(kind)
    path.unlink()
    path.mkdir()
    with pytest.raises(RuntimeError) as caught:
        read()
    assert (_CONFIGURATION_ID if kind == "listed" else debug_store.thread_id) in str(caught.value)
    assert str(debug_store.directory) not in str(caught.value)
    assert path.is_dir()


@pytest.mark.parametrize("kind", ["manifest", "claim", "listed"])
def test_missing_optional_data_keeps_existing_empty_semantics(
    debug_store: DebugStore, kind: ReaderKind,
) -> None:
    path, read = debug_store.reader(kind)
    path.unlink()
    assert read() == ([] if kind == "listed" else None)
    assert not path.exists()


@pytest.mark.parametrize("error_type, error_number", [
    (PermissionError, errno.EACCES), (FileNotFoundError, errno.ENOENT),
])
def test_directory_enumeration_error_is_explicit_and_preserves_cause(
    debug_store: DebugStore, monkeypatch: pytest.MonkeyPatch,
    error_type: type[OSError], error_number: int,
) -> None:
    directory = debug_store.workspace_debug / "configurations"
    iterdir = Path.iterdir

    def denied(candidate: Path):
        if candidate == directory:
            raise error_type(error_number, "enumeration failed", str(candidate))
        return iterdir(candidate)

    monkeypatch.setattr(Path, "iterdir", denied)
    with pytest.raises(error_type) as caught:
        debug_store.store.list_configurations()
    assert "workspace artifact=configurations" in str(caught.value)
    assert "list" in str(caught.value) and f"errno={error_number}" in str(caught.value)
    assert str(directory) not in str(caught.value)
    assert isinstance(caught.value.__cause__, error_type)


@pytest.mark.parametrize("kind", _READERS)
def test_file_disappearing_during_read_preserves_missing_error_without_native_location(
    debug_store: DebugStore, kind: ReaderKind, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, read = debug_store.reader(kind)
    original = path.read_bytes()
    read_bytes = Path.read_bytes

    def disappeared(candidate: Path) -> bytes:
        if candidate == path:
            raise FileNotFoundError(errno.ENOENT, "missing", str(candidate))
        return read_bytes(candidate)

    with monkeypatch.context() as context:
        context.setattr(Path, "read_bytes", disappeared)
        with pytest.raises(FileNotFoundError) as caught:
            read()
    assert (_CONFIGURATION_ID if kind == "listed" else debug_store.thread_id) in str(caught.value)
    assert str(debug_store.directory) not in str(caught.value)
    assert isinstance(caught.value.__cause__, FileNotFoundError)
    assert path.read_bytes() == original



@pytest.mark.parametrize("kind", _READERS)
@pytest.mark.parametrize("stage", ["mkdir", "open_stream", "replace"])
def test_write_io_failure_preserves_error_type_and_original_without_native_location(
    debug_store: DebugStore, kind: ReaderKind, stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, read = debug_store.reader(kind)
    original = path.read_bytes()
    owner = (debug_store.session_id, debug_store.thread_id)
    if kind == "manifest":
        manifest = debug_store.store.read_manifest(*owner)
        assert manifest is not None
        write = lambda: debug_store.store.write_manifest(manifest)
    elif kind == "claim":
        claim = debug_store.store.read_launch_claim(*owner)
        assert claim is not None
        write = lambda: debug_store.store.write_launch_claim(claim)
    else:
        configuration, = debug_store.store.list_configurations()
        write = lambda: debug_store.store.write_configuration(configuration)

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "denied", str(path))

    with monkeypatch.context() as context:
        if stage == "mkdir":
            context.setattr(Path, "mkdir", denied)
        elif stage == "open_stream":
            context.setattr(_atomic.os, "fdopen", denied)
        else:
            context.setattr(os, "replace", denied)
        with pytest.raises(PermissionError) as caught:
            write()
    _assert_private_failure(caught.value, debug_store, original, path)
    assert "write" in str(caught.value) and "errno=13" in str(caught.value)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert not list(path.parent.glob(f".{path.name}.*"))
    write()
    assert read()


def test_delete_io_failure_preserves_error_type_and_original_without_native_location(
    debug_store: DebugStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _read = debug_store.reader("listed")
    original = path.read_bytes()

    def denied(_path: Path) -> None:
        raise PermissionError(errno.EACCES, "denied", str(path))

    with monkeypatch.context() as context:
        context.setattr(Path, "unlink", denied)
        with pytest.raises(PermissionError) as caught:
            debug_store.store.delete_configuration(_CONFIGURATION_ID)
    _assert_private_failure(caught.value, debug_store, original, path)
    assert "delete" in str(caught.value) and "errno=13" in str(caught.value)
    assert isinstance(caught.value.__cause__, PermissionError)


@pytest.mark.parametrize("kind", _READERS)
def test_metadata_failure_is_not_reported_as_missing_or_empty(
    debug_store: DebugStore, kind: ReaderKind, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, read = debug_store.reader(kind)
    original = path.read_bytes()
    metadata_path = path.parent if kind == "listed" else path
    lstat = Path.lstat

    def denied(candidate: Path):
        if candidate == metadata_path:
            raise PermissionError(errno.EACCES, "denied", str(candidate))
        return lstat(candidate)

    with monkeypatch.context() as context:
        context.setattr(Path, "lstat", denied)
        with pytest.raises(PermissionError) as caught:
            read()
    if kind == "listed":
        assert "workspace artifact=configurations" in str(caught.value)
        assert str(metadata_path) not in str(caught.value)
    else:
        _assert_private_failure(caught.value, debug_store, original, path)
    assert caught.value.errno == errno.EACCES
    assert isinstance(caught.value.__cause__, PermissionError)


def test_missing_configuration_directory_is_empty_without_recreation(debug_store: DebugStore) -> None:
    path, read = debug_store.reader("listed")
    path.unlink()
    path.parent.rmdir()
    assert read() == []
    assert not path.parent.exists()


def test_delete_missing_configuration_preserves_missing_type_and_owner(debug_store: DebugStore) -> None:
    path, _read = debug_store.reader("listed")
    path.unlink()
    with pytest.raises(FileNotFoundError) as caught:
        debug_store.store.delete_configuration(_CONFIGURATION_ID)
    assert caught.value.errno == errno.ENOENT
    assert _CONFIGURATION_ID in str(caught.value)
    assert str(path) not in str(caught.value)
    assert not path.exists()
