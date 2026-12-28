from __future__ import annotations

import json
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import Message
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

import psutil
import pytest

import tests.support.processes.gateway as gateway_processes
import tests.support.processes.workspace as workspace_processes


@dataclass
class ManualClock:
    now: float = 0
    sleeps: list[float] = field(default_factory=list)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    value = ManualClock()
    monkeypatch.setattr(workspace_processes, "time", value)
    return value


@pytest.fixture
def process() -> Mock:
    value = Mock(spec=subprocess.Popen)
    value.pid = 4312
    value.returncode = None
    value.poll.return_value = None
    value.communicate.return_value = ("启动标准输出", "启动错误详情")
    return value


@pytest.fixture(autouse=True)
def backend_connections(monkeypatch: pytest.MonkeyPatch) -> Mock:
    backend = Mock()
    backend.net_connections.return_value = [SimpleNamespace(
        status=psutil.CONN_LISTEN, laddr=SimpleNamespace(ip="127.0.0.1", port=4312),
    )]
    backend.children.return_value = []
    monkeypatch.setattr(workspace_processes, "psutil", SimpleNamespace(
        Process=Mock(return_value=backend), CONN_LISTEN=psutil.CONN_LISTEN,
        NoSuchProcess=psutil.NoSuchProcess, AccessDenied=psutil.AccessDenied,
    ))
    return backend


@contextmanager
def health_response(status: int = 200):
    yield SimpleNamespace(status=status)


def test_ready_service_is_not_delayed_by_one_second_polling(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def connect(_url: str, *, timeout: float):
        if clock.now < 0.15:
            raise URLError(ConnectionRefusedError("监听尚未建立"))
        return health_response()

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)

    assert 0.15 <= clock.now <= 0.25


def test_http_rejection_fails_immediately_with_target_and_status(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = BytesIO(b"wrong owner")
    error = HTTPError("http://127.0.0.1:4312/health", 403, "Forbidden", Message(), body)
    monkeypatch.setattr(workspace_processes, "urlopen", Mock(side_effect=error))

    with pytest.raises(RuntimeError, match=r"status=403.*http://127.0.0.1:4312/health") as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)

    assert failure.value.__cause__ is error
    assert clock.now == 0
    assert body.closed


def test_connect_timeout_consumes_only_remaining_readiness_budget(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts = []

    def connect(_url: str, *, timeout: float):
        observed_timeouts.append(timeout)
        clock.sleep(timeout)
        raise TimeoutError("连接未完成")

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(TimeoutError, match="http://127.0.0.1:4312/health") as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process, timeout_seconds=0.12)

    assert observed_timeouts == pytest.approx([0.12])
    assert clock.now == pytest.approx(0.12)
    assert isinstance(failure.value.__cause__, TimeoutError)


def test_refused_connection_reports_last_error_without_oversleep(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = URLError(ConnectionRefusedError("连接被拒绝"))
    monkeypatch.setattr(workspace_processes, "urlopen", Mock(side_effect=error))

    with pytest.raises(TimeoutError, match="连接被拒绝") as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process, timeout_seconds=0.12)

    assert clock.now == pytest.approx(0.12)
    assert failure.value.__cause__ is error


def test_early_exit_keeps_return_code_and_captured_process_output(
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process.returncode = 7
    process.poll.return_value = 7
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)

    with pytest.raises(RuntimeError, match="returncode=7") as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)

    assert "启动标准输出" in str(failure.value)
    assert "启动错误详情" in str(failure.value)
    connect.assert_not_called()


@pytest.mark.parametrize("captured_output", ["string", "bytes", "empty"])
def test_early_exit_remains_primary_when_output_capture_times_out(
    captured_output: str,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout: str | bytes | None = "已捕获标准输出"
    stderr: str | bytes | None = "已捕获错误详情"
    if captured_output == "bytes":
        stdout, stderr = stdout.encode(), stderr.encode()
    elif captured_output == "empty":
        stdout = stderr = None
    output_error = subprocess.TimeoutExpired(
        ["fixture-service"], 0.12, output=stdout, stderr=stderr,
    )
    process.poll.return_value = 7
    process.communicate.side_effect = output_error
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)

    with pytest.raises(RuntimeError, match=r"returncode=7.*http://127.0.0.1:4312/health") as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process, timeout_seconds=0.12)

    assert failure.value.__cause__ is output_error
    assert any("输出采集" in note for note in failure.value.__notes__)
    if captured_output != "empty":
        assert "已捕获标准输出" in str(failure.value)
        assert "已捕获错误详情" in str(failure.value)
    connect.assert_not_called()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_successful_http_status_other_than_200_is_an_explicit_error(
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_processes, "urlopen", lambda *_args, **_kwargs: health_response(202))
    with pytest.raises(RuntimeError, match="status=202"):
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)


