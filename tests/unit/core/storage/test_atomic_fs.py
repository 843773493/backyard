"""app.core.filesystem 崩溃安全语义测试。

守护真正重要的语义：中途失败不留半截目标文件、临时文件不残留、
文件 fsync 先于 os.replace、目录项 fsync 在 replace 之后。
这些用例可杀变异（例如把 os.replace 换成直接写、删除目录 fsync）。
只使用 tmp_path，不触碰真实工作区。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.core.filesystem import _atomic as atomic_fs


def test_atomic_write_replaces_target_and_leaves_no_temp(tmp_path: Path) -> None:
    target = tmp_path / "session.json"
    target.write_bytes(b"old")
    atomic_fs.atomic_write(target, b"new")
    assert target.read_bytes() == b"new"
    # 临时文件（前缀 .<name>.）不得残留。
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "session.json"]
    assert leftovers == []


def test_atomic_write_failure_keeps_original_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """写入中途失败：目标保持旧内容，临时文件被清理，异常向上传播。"""
    target = tmp_path / "session.json"
    target.write_bytes(b"old")

    def failing_fsync(fd: int) -> None:
        raise OSError("模拟写盘失败")

    monkeypatch.setattr(atomic_fs.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="模拟写盘失败"):
        atomic_fs.atomic_write(target, b"new")

    assert target.read_bytes() == b"old"
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "session.json"]
    assert leftovers == []


def test_atomic_write_fsyncs_file_then_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """顺序契约：文件 fsync 先于 os.replace，目录 fsync 在 replace 之后。"""
    events: list[str] = []
    target = tmp_path / "session.json"

    real_fsync = os.fsync
    real_replace = os.replace

    def recording_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def recording_replace(src: object, dst: object) -> None:
        events.append("replace")
        real_replace(src, dst)  # type: ignore[arg-type]

    def recording_dir_fsync(directory: Path) -> None:
        events.append("dir_fsync")

    monkeypatch.setattr(atomic_fs.os, "fsync", recording_fsync)
    monkeypatch.setattr(atomic_fs.os, "replace", recording_replace)
    monkeypatch.setattr(atomic_fs, "fsync_directory", recording_dir_fsync)

    atomic_fs.atomic_write(target, b"new")

    assert target.read_bytes() == b"new"
    assert events == ["fsync", "replace", "dir_fsync"]


@pytest.mark.parametrize("exclusive", [False, True])
def test_directory_sync_failure_reports_already_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exclusive: bool,
) -> None:
    target = tmp_path / "state.json"
    if not exclusive:
        target.write_bytes(b"old")
    failure = OSError("目录同步失败")

    def fail_sync(directory: Path) -> None:
        assert directory == atomic_fs.native_io_path(tmp_path)
        assert target.read_bytes() == b"new"
        raise failure

    monkeypatch.setattr(atomic_fs, "fsync_directory", fail_sync)
    with pytest.raises(OSError) as caught:
        atomic_fs.atomic_write(target, b"new", exclusive=exclusive)

    assert caught.value is failure
    assert ("文件已发布" if exclusive else "文件已替换") in failure.__notes__[0]
    assert list(tmp_path.iterdir()) == [target]


def test_atomic_write_creates_parent_directory(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "deep" / "session.json"
    atomic_fs.atomic_write(target, b"payload")
    assert target.read_bytes() == b"payload"


def test_fsync_directory_observable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """目录同步必须实际到达平台屏障。"""
    if os.name == "nt":
        directories: list[Path] = []
        original = atomic_fs._windows.flush_directory

        def recording_flush(directory: Path) -> None:
            directories.append(directory)
            original(directory)

        monkeypatch.setattr(atomic_fs._windows, "flush_directory", recording_flush)
        atomic_fs.fsync_directory(tmp_path)
        assert directories == [atomic_fs.native_io_path(tmp_path)]
        return
    calls: list[int] = []
    real_fsync = os.fsync

    def recording_fsync(fd: int) -> None:
        calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(atomic_fs.os, "fsync", recording_fsync)
    atomic_fs.fsync_directory(tmp_path)
    assert len(calls) == 1


def test_fsync_missing_directory_fails(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        atomic_fs.fsync_directory(tmp_path / "missing")


@pytest.mark.skipif(os.name != "nt", reason="Windows 原生路径表示")
def test_windows_io_path_keeps_drive_and_unc_targets(tmp_path: Path) -> None:
    assert str(atomic_fs.native_io_path(tmp_path)) == "\\\\?\\" + str(tmp_path)
    unc = Path(r"\\server\share\中文\file.txt")
    assert str(atomic_fs.native_io_path(unc)) == r"\\?\UNC\server\share\中文\file.txt"
    assert atomic_fs.native_io_path(atomic_fs.native_io_path(tmp_path)) == atomic_fs.native_io_path(tmp_path)


def test_fsync_file_observable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "control.sqlite"
    path.write_bytes(b"x")
    calls: list[int] = []
    real_fsync = os.fsync

    def recording_fsync(fd: int) -> None:
        calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(atomic_fs.os, "fsync", recording_fsync)
    atomic_fs.fsync_file(path)
    assert len(calls) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX 原生目录描述符")
def test_fsync_directory_rejects_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "index.sqlite"
    path.write_bytes(b"original")
    with pytest.raises(NotADirectoryError):
        atomic_fs.fsync_directory(path)
    assert path.read_bytes() == b"original"


def test_stream_writer_failure_with_another_candidate(tmp_path: Path) -> None:
    target = tmp_path / "snapshot.json"
    target.write_bytes(b"old")

    def encode(stream):
        stream.write("未完成")
        atomic_fs.atomic_write(target, "已提交", sync_directory=False)
        assert target.read_text(encoding="utf-8") == "已提交"
        raise ValueError("编码中断")

    with pytest.raises(ValueError, match="编码中断"):
        atomic_fs.atomic_write(target, encode)
    assert target.read_text(encoding="utf-8") == "已提交"
    assert list(tmp_path.iterdir()) == [target]


def test_failed_replace_preserves_primary_error_when_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "record.json"
    target.write_bytes(b"original")
    failure = PermissionError("替换被拒绝")

    def refuse_replace(source: Path, destination: Path) -> None:
        assert destination == atomic_fs.native_io_path(target)
        assert source.read_bytes() == b"candidate"
        raise failure

    def refuse_cleanup(candidate: Path, *, missing_ok: bool) -> None:
        assert missing_ok and candidate.name.startswith(".record.json.")
        raise OSError("候选被占用")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", refuse_replace)
        patch.setattr(Path, "unlink", refuse_cleanup)
        with pytest.raises(PermissionError) as caught:
            atomic_fs.atomic_write(target, b"candidate")
    assert caught.value is failure
    assert "stage=cleanup" in failure.__notes__[0] and "候选被占用" in failure.__notes__[0]
    assert target.read_bytes() == b"original"
    candidate, = tmp_path.glob(".record.json.*")
    candidate.unlink()


@pytest.mark.skipif(os.name != "nt", reason="Windows 文件共享模式会禁止替换")
def test_windows_replace_keeps_the_prepared_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "record.json"
    target.write_bytes(b"original")
    candidates = []
    with target.open("rb") as busy:
        def release_handle(delay: float) -> None:
            assert delay > 0 and busy.read() == b"original"
            candidate, = tmp_path.glob(".record.json.*")
            assert candidate.read_bytes() == b"next"
            candidates.append(candidate.stat().st_ino)
            busy.close()

        monkeypatch.setattr(atomic_fs, "sleep", release_handle)
        atomic_fs.atomic_write(target, b"next", retry_windows_replace=True, sync_directory=False)
    assert candidates == [target.stat().st_ino]
    assert target.read_bytes() == b"next"
    assert list(tmp_path.iterdir()) == [target]
