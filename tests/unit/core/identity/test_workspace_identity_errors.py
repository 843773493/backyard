"""身份文件真实读写及失败事实；位置仅留诊断，不进入调用方异常。"""

from __future__ import annotations

import errno
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from app.core import workspace_identity as identity


@pytest.fixture(params=["read", "load", "bind"])
def identity_entry(request: pytest.FixtureRequest) -> Callable[[Path, str], str]:
    if request.param == "read":
        return lambda root, expected: identity.read_workspace_id(root)
    if request.param == "load":
        return lambda root, expected: identity.load_or_create_workspace_id(root)
    return lambda root, expected: identity.bind_workspace_id(root, expected)


@pytest.fixture(params=[False, True], ids=["log-ok", "log-failed"])
def identity_log_failure(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> OSError | None:
    if not request.param:
        return None
    failure = OSError("身份日志失败 /private/workspace-identity-log-secret")
    original = logging.Logger.callHandlers

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        original(logger, record)
        if record.getMessage().startswith("Workspace ") or "artifact=workspace_identity" in record.getMessage():
            raise failure

    monkeypatch.setattr(logging.Logger, "callHandlers", call_handlers)
    return failure


@pytest.mark.parametrize("content,category", [
    (b'{"workspace_id":', RuntimeError),
    (b'[]', TypeError),
    (b'{}', TypeError),
    (b'{"workspace_id":12}', TypeError),
    (b'\xff', UnicodeDecodeError),
])
def test_invalid_identity_file_keeps_bytes_and_recovers_without_path_output(
    tmp_path: Path, identity_entry: Callable[[Path, str], str], content: bytes,
    category: type[Exception], caplog: pytest.LogCaptureFixture,
    identity_log_failure: OSError | None,
) -> None:
    expected = identity.load_or_create_workspace_id(tmp_path)
    path = identity.workspace_identity_path(tmp_path)
    original = path.read_bytes()
    path.write_bytes(content)
    for _ in range(2):
        with caplog.at_level(logging.ERROR), pytest.raises(category) as caught:
            identity_entry(tmp_path, expected)
        assert str(path) not in str(caught.value)
        assert "artifact=workspace_identity" in str(caught.value)
        assert str(path) in caplog.text
        assert caught.value.__cause__ is not None
        if identity_log_failure is not None:
            assert "diagnostic_sink_error=OSError" in str(caught.value)
            assert any(str(identity_log_failure) in note for note in caught.value.__cause__.__notes__)
        assert "workspace-identity-log-secret" not in str(caught.value)
        assert path.read_bytes() == content
    path.write_bytes(original)
    assert identity_entry(tmp_path, expected) == expected
    assert path.read_bytes() == original


@pytest.mark.parametrize("stage", ["resolve", "read", "stat", "directory", "create", "flush", "publish", "sync_directory"])
@pytest.mark.parametrize("native_path", ["/private/workspace-marker", r"C:\private\workspace-marker", r"\\server\private\workspace-marker"])
def test_native_identity_io_error_keeps_category_codes_cause_and_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    stage: str, native_path: str,
    identity_log_failure: OSError | None,
) -> None:
    expected = identity.load_or_create_workspace_id(tmp_path)
    path = identity.workspace_identity_path(tmp_path)
    original = path.read_bytes()
    creating = stage in {"create", "flush", "publish", "sync_directory"}
    io_path = identity.native_io_path(path)
    if creating:
        path.unlink()
    before = path.read_bytes() if path.exists() else None
    raw = PermissionError(errno.EACCES, f"原生身份访问失败: {native_path}", native_path)
    real_read, real_stat, real_mkdir = Path.read_text, Path.stat, Path.mkdir
    real_resolve = Path.resolve
    real_open = identity.os.open

    def read(target: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if target == io_path:
            raise raw
        return real_read(target, encoding=encoding, errors=errors)

    def stat(target: Path, *args: object, **kwargs: object):
        if target == io_path:
            raise raw
        return real_stat(target, *args, **kwargs)

    def mkdir(target: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if target == io_path.parent:
            raise raw
        real_mkdir(target, mode=mode, parents=parents, exist_ok=exist_ok)

    def open_file(target, *args, **kwargs):
        if target.parent == io_path.parent and target.name.startswith(f".{path.name}."):
            raise raw
        return real_open(target, *args, **kwargs)

    def flush(descriptor: int) -> None:
        raise raw

    def publish(source: Path, destination: Path) -> None:
        raise raw

    def sync_directory(directory: Path) -> None:
        raise raw

    def resolve(target: Path, strict: bool = False) -> Path:
        if target == tmp_path:
            raise raw
        return real_resolve(target, strict=strict)

    with monkeypatch.context() as patch:
        if stage == "resolve":
            patch.setattr(Path, "resolve", resolve)
        elif stage == "read":
            patch.setattr(Path, "read_text", read)
        elif stage == "stat":
            patch.setattr(Path, "stat", stat)
        elif stage == "directory":
            patch.setattr(Path, "mkdir", mkdir)
        elif stage == "create":
            patch.setattr(identity.os, "open", open_file)
        elif stage == "flush":
            patch.setattr(identity.os, "fsync", flush)
        elif stage == "publish":
            patch.setattr(identity.os, "link", publish)
        else:
            patch.setattr(identity, "fsync_directory", sync_directory)
        with caplog.at_level(logging.ERROR), pytest.raises(PermissionError) as caught:
            identity.load_or_create_workspace_id(tmp_path)
        projected = caught.value
        assert projected is not raw
        assert projected.__cause__ is raw
        assert projected.errno == raw.errno
        assert projected.filename is None and projected.filename2 is None
        assert str(path) not in str(projected) and native_path not in str(projected)
        assert f"stage={stage}" in str(projected)
        assert "artifact=workspace_identity" in str(projected)
        assert raw.filename in caplog.text
        assert any(record.exc_info is not None and record.exc_info[1] is raw for record in caplog.records)
        if identity_log_failure is not None:
            assert "diagnostic_sink_error=OSError" in str(projected)
            assert any(str(identity_log_failure) in note for note in raw.__notes__)
        assert "workspace-identity-log-secret" not in str(projected)
    if stage != "sync_directory":
        assert (path.read_bytes() if path.exists() else None) == before
    else:
        # 目录屏障失败也不能撤销或改写已经发布的完整 UUID。
        before = path.read_bytes()
    recovered = identity.load_or_create_workspace_id(tmp_path)
    assert identity.read_workspace_id(tmp_path) == recovered
    assert [item.name for item in path.parent.iterdir()] == [path.name]
    if not creating:
        assert recovered == expected and path.read_bytes() == original
    elif stage == "sync_directory":
        assert path.read_bytes() == before


@pytest.mark.parametrize("concurrent", [False, True])
def test_binding_mismatch_exposes_only_expected_and_actual_uuid(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, concurrent: bool,
    identity_log_failure: OSError | None,
) -> None:
    actual = identity.load_or_create_workspace_id(tmp_path)
    expected = str(uuid4())
    path = identity.workspace_identity_path(tmp_path)
    original = path.read_bytes()
    io_path = identity.native_io_path(path)
    if concurrent:
        real_stat = Path.stat

        def stat(target: Path, *args, **kwargs):
            if target == io_path:
                raise FileNotFoundError(errno.ENOENT, "只让原stat观察不到并发创建")
            return real_stat(target, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as caught:
        identity.bind_workspace_id(tmp_path, expected)
    assert f"expected={expected}, actual={actual}" in str(caught.value)
    assert str(path) not in str(caught.value)
    assert str(path) in caplog.text
    assert caught.value.__cause__ is not None
    if identity_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(caught.value)
        assert any(str(identity_log_failure) in note for note in caught.value.__cause__.__notes__)
    assert "workspace-identity-log-secret" not in str(caught.value)
    assert path.read_bytes() == original


def test_non_file_identity_is_never_replaced_or_reported_as_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, identity_log_failure: OSError | None,
) -> None:
    path = identity.workspace_identity_path(tmp_path)
    path.mkdir(parents=True)
    marker = path / "marker"
    marker.write_text("keep")
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as caught:
        identity.load_or_create_workspace_id(tmp_path)
    assert str(path) not in str(caught.value) and "不是文件" in str(caught.value)
    assert str(path) in caplog.text
    if identity_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(caught.value)
    assert "workspace-identity-log-secret" not in str(caught.value)
    assert marker.read_text() == "keep"


def test_concurrent_creator_read_failure_keeps_read_stage_and_direct_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    identity_log_failure: OSError | None,
) -> None:
    expected = identity.load_or_create_workspace_id(tmp_path)
    path = identity.workspace_identity_path(tmp_path)
    original = path.read_bytes()
    raw = PermissionError(errno.EACCES, "并发创建后的身份读取拒绝", str(path))
    io_path = identity.native_io_path(path)
    real_stat = Path.stat
    real_read = Path.read_text

    def stat(target: Path, *args, **kwargs):
        if target == io_path:
            raise FileNotFoundError(errno.ENOENT, "只让原stat观察不到并发创建")
        return real_stat(target, *args, **kwargs)

    def read(target: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if target == io_path:
            raise raw
        return real_read(target, encoding=encoding, errors=errors)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        patch.setattr(Path, "read_text", read)
        with caplog.at_level(logging.ERROR), pytest.raises(PermissionError) as caught:
            identity.load_or_create_workspace_id(tmp_path)
        assert caught.value.__cause__ is raw
        assert "stage=read" in str(caught.value) and "stage=create" not in str(caught.value)
        assert str(path) not in str(caught.value)
        assert len([record for record in caplog.records if record.exc_info is not None and record.exc_info[1] is raw]) == 1
        if identity_log_failure is not None:
            assert "diagnostic_sink_error=OSError" in str(caught.value)
        assert "workspace-identity-log-secret" not in str(caught.value)
    assert path.read_bytes() == original
    assert identity.load_or_create_workspace_id(tmp_path) == expected


@pytest.mark.parametrize("publish_fails", [False, True], ids=["published", "not-published"])
def test_candidate_cleanup_failure_preserves_publication_result_and_both_causes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish_fails: bool,
) -> None:
    path = identity.workspace_identity_path(tmp_path)
    publish_error = PermissionError(errno.EACCES, "发布身份失败", str(path))
    cleanup_error = PermissionError(errno.EIO, "删除候选文件失败", str(path))
    original_unlink = Path.unlink

    def publish(source: Path, destination: Path) -> None:
        raise publish_error

    def unlink(target: Path, missing_ok: bool = False) -> None:
        if target.name.startswith(f".{path.name}."):
            raise cleanup_error
        original_unlink(target, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        if publish_fails:
            patch.setattr(identity.os, "link", publish)
        with pytest.raises(ExceptionGroup if publish_fails else PermissionError) as caught:
            identity.load_or_create_workspace_id(tmp_path)
    failure = caught.value
    if publish_fails:
        assert isinstance(failure, ExceptionGroup)
        primary, failure = failure.exceptions
        assert primary.__cause__ is publish_error
        assert "stage=publish" in str(primary)
    assert failure.__cause__ is cleanup_error
    assert "stage=remove_candidate" in str(failure)
    assert path.exists() is not publish_fails
    candidates = list(path.parent.glob(f".{path.name}.*.tmp"))
    assert len(candidates) == 1
    candidates[0].unlink()
    if not publish_fails:
        before = path.read_bytes()
        identity.load_or_create_workspace_id(tmp_path)
        assert path.read_bytes() == before


@pytest.mark.skipif(sys.platform != "linux", reason="真实Linux符号链接循环；不替代Windows原生验证")
def test_native_symlink_loop_preserves_failure_and_creates_no_identity(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, identity_log_failure: OSError | None,
) -> None:
    left, right = tmp_path / "left", tmp_path / "right"
    left.symlink_to(right)
    right.symlink_to(left)
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as caught:
        identity.load_or_create_workspace_id(left)
    assert str(left) not in str(caught.value) and str(right) not in str(caught.value)
    assert "artifact=workspace_identity" in str(caught.value) and "stage=resolve" in str(caught.value)
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(left) in caplog.text or str(right) in caplog.text
    assert left.readlink() == right and right.readlink() == left
    assert sorted(path.name for path in tmp_path.iterdir()) == ["left", "right"]
    if identity_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(caught.value)
    assert "workspace-identity-log-secret" not in str(caught.value)


@pytest.mark.parametrize("value,reason", [
    ("/private/invalid-workspace-id", "必须是标准 UUID"),
    ("00000000-0000-4000-8000-00000000000A", "必须使用标准 UUID 文本"),
])
def test_identity_input_rejection_preserves_original_public_rule_when_logging_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, identity_log_failure: OSError | None,
    value: str, reason: str,
) -> None:
    source = tmp_path / "identity.json"
    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError) as caught:
        identity.validate_workspace_id(value, source=source)
    expected = "Workspace 后端工作区 ID " + reason
    if identity_log_failure is not None:
        expected += ", diagnostic_sink_error=OSError"
    assert str(caught.value) == expected
    assert caught.value.__cause__ is not None
    assert str(source) in caplog.text and repr(value) in caplog.text
    assert str(source) not in str(caught.value) and value not in str(caught.value)
    assert "workspace-identity-log-secret" not in str(caught.value)
    assert not source.exists() and not (tmp_path / ".bkyd").exists()