def test_readiness_cancellation_is_not_translated_to_connection_failure(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = KeyboardInterrupt("停止等待")
    monkeypatch.setattr(workspace_processes, "urlopen", Mock(side_effect=error))
    with pytest.raises(KeyboardInterrupt) as failure:
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)
    assert failure.value is error
    assert not clock.sleeps


def test_gateway_retries_promptly_and_keeps_authentication_header(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[Request] = []

    def connect(request: Request, *, timeout: float):
        requests.append(request)
        if clock.now < 0.15:
            raise URLError(ConnectionRefusedError("监听尚未建立"))
        return health_response()

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    gateway_processes.wait_for_gateway_ready(4312, process)

    assert 0.15 <= clock.now <= 0.25
    assert len(requests) > 1
    assert all(
        request.full_url == "http://127.0.0.1:4312/api/gateway/health"
        and dict(request.header_items()) == {"X-local-token": "local-dev-token"}
        for request in requests
    )


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_gateway_http_rejection_is_not_retried_as_startup(
    status: int,
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "http://127.0.0.1:4312/api/gateway/health"
    body = BytesIO(b"gateway refusal")
    error = HTTPError(url, status, "refused", Message(), body)
    connect = Mock(side_effect=error)
    monkeypatch.setattr(workspace_processes, "urlopen", connect)

    with pytest.raises(RuntimeError, match=rf"status={status}.*{url}") as failure:
        gateway_processes.wait_for_gateway_ready(4312, process)

    assert failure.value.__cause__ is error
    assert connect.call_count == 1
    assert clock.now == 0
    assert body.closed


@contextmanager
def workspace_health_response(payload: object, status: int = 200):
    with BytesIO(json.dumps(payload).encode()) as body:
        yield SimpleNamespace(status=status, read=body.read)


def test_workspace_ready_keeps_identity_header_without_one_second_polling(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[Request] = []

    def connect(request: Request, *, timeout: float):
        requests.append(request)
        if clock.now < 0.15:
            raise URLError(ConnectionRefusedError("监听尚未建立"))
        return workspace_health_response({"workspace_id": "workspace-expected"})

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")

    assert 0.15 <= clock.now <= 0.25
    assert all(
        request.full_url == "http://127.0.0.1:4312/api/v1/health"
        and request.get_header("X-backyard-workspace-id") == "workspace-expected"
        for request in requests
    )


def test_workspace_does_not_connect_until_owned_listener_exists(
    clock: ManualClock, process: Mock, backend_connections: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def connections(*, kind: str):
        assert kind == "tcp"
        if clock.now < 0.15:
            return [SimpleNamespace(status=psutil.CONN_ESTABLISHED,
                laddr=SimpleNamespace(ip="127.0.0.1", port=4312))]
        return [SimpleNamespace(status=psutil.CONN_LISTEN,
            laddr=SimpleNamespace(ip="127.0.0.1", port=4312))]

    backend_connections.net_connections.side_effect = connections
    observed = []

    def connect(_request: Request, *, timeout: float):
        observed.append(clock.now)
        return workspace_health_response({"workspace_id": "workspace-expected"})

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    assert observed == pytest.approx([0.2])


@pytest.mark.parametrize("address", [("127.0.0.1", 4313), ("127.0.0.2", 4312)])
def test_workspace_other_listener_does_not_start_health_probe(
    address: tuple[str, int], clock: ManualClock, process: Mock,
    backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_connections.net_connections.return_value = [SimpleNamespace(
        status=psutil.CONN_LISTEN, laddr=SimpleNamespace(ip=address[0], port=address[1]),
    )]
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 0.12)
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(TimeoutError, match="端口: 4312"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    connect.assert_not_called()
    assert clock.now == pytest.approx(0.12)


@pytest.mark.parametrize("entry", ["gateway", "http", "workspace"])
def test_windows_launcher_accepts_its_child_listener(
    entry: str, process: Mock, backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock()
    child.net_connections.return_value = backend_connections.net_connections.return_value
    backend_connections.net_connections.return_value = []
    backend_connections.children.return_value = [child]
    monkeypatch.setattr(workspace_processes, "sys", SimpleNamespace(platform="win32"))
    connect = Mock(side_effect=lambda *_args, **_kwargs: workspace_health_response({"workspace_id": "workspace-expected"}))
    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    if entry == "gateway":
        gateway_processes.wait_for_gateway_ready(4312, process)
    elif entry == "http":
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)
    else:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    backend_connections.children.assert_called_once_with(recursive=True)
    child.net_connections.assert_called_once_with(kind="tcp")
    connect.assert_called_once()


@pytest.mark.parametrize("state,address", [
    (psutil.CONN_ESTABLISHED, ("127.0.0.1", 4312)),
    (psutil.CONN_LISTEN, ("127.0.0.2", 4312)),
    (psutil.CONN_LISTEN, ("127.0.0.1", 4313)),
])
def test_windows_child_still_requires_target_listen_address(
    state: str, address: tuple[str, int], clock: ManualClock, process: Mock,
    backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock()
    child.net_connections.return_value = [SimpleNamespace(
        status=state, laddr=SimpleNamespace(ip=address[0], port=address[1]),
    )]
    backend_connections.net_connections.return_value = []
    backend_connections.children.return_value = [child]
    monkeypatch.setattr(workspace_processes, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 0.12)
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(TimeoutError):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    connect.assert_not_called()
    assert clock.now == pytest.approx(0.12)


def test_windows_child_exit_does_not_hide_another_owned_listener(
    process: Mock, backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    vanished, listening = Mock(), Mock()
    listening.pid = 9876
    vanished.net_connections.side_effect = psutil.NoSuchProcess(999)
    listening.net_connections.return_value = backend_connections.net_connections.return_value
    backend_connections.net_connections.return_value = []
    backend_connections.children.return_value = [vanished, listening]
    monkeypatch.setattr(workspace_processes, "sys", SimpleNamespace(platform="win32"))
    assert workspace_processes.server_pid(Mock(process=process, port=4312)) == 9876


def test_windows_child_inspection_denial_remains_an_error(
    process: Mock, backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = Mock()
    error = psutil.AccessDenied(999)
    child.net_connections.side_effect = error
    backend_connections.net_connections.return_value = []
    backend_connections.children.return_value = [child]
    monkeypatch.setattr(workspace_processes, "sys", SimpleNamespace(platform="win32"))
    with pytest.raises(psutil.AccessDenied) as failure:
        workspace_processes._listener_pid(process, 4312, {"127.0.0.1"})
    assert failure.value is error


def test_posix_listener_does_not_enumerate_descendants(
    process: Mock, backend_connections: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_connections.net_connections.return_value = []
    monkeypatch.setattr(workspace_processes, "sys", SimpleNamespace(platform="linux"))
    assert workspace_processes._listener_pid(process, 4312, {"127.0.0.1"}) is None
    backend_connections.children.assert_not_called()


def test_workspace_listener_inspection_consumes_readiness_budget(
    clock: ManualClock, process: Mock, backend_connections: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = backend_connections.net_connections.return_value

    def connections(*, kind: str):
        clock.sleep(0.12)
        return listener

    backend_connections.net_connections.side_effect = connections
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 0.12)
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(TimeoutError, match="端口: 4312"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    connect.assert_not_called()
    assert clock.now == pytest.approx(0.12)


@pytest.mark.parametrize("connection_timeout", [False, True])
def test_workspace_readiness_obeys_remaining_budget(
    connection_timeout: bool,
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 0.12)
    timeouts: list[float] = []
    error = TimeoutError("连接未完成")

    def connect(_request: Request, *, timeout: float):
        timeouts.append(timeout)
        if connection_timeout:
            clock.sleep(timeout)
        raise error

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(TimeoutError, match="后端在 0.12 秒内未就绪") as failure:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")

    assert clock.now == pytest.approx(0.12)
    assert all(0 < timeout <= 0.12 for timeout in timeouts)
    assert failure.value.__cause__ is error


def test_workspace_http_error_closes_response_and_reads_only_bounded_diagnostics(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = BytesIO(b"wrong workspace " * 100_000)
    read = Mock(wraps=body.read)
    monkeypatch.setattr(body, "read", read)
    error = HTTPError("http://127.0.0.1:4312/health", 403, "Forbidden", Message(), body)
    monkeypatch.setattr(workspace_processes, "urlopen", Mock(side_effect=error))

    with pytest.raises(RuntimeError, match="status=403.*workspace-expected.*wrong workspace") as failure:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")

    assert failure.value.__cause__ is error
    assert clock.now == 0
    assert body.closed
    read.assert_called_once()
    assert read.call_args.args and 0 < read.call_args.args[0] <= 1200


def test_workspace_http_status_other_than_200_is_not_retried(
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def connect(_request: Request, *, timeout: float):
        nonlocal calls
        calls += 1
        clock.now += 1
        return workspace_health_response({"workspace_id": "workspace-expected"}, status=202)

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(RuntimeError, match="status=202"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")

    assert calls == 1


@pytest.mark.parametrize("payload", [{"workspace_id": "another-workspace"}, {}])
def test_workspace_success_status_still_rejects_another_or_missing_owner(
    payload: dict[str, str],
    clock: ManualClock,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_processes, "urlopen", lambda *_args, **_kwargs: workspace_health_response(payload))
    with pytest.raises(RuntimeError, match="UUID 不匹配.*expected=workspace-expected"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    assert not clock.sleeps


@pytest.mark.parametrize("payload", [None, [], "healthy"])
def test_workspace_success_requires_a_json_object(
    payload: object,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_processes, "urlopen", lambda *_args, **_kwargs: workspace_health_response(payload))
    with pytest.raises(TypeError, match="必须是 JSON 对象"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")


def test_workspace_early_exit_keeps_existing_error_contract(
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process.poll.return_value = 7
    process.returncode = 7
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    with pytest.raises(RuntimeError, match="后端进程提前退出.*returncode=7"):
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    connect.assert_not_called()


@pytest.mark.parametrize("error_type", [psutil.NoSuchProcess, psutil.AccessDenied])
def test_workspace_exit_during_listener_scan_preserves_returncode(
    error_type, process: Mock, backend_connections: Mock,
) -> None:
    error = error_type(process.pid)
    backend_connections.net_connections.side_effect = error
    process.wait.return_value = 68
    with pytest.raises(RuntimeError, match="后端进程提前退出.*returncode=68") as failure:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    assert failure.value.__cause__ is error


def test_workspace_live_inspection_failure_preserves_error_and_deadline(
    process: Mock, backend_connections: Mock, clock: ManualClock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 0.05)
    error = psutil.AccessDenied(process.pid)
    backend_connections.net_connections.side_effect = error
    process.wait.side_effect = subprocess.TimeoutExpired("backend", 0.05)
    with pytest.raises(psutil.AccessDenied) as failure:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    assert failure.value is error
    process.wait.assert_called_once_with(timeout=0.05)


@pytest.mark.parametrize("entry", ["gateway", "http", "workspace"])
def test_no_probe_until_owned_listener_is_ready(
    entry: str, clock: ManualClock, process: Mock, backend_connections: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = SimpleNamespace(status=psutil.CONN_LISTEN, laddr=SimpleNamespace(ip="127.0.0.1", port=4312))
    backend_connections.net_connections.side_effect = lambda **_kwargs: [listener] if clock.now >= 0.15 else []
    calls = []

    def connect(_request: object, *, timeout: float):
        assert clock.now >= 0.15, "不能在持有进程监听之前发起连接，避免TCP自连接"
        calls.append(timeout)
        return workspace_health_response({"workspace_id": "workspace-expected"})

    monkeypatch.setattr(workspace_processes, "urlopen", connect)
    if entry == "gateway":
        gateway_processes.wait_for_gateway_ready(4312, process)
    elif entry == "http":
        workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process)
    else:
        workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")
    assert len(calls) == 1 and 0.15 <= clock.now <= 0.2


@pytest.mark.parametrize("entry", ["gateway", "http", "workspace"])
def test_unready_listener_does_not_rescan_connections_every_fifty_milliseconds(
    entry: str, clock: ManualClock, process: Mock, backend_connections: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend_connections.net_connections.return_value = []
    monkeypatch.setattr(workspace_processes, "TEST_READY_TIMEOUT_SECONDS", 1)
    connect = Mock()
    monkeypatch.setattr(workspace_processes, "urlopen", connect)

    with pytest.raises(TimeoutError):
        if entry == "gateway":
            gateway_processes.wait_for_gateway_ready(4312, process)
        elif entry == "http":
            workspace_processes.wait_for_http_ok("http://127.0.0.1:4312/health", process, timeout_seconds=1)
        else:
            workspace_processes.wait_for_backend_ready(4312, process, "workspace-expected")

    # Gateway 包装器保留默认 60 秒期限，其余入口在本测试中使用 1 秒。
    assert backend_connections.net_connections.call_count == (300 if entry == "gateway" else 5)
    assert clock.now == pytest.approx(60 if entry == "gateway" else 1)
    connect.assert_not_called()
