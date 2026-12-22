import base64
import errno
import json
import logging
import os
import time
from pathlib import Path

import pytest

from app.core.filesystem import _atomic as atomic_fs
from app.core.filesystem import restrict_private_path_access
from app.runtime import chatgpt_auth
from app.runtime.chatgpt_auth import (
    ensure_chatgpt_oauth_ready,
    ensure_litellm_chatgpt_model_capabilities,
    is_chatgpt_oauth_provider,
    read_ready_chatgpt_account,
    resolve_chatgpt_auth_files,
)


def _set_test_home(monkeypatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    # TODO: Windows 的 pathlib.expanduser 使用 USERPROFILE，不读取 HOME。
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(home))


def _access_token(expires_at: int, *, account_id: str | None = None) -> str:
    payload: dict[str, object] = {"exp": expires_at}
    if account_id is not None:
        payload["https://api.openai.com/auth"] = {
            "chatgpt_account_id": account_id,
        }
    claims = base64.urlsafe_b64encode(
        json.dumps(payload).encode()
    ).decode().rstrip("=")
    return f"header.{claims}.signature"


def _write_codex_auth(path: Path, *, access_token: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": access_token or _access_token(2_000_000_000),
                    "refresh_token": "codex-refresh",
                    "id_token": "codex-id",
                    "account_id": "account-1",
                }
            }
        ),
        encoding="utf-8",
    )


def test_chatgpt_auth_defaults_to_backyard_user_directory(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "backyard-home"))
    monkeypatch.delenv("CHATGPT_TOKEN_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    _set_test_home(monkeypatch, tmp_path / "home")

    files = resolve_chatgpt_auth_files({})

    assert files.installed == (tmp_path / "backyard-home" / "auth" / "chatgpt" / "auth.json").resolve()
    assert "CHATGPT_TOKEN_DIR" not in os.environ


def test_chatgpt_auth_preserves_explicit_token_directory(
    monkeypatch,
    tmp_path: Path,
) -> None:
    explicit_dir = tmp_path / "custom-chatgpt-auth"
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(explicit_dir))
    monkeypatch.setenv("CHATGPT_AUTH_FILE", "custom.json")
    _set_test_home(monkeypatch, tmp_path / "home")

    files = resolve_chatgpt_auth_files({})

    assert files.installed == explicit_dir.resolve() / "custom.json"


