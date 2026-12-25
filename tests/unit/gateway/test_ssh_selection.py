from __future__ import annotations

import errno
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.trace_middleware import TraceMiddleware
from app.gateway import ssh_command, ssh_config
from app.gateway.auth import verify_gateway_token
from app.gateway.config import ConfiguredRemoteGateway
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.routes import workspaces_lifecycle
from app.gateway.routes._shared import get_registry
from app.gateway.ssh_command import build_ssh_command, ssh_path_option
from app.gateway.ssh_config import (
    UserSshHost,
    list_user_ssh_hosts,
    resolve_user_ssh_host,
)
from app.gateway.ssh_connections import resolve_ssh_connection_request
from app.schemas.gateway.ssh import AddRemoteGatewayRequest


@pytest.fixture
def ssh_config_with_includes(tmp_path: Path) -> Path:
    included_path = tmp_path / "included.conf"
    included_path.write_text(
        "Host jump\n  HostName jump.example.com\n  User ops\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "config"
    config_path.write_text(
        "\n".join(
            [
                "Host dev",
                "  HostName dev.example.com",
                "  User developer",
                "Include " + str(included_path),
                "Host *.internal",
                "  User ignored-pattern",
            ]
        ),
        encoding="utf-8",
    )
    return config_path


@pytest.fixture
def stub_ssh_config_resolution(monkeypatch: pytest.MonkeyPatch) -> Mock:
    options = {
        "dev": "hostname dev.example.com\nuser developer\nport 2222\n",
        "jump": "hostname jump.example.com\nuser ops\nport 22\n",
    }

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        alias = command[-1]
        return subprocess.CompletedProcess(command, 0, options[alias], "")

    process = Mock(side_effect=run)
    monkeypatch.setattr(ssh_config, "capture_ssh_command", process)
    return process


def test_user_ssh_config_lists_concrete_hosts_and_includes(
    ssh_config_with_includes: Path,
    stub_ssh_config_resolution: Mock,
):
    hosts = list_user_ssh_hosts(ssh_config_with_includes)

    assert hosts == ["dev", "jump"]
    stub_ssh_config_resolution.assert_not_called()
    assert (
        resolve_user_ssh_host("dev", ssh_config_with_includes).hostname
        == "dev.example.com"
    )
    with pytest.raises(ValueError, match="不存在 Host"):
        resolve_user_ssh_host("missing", ssh_config_with_includes)


def test_windows_ssh_uses_system_openssh_when_path_is_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    system_ssh = tmp_path / "System32" / "OpenSSH" / "ssh.exe"
    system_ssh.parent.mkdir(parents=True)
    system_ssh.touch()
    monkeypatch.setattr(ssh_command.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    which = Mock(return_value=None)
    monkeypatch.setattr(ssh_command.shutil, "which", which)

    assert ssh_command.ssh_executable() == str(system_ssh)
    user_ssh = tmp_path / "user" / "ssh.exe"
    which.return_value = str(user_ssh)
    assert ssh_command.ssh_executable() == str(user_ssh)


@pytest.fixture
def rejected_ssh_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> tuple[Path, str, Mock]:
    config = tmp_path / "config"
    config.write_text("Host dev\n  HostName example.invalid\n  User developer\n", encoding="utf-8")
    path = str(request.param)
    detail = f"{path} line 3: Bad configuration option: unknownoption"
    run = Mock(return_value=subprocess.CompletedProcess(["ssh", "-G", "dev"], 255,
                                                        f"stdout: {detail}", f"stderr: {detail}"))
    monkeypatch.setattr(ssh_config, "capture_ssh_command", run)
    return config, detail, run


@pytest.mark.parametrize("rejected_ssh_config", [
    "/private/ssh-config-location-marker/config", r"C:\Users\ssh-config-location-marker\config",
    r"\\ssh-config-location-marker\share\config",
], indirect=True)
def test_ssh_config_failure_keeps_raw_process_output_in_diagnostics(
    rejected_ssh_config: tuple[Path, str, Mock], caplog: pytest.LogCaptureFixture,
) -> None:
    config, detail, run = rejected_ssh_config
    with pytest.raises(RuntimeError) as raised:
        resolve_user_ssh_host("dev", config)
    assert str(raised.value) == "解析 SSH Host dev 失败: stage=effective_config, returncode=255"
    assert "ssh-config-location-marker" not in str(raised.value)
    assert f"stdout: {detail}" in caplog.text
    assert f"stderr: {detail}" in caplog.text
    run.assert_called_once_with(["ssh", "-G", "dev"])


@pytest.mark.parametrize("rejected_ssh_config", [
    "/private/ssh-config-location-marker/config", r"C:\Users\ssh-config-location-marker\config",
    r"\\ssh-config-location-marker\share\config",
], indirect=True)
def test_ssh_config_process_failure_survives_diagnostic_sink_failure(
    rejected_ssh_config: tuple[Path, str, Mock],
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    config, detail, run = rejected_ssh_config
    sink = OSError(errno.ENOSPC, "log sink", "/private/ssh-log-location-marker/log")
    emit = Mock(side_effect=sink)
    monkeypatch.setattr(caplog.handler, "emit", emit)
    with pytest.raises(RuntimeError) as raised:
        resolve_user_ssh_host("dev", config)
    assert str(raised.value) == (
        "解析 SSH Host dev 失败: stage=effective_config, returncode=255, diagnostic_sink_error=OSError"
    )
    assert "location-marker" not in str(raised.value)
    emit.assert_called_once()
    diagnostic = emit.call_args.args[0].getMessage()
    original = raised.value.__cause__
    assert isinstance(original, RuntimeError)
    assert f"stdout: {detail}" in diagnostic and f"stderr: {detail}" in diagnostic
    notes = "\n".join(original.__notes__)
    assert f"stdout: {detail}" in notes and f"stderr: {detail}" in notes
    assert str(sink) in notes
    run.assert_called_once_with(["ssh", "-G", "dev"])
    # 配置修复后同入口重新解析，不因日志次错缓存失败或空连接清单。
    run.return_value = subprocess.CompletedProcess(["ssh", "-G", "dev"], 0, "hostname example.invalid\nuser developer\nport 22\n", "")
    assert resolve_user_ssh_host("dev", config).hostname == "example.invalid"
    assert run.call_count == 2


@pytest.fixture
def unreadable_ssh_config(
    ssh_config_with_includes: Path, monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> tuple[Path, OSError | UnicodeError, Mock]:
    location, error_kind, native_path = request.param
    config = ssh_config_with_includes
    target = config if location == "root" else config.with_name("included.conf")
    error = (
        PermissionError(errno.EACCES, f"无法读取 {native_path}", str(target))
        if error_kind == "permission"
        else UnicodeDecodeError("utf-8", b"\xff", 0, 1, f"编码错误 {native_path}")
    )
    read_text = Path.read_text
    attempts = Mock()

    def read(path: Path, *args, **kwargs):
        if path == target:
            attempts()
            if attempts.call_count == 1:
                raise error
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    return config, error, attempts


@pytest.mark.parametrize("unreadable_ssh_config", [
    (location, error_kind, native_path)
    for location in ("root", "include")
    for error_kind in ("permission", "encoding")
    for native_path in (
        "/private/ssh-read-location-marker/config",
        r"C:\Users\ssh-read-location-marker\config",
        r"\\ssh-read-location-marker\share\config",
    )
], indirect=True)
@pytest.mark.parametrize("entry", ["list", "resolve"])
def test_ssh_config_read_failure_keeps_native_details_only_in_diagnostics(
    unreadable_ssh_config: tuple[Path, OSError | UnicodeError, Mock],
    stub_ssh_config_resolution: Mock, entry: str, caplog: pytest.LogCaptureFixture,
) -> None:
    config, original, attempts = unreadable_ssh_config
    with pytest.raises((OSError, UnicodeError)) as failed:
        if entry == "list":
            list_user_ssh_hosts(config)
        else:
            resolve_user_ssh_host("dev", config)
    expected = f"读取 SSH Host 配置失败: stage=config_read, type={type(original).__name__}"
    if isinstance(original, OSError):
        assert isinstance(failed.value, OSError)
        expected = f"[Errno {original.errno}] {expected}, errno={original.errno}"
        assert type(failed.value) is type(original)
        assert failed.value.errno == original.errno
        assert failed.value.filename is None
    assert str(failed.value) == expected
    assert "ssh-read-location-marker" not in str(failed.value)
    assert failed.value.__cause__ is original
    record, = [record for record in caplog.records if "stage=config_read" in record.getMessage()]
    assert str(original) in record.getMessage()
    attempts.assert_called_once()
    stub_ssh_config_resolution.assert_not_called()
    # 同入口的显式重试重新读取，不能把失败当成空清单或丢失 Include。
    if entry == "list":
        assert list_user_ssh_hosts(config) == ["dev", "jump"]
    else:
        assert resolve_user_ssh_host("dev", config).hostname == "dev.example.com"
    assert attempts.call_count == 2


@pytest.mark.parametrize("separator", [" ", "=", " = ", "= ", "\t=\t"])
def test_ssh_host_and_include_accept_openssh_assignment_syntax(
    tmp_path: Path, stub_ssh_config_resolution: Mock, separator: str,
) -> None:
    included = tmp_path / "config=有 空格.conf"
    included.write_text(f"Host{separator}jump\n", encoding="utf-8")
    config = tmp_path / "config"
    config.write_text(f'  Host{separator}dev\nInclude{separator}"{included}" # 注释\n', encoding="utf-8")

    assert list_user_ssh_hosts(config) == ["dev", "jump"]
    assert resolve_user_ssh_host("jump", config).hostname == "jump.example.com"


@pytest.mark.parametrize("separator", [" ", "=", " = "])
def test_windows_ssh_include_keeps_backslashes_and_removes_quotes(
    monkeypatch: pytest.MonkeyPatch,
    separator: str,
) -> None:
    monkeypatch.setattr("app.gateway.ssh_config.os.name", "nt")

    tokens = ssh_config._split_config_line(
        'Include' + separator + r'"C:\Users\Jöhn Doe\.ssh\config=d\*.conf" # nested config'
    )

    assert tokens == ["Include", r"C:\Users\Jöhn Doe\.ssh\config=d\*.conf"]


def test_ssh_command_preserves_config_alias_and_explicit_connection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    known_hosts_path = tmp_path / "known_hosts"
    monkeypatch.setenv(
        "BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE",
        str(known_hosts_path),
    )
    alias_command = build_ssh_command(
        host="resolved.example.com",
        port=2222,
        username="developer",
        private_key_path=None,
        ssh_config_host="dev",
        remote_command="pwd",
    )
    explicit_command = build_ssh_command(
        host="remote.example.com",
        port=2200,
        username="ops",
        private_key_path="~/.ssh/id_ed25519",
        ssh_config_host=None,
    )

    assert alias_command[-2:] == ["dev", "pwd"]
    assert "-i" not in alias_command
    assert "StrictHostKeyChecking=accept-new" in alias_command
    assert "BatchMode=yes" in alias_command
    assert ssh_path_option("UserKnownHostsFile", str(known_hosts_path)) in alias_command
    assert explicit_command[-1] == "ops@remote.example.com"
    identity_path = Path("~/.ssh/id_ed25519").expanduser().resolve()
    assert ssh_path_option("IdentityFile", str(identity_path)) in explicit_command
    assert "-p" in explicit_command


@pytest.mark.parametrize(("path", "expected"), [
    ("/plain/key", "IdentityFile=/plain/key"),
    ("/with spaces/percent%/key", 'IdentityFile="/with spaces/percent%%/key"'),
])
def test_ssh_path_option_quotes_only_when_needed(path: str, expected: str) -> None:
    assert ssh_path_option("IdentityFile", path) == expected


@pytest.mark.parametrize("field", ["identity", "known_hosts"])
def test_ssh_command_rejects_literal_environment_expression(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str,
) -> None:
    path = str(tmp_path / "${HOME}" / "file")
    monkeypatch.delenv("BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE", raising=False)
    if field == "known_hosts":
        monkeypatch.setenv("BACKYARD_GATEWAY_SSH_KNOWN_HOSTS_FILE", path)
    with pytest.raises(ValueError, match="路径不支持 OpenSSH 环境变量语法"):
        build_ssh_command(
            host="fixture.invalid", port=22, username="fixture",
            private_key_path=path if field == "identity" else str(tmp_path / "identity"),
            ssh_config_host=None,
        )


def test_add_ssh_request_accepts_selection_or_complete_manual_connection():
    selected = AddRemoteGatewayRequest(
        ssh_config_host="dev",
        remote_gateway_port=8014,
    )
    assert selected.ssh_config_host == "dev"
    manual = AddRemoteGatewayRequest(
        name="GPU 主机",
        host="dev.example.com",
        port=2222,
        username="developer",
        private_key_path="~/.ssh/id_ed25519",
        remote_gateway_port=8014,
    )
    assert manual.host == "dev.example.com"
    assert manual.port == 2222
    resolved_manual = resolve_ssh_connection_request(
        manual,
        Mock(spec=GatewayWorkspaceRegistry),
        (),
    )
    assert resolved_manual.host == "dev.example.com"
    assert resolved_manual.username == "developer"
    assert resolved_manual.private_key_path == "~/.ssh/id_ed25519"

    with pytest.raises(ValidationError, match="必须且只能选择"):
        AddRemoteGatewayRequest(remote_gateway_port=8014)
    with pytest.raises(ValidationError, match="必须且只能选择"):
        AddRemoteGatewayRequest(
            connection_id="rgw_test",
            ssh_config_host="dev",
            remote_gateway_port=8014,
        )
    with pytest.raises(ValidationError, match="必须提供主机、用户名和私钥路径"):
        AddRemoteGatewayRequest(
            host="dev.example.com",
            username="developer",
            remote_gateway_port=8014,
        )
    with pytest.raises(ValidationError, match="必须且只能选择"):
        AddRemoteGatewayRequest(
            ssh_config_host="dev",
            host="dev.example.com",
            username="developer",
            private_key_path="~/.ssh/id_ed25519",
            remote_gateway_port=8014,
        )


def test_ssh_config_selection_uses_pairing_command_from_gateway_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.gateway.ssh_connections.resolve_user_ssh_host",
        lambda alias: UserSshHost(
            alias=alias,
            hostname="127.0.0.1",
            port=22022,
            username="Administrator",
        ),
    )
    configured = (ConfiguredRemoteGateway(
        name="Windows Gateway", host="127.0.0.1", port=22022,
        username="Administrator", private_key_path="~/.ssh/a4500-windows-vm",
        ssh_config_host="a4500-windows-vm",
        remote_pair_command="python -m app.gateway.federation_pairing",
    ),)

    resolved = resolve_ssh_connection_request(
        AddRemoteGatewayRequest(
            ssh_config_host="a4500-windows-vm",
            remote_gateway_port=8014,
        ),
        Mock(spec=GatewayWorkspaceRegistry),
        configured,
    )

    assert resolved.ssh_config_host == "a4500-windows-vm"
    assert resolved.host == "127.0.0.1"
    assert resolved.port == 22022
    assert resolved.username == "Administrator"
    assert resolved.remote_pair_command == "python -m app.gateway.federation_pairing"


@pytest.fixture(params=["root", "include"])
def looping_ssh_config(tmp_path: Path, request: pytest.FixtureRequest) -> tuple[Path, Path, str]:
    config = tmp_path / "config"
    if request.param == "root":
        config.symlink_to(config.name)
        return config, config, "读取 SSH Host 配置失败: stage=config_read, type=RuntimeError"
    included = tmp_path / "native-include-location-marker"
    included.symlink_to(included.name)
    config.write_text(f"Include {included}\n", encoding="utf-8")
    return config, included, "展开 SSH Include 失败: stage=include_expand, type=RuntimeError"


@pytest.mark.skipif(os.name == "nt", reason="真实符号链接环在 POSIX 验证")
@pytest.mark.parametrize("entry", ["list", "resolve"])
def test_ssh_config_loop_keeps_native_location_only_in_diagnostics(
    looping_ssh_config: tuple[Path, Path, str], entry: str, caplog: pytest.LogCaptureFixture,
) -> None:
    config, included, detail = looping_ssh_config
    with pytest.raises(RuntimeError) as caught:
        if entry == "list":
            list_user_ssh_hosts(config)
        else:
            resolve_user_ssh_host("dev", config)
    assert str(caught.value) == detail
    assert str(included) not in str(caught.value)
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(included) in str(caught.value.__cause__)
    assert str(included) in caplog.text
    included.unlink()
    included.write_text("# repaired\n", encoding="utf-8")
    assert list_user_ssh_hosts(config) == []


@pytest.mark.parametrize("native_path", [
    "/private/include-location-marker", r"C:\Users\include-location-marker", r"\\host\include-location-marker",
])
@pytest.mark.parametrize("error_kind", ["permission", "runtime"])
def test_ssh_include_expansion_failure_preserves_cause_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    native_path: str, error_kind: str,
) -> None:
    config = tmp_path / "config"
    included = tmp_path / "included.conf"
    included.write_text("# repaired\n", encoding="utf-8")
    config.write_text(f"Include {included}\n", encoding="utf-8")
    original = PermissionError(errno.EACCES, "include", native_path) if error_kind == "permission" else RuntimeError(native_path)
    resolve = Path.resolve

    def fail_expansion(path: Path, *args, **kwargs):
        if path == included:
            raise original
        return resolve(path, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "resolve", fail_expansion)
        with pytest.raises(type(original)) as caught:
            list_user_ssh_hosts(config)
    assert "stage=include_expand" in str(caught.value)
    assert "include-location-marker" not in str(caught.value)
    assert caught.value.__cause__ is original
    if isinstance(original, OSError):
        assert isinstance(caught.value, OSError)
        assert caught.value.errno == original.errno and caught.value.filename is None
    record, = [record for record in caplog.records if "stage=include_expand" in record.getMessage()]
    assert str(original) in record.getMessage()
    assert list_user_ssh_hosts(config) == []


@pytest.mark.parametrize("unreadable_ssh_config", [
    (location, kind, "/private/ssh-read-location-marker/config")
    for location in ("root", "include") for kind in ("permission", "encoding")
], indirect=True)
def test_ssh_config_diagnostic_failure_does_not_replace_read_error(
    unreadable_ssh_config: tuple[Path, OSError | UnicodeError, Mock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, original, _ = unreadable_ssh_config
    sink = OSError(errno.ENOSPC, "log sink", "/private/ssh-log-location-marker/log")
    emit = Mock(side_effect=sink)
    monkeypatch.setattr("app.core.failures.logger.error", emit)
    with pytest.raises((OSError, UnicodeError)) as caught:
        list_user_ssh_hosts(config)
    assert caught.value.__cause__ is original
    assert "diagnostic_sink_error=OSError" in str(caught.value)
    assert "location-marker" not in str(caught.value)
    assert any("ssh-log-location-marker" in note for note in original.__notes__)
    emit.assert_called_once()


@pytest.fixture
def ssh_loop_client(
    looping_ssh_config: tuple[Path, Path, str], monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    config, _, _ = looping_ssh_config
    monkeypatch.setattr("app.gateway.ssh_connections.list_user_ssh_hosts", lambda: list_user_ssh_hosts(config))
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.targets.return_value = ()
    registry.remote_gateway_connections.return_value = ()
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(workspaces_lifecycle.router)
    application.dependency_overrides[get_registry] = lambda: registry
    application.dependency_overrides[verify_gateway_token] = lambda: "test-token"
    with TestClient(application) as client:
        yield client


@pytest.mark.skipif(os.name == "nt", reason="真实符号链接环在 POSIX 验证")
def test_ssh_connection_list_does_not_publish_config_location(
    ssh_loop_client: TestClient, looping_ssh_config: tuple[Path, Path, str], caplog: pytest.LogCaptureFixture,
) -> None:
    _, included, detail = looping_ssh_config
    response = ssh_loop_client.get("/api/gateway/ssh-connections", headers={"X-Request-ID": "ssh-include-request"})
    assert response.status_code == 500
    assert response.headers["X-Request-ID"] == "ssh-include-request"
    assert response.json()["detail"] == detail
    assert str(included) not in response.text
    assert str(included) in caplog.text
    included.unlink()
    included.write_text("# repaired\n", encoding="utf-8")
    retried = ssh_loop_client.get("/api/gateway/ssh-connections", headers={"X-Request-ID": "ssh-include-retry"})
    assert retried.status_code == 200
    assert retried.json()["data"]["items"] == []
    assert retried.json()["data"]["config_path"] == str(Path.home() / ".ssh" / "config")
    assert retried.json()["request_id"] == retried.headers["X-Request-ID"] == "ssh-include-retry"
