"""冻结产物按索引导出，正文 I/O 失败不暴露原生位置。"""

from __future__ import annotations

import base64
import errno
import hashlib
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from app.schemas.internal_v2.session_fork_transfer import (
    FORK_TRANSFER_CHUNK_BYTES,
    FORK_TRANSFER_FILE_BATCH,
    FORK_TRANSFER_INLINE_BYTES,
)
from app.services.infrastructure.rollout_context.fork import transfer
from app.services.infrastructure.rollout_context.fork.source_snapshot import (
    _tree_manifest,
)
from tests.unit.services.infrastructure.rollout_context.test_capture_io_errors import (
    CaptureFiles,
    capture_files,
    frozen,
    seal_capture_files,
)

__all__ = ["capture_files", "frozen"]


@pytest.mark.parametrize("phase", ["metadata", "chunk_open"])
def test_export_native_failure_keeps_cause_bytes_and_retry(
    frozen: CaptureFiles, phase: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    item = frozen
    canonical = item.snapshot.captured_root / "rollout/rollout.jsonl"
    original = item.bytes()
    path = canonical
    owner, operation = Path, "open" if phase == "chunk_open" else "stat"
    real = getattr(owner, operation)
    native = PermissionError(errno.EACCES, f"原生导出拒绝 {path}", str(path))
    name = canonical.relative_to(item.root).as_posix()

    def denied(value, *args, **kwargs):
        if not isinstance(value, int) and Path(value) == path:
            raise native
        return real(value, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(owner, operation, denied)
        with pytest.raises(PermissionError) as caught:
            if phase == "chunk_open":
                transfer.export_file_chunk(item.sessions, item.record, name, 0)
            else:
                transfer.export_file_batch(item.sessions, item.record, 0)
    assert caught.value.__cause__ is native and caught.value.errno == errno.EACCES
    assert caught.value.filename is None and str(item.root) not in str(caught.value)
    stage = "export_chunk" if phase == "chunk_open" else "export_manifest"
    assert "artifact=fork_transfer stage=" + stage in str(caught.value)
    assert str(path) in caplog.text and item.bytes() == original
    assert transfer.export_file_batch(item.sessions, item.record, 0).files
    assert base64.b64decode(transfer.export_file_chunk(item.sessions, item.record, name, 0).chunk_base64) == original[name]


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_export_rejects_symbolic_links_without_reading_target(
    frozen: CaptureFiles, tmp_path: Path, directory: bool,
) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    sentinel = target / "sentinel"
    sentinel.write_bytes(b"outside untouched")
    link = frozen.snapshot.captured_root / "rollout/link"
    link.symlink_to(target if directory else sentinel, target_is_directory=directory)
    page = transfer.export_file_batch(frozen.sessions, frozen.record, 0)
    name = link.relative_to(frozen.root).as_posix()
    assert name not in {file.name for file in page.files}
    with pytest.raises(RuntimeError, match="符号链接"):
        transfer.export_file_chunk(frozen.sessions, frozen.record, name, 0)
    assert sentinel.read_bytes() == b"outside untouched" and link.is_symlink()


def test_export_pages_and_chunks_keep_frozen_identity_order_and_bytes(
    capture_files: CaptureFiles, monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = capture_files.snapshot
    directory = snapshot.captured_root / "rollout/parts"
    directory.mkdir()
    for index in range(FORK_TRANSFER_FILE_BATCH * 8 + 5):
        (directory / f"part-{index:04}.bin").write_bytes(str(index).encode() * 16)
    large = directory / "large.bin"
    payload = bytes(range(256)) * (FORK_TRANSFER_CHUNK_BYTES // 256 + 1)
    large.write_bytes(payload)
    frozen = seal_capture_files(replace(capture_files, snapshot=replace(snapshot, rollout=replace(
        snapshot.rollout, files=_tree_manifest(snapshot.captured_root / "rollout"),
    ))))
    expected = frozen.bytes()
    real_index = transfer._transfer_index
    steps = 0

    @contextmanager
    def observe_index(*args, **kwargs):
        def count():
            nonlocal steps
            steps += 1
            return 0
        with real_index(*args, **kwargs) as connection:
            connection.set_progress_handler(count, 1)
            yield connection

    monkeypatch.setattr(transfer, "_transfer_index", observe_index)
    last_full_cursor = len(expected) - FORK_TRANSFER_FILE_BATCH
    lengths = []
    for cursor in (0, last_full_cursor):
        steps = 0
        page = transfer.export_file_batch(frozen.sessions, frozen.record, cursor)
        assert len(page.files) == FORK_TRANSFER_FILE_BATCH
        lengths.append(steps)
    assert 0 < lengths[1] <= lengths[0] + 10, lengths
    cursor, names = 0, []
    while True:
        with monkeypatch.context() as patch:
            def unexpected_walk(*args, **kwargs):
                pytest.fail("分页不得重新遍历冻结制品目录")
            patch.setattr(transfer.os, "walk", unexpected_walk)
            page = transfer.export_file_batch(frozen.sessions, frozen.record, cursor)
            assert page == transfer.export_file_batch(frozen.sessions, frozen.record, cursor)
        assert page.capture.to_record() == frozen.record
        assert len(page.files) <= FORK_TRANSFER_FILE_BATCH
        assert sum(file.size_bytes for file in page.files if file.content_base64 is not None) <= FORK_TRANSFER_INLINE_BYTES
        names.extend(file.name for file in page.files)
        assert all(file.size_bytes == len(expected[file.name]) for file in page.files)
        for file in page.files:
            if file.size_bytes <= FORK_TRANSFER_CHUNK_BYTES:
                assert file.content_base64 is not None
                assert base64.b64decode(file.content_base64, validate=True) == expected[file.name]
            else:
                assert file.content_base64 is None
        if page.next_cursor is None:
            break
        assert page.next_cursor == cursor + len(page.files)
        cursor = page.next_cursor
    assert len(names) == len(set(names)) and set(names) == set(expected)
    name = large.relative_to(frozen.root).as_posix()
    output = b""
    while len(output) < len(payload):
        steps = 0
        reply = transfer.export_file_chunk(frozen.sessions, frozen.record, name, len(output))
        # 包含新连接的 schema 加载，但全清单扫描在千行 fixture 上远超此预算。
        assert 0 < steps < 80, steps
        block = base64.b64decode(reply.chunk_base64, validate=True)
        assert reply.capture.to_record() == frozen.record and reply.offset == len(output)
        assert 0 < len(block) <= FORK_TRANSFER_CHUNK_BYTES
        assert reply.chunk_sha256 == hashlib.sha256(block).hexdigest()
        output += block
    assert output == payload and frozen.bytes() == expected
    # SQLite 仍能正常查页时也必须拒绝变更过的冻结清单。
    with closing(sqlite3.connect(frozen.root / transfer.TRANSFER_INDEX_NAME)) as connection, connection:
        connection.execute("UPDATE transfer_files SET size_bytes=size_bytes+1 WHERE name=?", (name,))
    with pytest.raises(RuntimeError, match="文件索引 hash"):
        transfer.export_file_batch(frozen.sessions, frozen.record, 0)
    with pytest.raises(RuntimeError, match="文件索引 hash"):
        transfer.export_file_chunk(frozen.sessions, frozen.record, name, 0)