@pytest.mark.parametrize("custom_codex_home", [False, True])
def test_chatgpt_auth_migrates_codex_tokens_once(monkeypatch, tmp_path: Path, custom_codex_home: bool) -> None:
    home = tmp_path / "home"
    _set_test_home(monkeypatch, home)
    codex_home = tmp_path / "codex-home" if custom_codex_home else home / ".codex"
    if custom_codex_home:
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
    source = codex_home / "auth.json"
    _write_codex_auth(source)
    original = source.read_bytes()
    backyard_home = tmp_path / "backyard-home"
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    monkeypatch.delenv("CHATGPT_TOKEN_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)

    files = resolve_chatgpt_auth_files({})
    ensure_chatgpt_oauth_ready(files)
    target = files.installed
    migrated = json.loads(target.read_text(encoding="utf-8"))
    assert source.read_bytes() == original

    assert migrated == {
        "access_token": _access_token(2_000_000_000),
        "refresh_token": "codex-refresh",
        "id_token": "codex-id",
        "expires_at": 2_000_000_000,
        "account_id": "account-1",
    }
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600
        assert target.parent.stat().st_mode & 0o777 == 0o700

    installed = {**migrated, "refresh_token": "rotated-by-backyard"}
    target.write_text(json.dumps(installed), encoding="utf-8")
    _write_codex_auth(source, access_token=_access_token(2_100_000_000))
    ensure_chatgpt_oauth_ready(files)

    assert json.loads(target.read_text(encoding="utf-8")) == installed


def test_chatgpt_auth_derives_missing_account_id_from_current_codex_jwt(
    monkeypatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    source = home / ".codex" / "auth.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": _access_token(2_000_000_000),
                    "refresh_token": "codex-refresh",
                    "id_token": _access_token(
                        2_000_000_000,
                        account_id="jwt-account",
                    ),
                }
            }
        ),
        encoding="utf-8",
    )
    _set_test_home(monkeypatch, home)
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "backyard-home"))
    monkeypatch.delenv("CHATGPT_TOKEN_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)

    files = resolve_chatgpt_auth_files({})
    ensure_chatgpt_oauth_ready(files)
    migrated = json.loads(files.installed.read_text(encoding="utf-8"))

    assert migrated["account_id"] == "jwt-account"


def test_chatgpt_oauth_provider_requires_explicit_auth_shape() -> None:
    assert is_chatgpt_oauth_provider(
        {"auth": {"type": "oauth", "method": "chatgpt"}}
    )
    assert not is_chatgpt_oauth_provider({"auth": {"type": "oauth"}})


def test_expired_chatgpt_auth_is_replaced_by_valid_codex_auth(
    monkeypatch,
    tmp_path: Path,
) -> None:
    now = int(time.time())
    home = tmp_path / "home"
    backyard_home = tmp_path / "backyard-home"
    _set_test_home(monkeypatch, home)
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    monkeypatch.delenv("CHATGPT_TOKEN_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    files = resolve_chatgpt_auth_files({})
    target = files.installed
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {
                "access_token": _access_token(now - 60),
                "refresh_token": "stale-refresh",
                "id_token": "stale-id",
                "expires_at": now - 60,
                "account_id": "stale-account",
            }
        ),
        encoding="utf-8",
    )
    restrict_private_path_access(target)
    _write_codex_auth(
        home / ".codex" / "auth.json",
        access_token=_access_token(now + 3600),
    )

    ensure_chatgpt_oauth_ready(files)

    refreshed = json.loads(target.read_text(encoding="utf-8"))
    assert refreshed["access_token"] == _access_token(now + 3600)
    assert refreshed["refresh_token"] == "codex-refresh"
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600


def test_expired_chatgpt_auth_fails_fast_without_valid_codex_auth(
    monkeypatch,
    tmp_path: Path,
) -> None:
    now = int(time.time())
    home = tmp_path / "home"
    token_dir = tmp_path / "chatgpt-auth"
    token_dir.mkdir()
    target = token_dir / "auth.json"
    target.write_text(
        json.dumps(
            {
                "access_token": _access_token(now - 60),
                "expires_at": now - 60,
            }
        ),
        encoding="utf-8",
    )
    restrict_private_path_access(target)
    _set_test_home(monkeypatch, home)
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(token_dir))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)

    with pytest.raises(RuntimeError, match="codex login"):
        ensure_chatgpt_oauth_ready(resolve_chatgpt_auth_files({}))


def test_cooldown_account_read_never_imports_or_replaces_codex_credentials(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    backyard_home = tmp_path / "backyard-home"
    _set_test_home(monkeypatch, home)
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    monkeypatch.delenv("CHATGPT_TOKEN_DIR", raising=False)
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    _write_codex_auth(home / ".codex" / "auth.json")
    files = resolve_chatgpt_auth_files({})
    auth_file = files.installed
    assert read_ready_chatgpt_account(files) is None
    assert not auth_file.exists()
    assert "CHATGPT_TOKEN_DIR" not in os.environ

    ensure_chatgpt_oauth_ready(files)
    assert read_ready_chatgpt_account(files) == "account-1"
    original = json.loads(auth_file.read_bytes())
    expired = json.dumps({**original, "expires_at": 0, "account_id": "expired-account"}).encode()
    auth_file.write_bytes(expired)
    assert read_ready_chatgpt_account(files) is None
    assert auth_file.read_bytes() == expired
    assert ensure_chatgpt_oauth_ready(files) == "account-1"
    auth_file.write_bytes(b"[]")
    with pytest.raises(TypeError, match="JSON 对象"):
        read_ready_chatgpt_account(files)
    assert auth_file.read_bytes() == b"[]"


@pytest.fixture(params=[False, True], ids=["log-ok", "log-failed"])
def auth_log_failure(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> OSError | None:
    if not request.param:
        return None
    failure = OSError("日志输出失败 /private/auth-log-secret")
    original = logging.Logger.callHandlers

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        original(logger, record)
        if record.getMessage().startswith((
            "OAuth 凭据访问失败:", "ChatGPT OAuth 凭据缺少 access_token。artifact=", "Codex 认证文件缺少 tokens 对象: artifact=",
        )):
            raise failure

    monkeypatch.setattr(logging.Logger, "callHandlers", call_handlers)
    return failure


@pytest.fixture(params=["target", "migration", "refresh"])
def auth_read_case(request, monkeypatch, tmp_path):
    home = tmp_path / "home"
    _set_test_home(monkeypatch, home)
    token_dir = tmp_path / "private-auth-location"
    target = token_dir / "auth.json"
    source = home / ".codex/auth.json"
    monkeypatch.setenv("CHATGPT_TOKEN_DIR", str(token_dir))
    monkeypatch.delenv("CHATGPT_AUTH_FILE", raising=False)
    _write_codex_auth(source)
    if request.param != "migration":
        token_dir.mkdir()
        target.write_text(json.dumps({
            "access_token": _access_token(2_000_000_000),
            "expires_at": 0 if request.param == "refresh" else 2_000_000_000,
        }), encoding="utf-8")
        restrict_private_path_access(target)
    if request.param == "target":
        source = target
    files = resolve_chatgpt_auth_files({})

    def invoke():
        return ensure_chatgpt_oauth_ready(files)

    artifact = "chatgpt_auth" if request.param == "target" else "codex_auth"
    return source, target, invoke, artifact


def test_auth_missing_fields_keep_location_in_diagnostics(auth_read_case, caplog, auth_log_failure):
    source, target, invoke, artifact = auth_read_case
    original = source.read_bytes()
    source.write_bytes(b"{}\n")
    target_before = target.read_bytes() if target.exists() else None
    category = ValueError if artifact == "chatgpt_auth" else TypeError

    with pytest.raises(category) as caught:
        invoke()

    assert f"artifact={artifact}: stage=validate" in str(caught.value)
    original_error = caught.value.__cause__
    assert type(original_error) is category
    if auth_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(caught.value)
        assert any(str(auth_log_failure) in note for note in original_error.__notes__)
    else:
        assert "diagnostic_sink_error" not in str(caught.value)
    assert "auth-log-secret" not in str(caught.value)
    assert str(source) not in str(caught.value)
    assert str(source) in caplog.text
    assert source.read_bytes() == b"{}\n"
    assert (target.read_bytes() if target.exists() else None) == target_before
    source.write_bytes(original)
    invoke()
    assert json.loads(target.read_bytes())["access_token"] == _access_token(2_000_000_000)


@pytest.mark.parametrize("category,code,native", [
    (PermissionError, errno.EACCES, "/private-auth-marker/auth.json"),
    (FileNotFoundError, errno.ENOENT, r"C:\private-auth-marker\auth.json"),
    (OSError, errno.EIO, r"\\private-auth-marker\share\auth.json"),
])
def test_auth_read_errors_keep_native_cause_and_retry(
    auth_read_case, monkeypatch, caplog, category, code, native, auth_log_failure,
):
    source, target, invoke, artifact = auth_read_case
    source_before = source.read_bytes()
    target_before = target.read_bytes() if target.exists() else None
    original_read = Path.read_text
    failure = category(code, f"读取失败 {native}", native)

    def read_text(path, *args, **kwargs):
        if path == source:
            raise failure
        return original_read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if artifact == "chatgpt_auth":
            def fail_open(path):
                assert path == source
                raise failure

            patch.setattr(chatgpt_auth, "open_private_file", fail_open)
        else:
            patch.setattr(Path, "read_text", read_text)
        with pytest.raises(category) as caught:
            invoke()

    error = caught.value
    assert type(error) is category
    assert error.errno == code and error.filename is None
    assert getattr(error, "winerror", None) == getattr(failure, "winerror", None)
    assert error.__cause__ is failure
    if auth_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(error)
        assert any(str(auth_log_failure) in note for note in failure.__notes__)
    else:
        assert "diagnostic_sink_error" not in str(error)
    assert "auth-log-secret" not in str(error)
    assert f"artifact={artifact}: stage=read" in str(error)
    assert native not in str(error) and str(source) not in str(error)
    assert str(source) in caplog.text and native in caplog.text
    assert f"{category.__name__}: {failure}" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert source.read_bytes() == source_before
    assert (target.read_bytes() if target.exists() else None) == target_before
    invoke()
    assert json.loads(target.read_bytes())["access_token"] == _access_token(2_000_000_000)


def test_auth_json_error_keeps_original_parse_coordinates(auth_read_case, caplog):
    source, _, invoke, _ = auth_read_case
    source.write_bytes(b'{\n"access_token":\n}')
    with pytest.raises(json.JSONDecodeError) as caught:
        invoke()
    assert (caught.value.lineno, caught.value.colno) == (3, 1)
    assert str(source) not in str(caught.value)
    assert not caplog.records


@pytest.mark.parametrize("auth_read_case,stage", [
    *[(mode, stage) for mode in ("migration", "refresh")
      for stage in ("prepare", "create_temp", "permissions", "fsync", "publish")],
], indirect=["auth_read_case"])
def test_auth_publication_failure_preserves_files_and_closes_descriptor(
    auth_read_case, monkeypatch, caplog, stage, auth_log_failure,
):
    source, target, invoke, _ = auth_read_case
    source_before = source.read_bytes()
    target_before = target.read_bytes() if target.exists() else None
    failure = (RuntimeError(f"ACL失败 private-publish-marker {target}") if stage == "permissions"
               else PermissionError(errno.EACCES, "private-publish-marker", str(target)))
    descriptors = []
    original_mkstemp = atomic_fs.tempfile.mkstemp
    original_mkdir = Path.mkdir
    original_permissions = chatgpt_auth.restrict_private_path_access

    def mkstemp(*args, **kwargs):
        if stage == "create_temp":
            raise failure
        fd, name = original_mkstemp(*args, **kwargs)
        descriptors.append(fd)
        return fd, name

    def mkdir(path, *args, **kwargs):
        if stage == "prepare" and path == target.parent:
            raise failure
        return original_mkdir(path, *args, **kwargs)

    def permissions(path, *, is_directory=False, descriptor=None):
        if stage == "permissions":
            assert is_directory and not descriptors
            raise failure
        return original_permissions(path, is_directory=is_directory, descriptor=descriptor)

    def fail(*args, **kwargs):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(atomic_fs.tempfile, "mkstemp", mkstemp)
        patch.setattr(Path, "mkdir", mkdir)
        patch.setattr(chatgpt_auth, "restrict_private_path_access", permissions)
        if stage == "fsync":
            patch.setattr(os, "fsync", fail)
        elif stage == "publish":
            if target_before is None:
                patch.setattr(atomic_fs, "rename_entry_exclusive", fail)
            else:
                patch.setattr(os, "replace", fail)
        with pytest.raises(type(failure)) as caught:
            invoke()
    for descriptor in descriptors:
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    error = caught.value
    expected_stage = (("publish_exclusive" if target_before is None else "replace")
                      if stage == "publish" else stage)
    assert f"artifact=chatgpt_auth: stage={expected_stage}" in str(error)
    assert type(error) is type(failure) and error.__cause__ is failure
    if auth_log_failure is not None:
        assert "diagnostic_sink_error=OSError" in str(error)
        assert any(str(auth_log_failure) in note for note in failure.__notes__)
    else:
        assert "diagnostic_sink_error" not in str(error)
    assert "auth-log-secret" not in str(error)
    if isinstance(error, OSError):
        assert error.errno == errno.EACCES and error.filename is None
    assert "private-publish-marker" not in str(error) and str(target) not in str(error)
    assert str(target) in caplog.text and "private-publish-marker" in caplog.text
    assert "codex-refresh" not in caplog.text and "codex-id" not in caplog.text
    assert source.read_bytes() == source_before
    assert (target.read_bytes() if target.exists() else None) == target_before
    assert list(target.parent.glob(".auth.json.*")) == []
    invoke()
    assert json.loads(target.read_bytes())["access_token"] == _access_token(2_000_000_000)


@pytest.mark.parametrize("auth_read_case", ["migration", "refresh"], indirect=True)
def test_auth_failed_publication_and_cleanup_keep_both_causes(auth_read_case, monkeypatch, auth_log_failure):
    source, target, invoke, _ = auth_read_case
    target_before = target.read_bytes() if target.exists() else None
    source_before = source.read_bytes()
    publication_error = OSError(errno.EIO, "private-publish-error", str(target))
    cleanup_error = PermissionError(errno.EACCES, "private-cleanup-error", str(target.parent))
    original_unlink = Path.unlink

    def fail(*args, **kwargs):
        raise publication_error

    def unlink(path, *args, **kwargs):
        if path.name.startswith(".auth.json."):
            raise cleanup_error
        return original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        patch.setattr(Path, "unlink", unlink)
        with pytest.raises(ExceptionGroup) as caught:
            invoke()
    primary, cleanup = caught.value.exceptions
    assert primary.__cause__ is publication_error
    assert cleanup.__cause__ is cleanup_error
    for wrapped, original in ((primary, publication_error), (cleanup, cleanup_error)):
        if auth_log_failure is not None:
            assert "diagnostic_sink_error=OSError" in str(wrapped)
            assert any(str(auth_log_failure) in note for note in original.__notes__)
        else:
            assert "diagnostic_sink_error" not in str(wrapped)
        assert "auth-log-secret" not in str(wrapped)
    assert caught.value.__cause__ is primary
    assert "private-" not in str(caught.value) and str(target) not in str(caught.value)
    assert source.read_bytes() == source_before
    assert (target.read_bytes() if target.exists() else None) == target_before
    invoke()
    assert json.loads(target.read_bytes())["access_token"] == _access_token(2_000_000_000)


@pytest.mark.parametrize("auth_read_case", ["migration"], indirect=True)
def test_auth_migration_does_not_replace_concurrent_winner(auth_read_case, monkeypatch):
    _, target, invoke, _ = auth_read_case
    winner = b'{"access_token":"concurrent-winner","expires_at":2000000000}\n'
    rename = atomic_fs.rename_entry_exclusive

    def publish(source, destination):
        target.write_bytes(winner)
        restrict_private_path_access(target)
        return rename(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(atomic_fs, "rename_entry_exclusive", publish)
        invoke()
    assert target.read_bytes() == winner
    assert list(target.parent.glob(".auth.json.*")) == []


def test_gpt_56_capabilities_register_only_while_litellm_is_missing_support(
    monkeypatch,
) -> None:
    registered: list[dict] = []
    monkeypatch.setattr(
        "litellm.utils.supports_native_streaming",
        lambda **_: False,
    )
    monkeypatch.setattr("litellm.register_model", registered.append)

    assert ensure_litellm_chatgpt_model_capabilities("gpt-5.6-luna") is True
    assert registered[0]["chatgpt/gpt-5.6-luna"]["supports_native_streaming"] is True

    registered.clear()
    monkeypatch.setattr(
        "litellm.utils.supports_native_streaming",
        lambda **_: True,
    )
    assert ensure_litellm_chatgpt_model_capabilities("gpt-5.6-luna") is False
    assert registered == []
