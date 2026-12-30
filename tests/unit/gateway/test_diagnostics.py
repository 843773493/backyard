from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from json import JSONDecodeError
from os import utime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract
from fastapi import HTTPException, Request
from pydantic import ValidationError

from app.gateway.control import router as control_router
from app.gateway.credentials import FederationCredential, FederationCredentialStore
from app.gateway.diagnostics import (
    _MAX_READ_BYTES,
    _candidate_gateway_logs,
    _launcher_log_path,
    _LogCandidate,
    _process_log_path,
    _read_log,
    _scope_log_candidates,
    collect_gateway_diagnostics,
)
from app.gateway.registry import GatewayWorkspaceRegistry, WorkspaceTarget
from app.schemas.gateway.diagnostics import GatewayDiagnosticLogSource


def _log_candidate(
    log_id: str,
    *,
    source: GatewayDiagnosticLogSource,
    workspace_id: str | None = None,
) -> _LogCandidate:
    return _LogCandidate(
        log_id=log_id,
        source=source,
        service="test",
        label=log_id,
        log_path=Path("candidate-logs") / f"{log_id.replace(':', '-')}.log",
        workspace_id=workspace_id,
    )


def test_workspace_scope_keeps_launcher_and_selected_workspace_logs() -> None:
    gateway_candidates = [
        _log_candidate("gateway:launcher", source="gateway"),
        _log_candidate("gateway:file:local-backend-8010.log", source="gateway"),
    ]
    workspace_candidates = [
        _log_candidate("workspace:home:workspace_api", source="workspace", workspace_id="home"),
        _log_candidate("workspace:other:workspace_api", source="workspace", workspace_id="other"),
    ]

    scoped = _scope_log_candidates(gateway_candidates, workspace_candidates, "home")

    assert [candidate.log_id for candidate in scoped] == [
        "gateway:launcher",
        "workspace:home:workspace_api",
    ]


def test_empty_workspace_scope_keeps_all_log_sources() -> None:
    gateway_candidates = [_log_candidate("gateway:launcher", source="gateway")]
    workspace_candidates = [_log_candidate("workspace:home:workspace_api", source="workspace", workspace_id="home")]

    scoped = _scope_log_candidates(gateway_candidates, workspace_candidates, None)

    assert scoped == [*gateway_candidates, *workspace_candidates]


def test_large_process_log_reads_only_bounded_suffix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "large-backend.log"
    with log_path.open("wb") as stream:
        stream.write(b"old-process-output\n")
        stream.write(b"ordinary record\n" * 200_000)
        stream.write(b"tail-one\ntail-two\ntail-three\n")
    file_size = log_path.stat().st_size
    assert file_size > _MAX_READ_BYTES * 4

    read_sizes: list[int] = []
    seek_offsets: list[int] = []
    original_open = Path.open

    class ReadTracker:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def seek(self, offset: int, *args):
            seek_offsets.append(offset)
            return self.stream.seek(offset, *args)

        def read(self, size: int = -1):
            read_sizes.append(size)
            return self.stream.read(size)

    def tracked_open(path: Path, *args, **kwargs):
        stream = original_open(path, *args, **kwargs)
        return ReadTracker(stream) if path == log_path else stream

    monkeypatch.setattr(Path, "open", tracked_open)
    candidate = _LogCandidate(
        log_id="gateway:large-process",
        source="gateway",
        service="workspace_api",
        label="Backend 日志",
        log_path=log_path,
    )

    result = _read_log(candidate, 3, include_tail=True)

    assert read_sizes == [_MAX_READ_BYTES]
    assert seek_offsets == [file_size - _MAX_READ_BYTES]
    assert result.tail == "tail-one\ntail-two\ntail-three"
    assert result.line_count == 3
    assert result.size_bytes == file_size
    assert result.truncated is True


async def test_diagnostics_finds_role_logs_and_launcher_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path))
    control_root = tmp_path / "原控制面覆盖"
    monkeypatch.setenv("BACKYARD_GATEWAY_ROOT", str(control_root))
    override = tmp_path / "显式路径/launcher.log"
    monkeypatch.setenv("BACKYARD_SERVICE_LOG_PATH", str(override))
    contract = load_runtime_log_contract()
    root = contract.root_for(tmp_path)
    paths = [contract.path_for(root, "gateway"), contract.path_for(root, "backend", 12345), contract.path_for(root, "ssh-port-forward", "pf_test")]
    for log_path in paths:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("original diagnostics\n")
    assert _process_log_path("workspace_api", 12345) == paths[1]
    assert _launcher_log_path() == override
    candidates = _candidate_gateway_logs({paths[1].name})
    assert {candidate.log_path for candidate in candidates} == {override, paths[0], paths[2]}
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")
    payload = (await collect_gateway_diagnostics(registry, gateway_id="gateway_diagnostic_paths")).model_dump(mode="json")
    assert payload["control_directory"] == str(control_root)
    assert payload["log_directory"] == str(root)


async def test_metadata_diagnostics_does_not_open_any_log_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path))
    contract = load_runtime_log_contract()
    log_path = contract.path_for(contract.root_for(tmp_path), "gateway")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("actual log body\n")
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")
    original_open = Path.open

    def reject_body_read(path: Path, *args, **kwargs):
        if path == log_path:
            raise AssertionError("诊断元数据入口不得打开日志正文")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_body_read)
    result = await collect_gateway_diagnostics(registry, gateway_id="gateway_diagnostic_paths", include_tail=False)
    selected = next(log for log in result.logs if log.log_id == result.selected_log_id)
    assert selected.status == "available" and selected.size_bytes == log_path.stat().st_size
    assert selected.tail == "" and selected.line_count == 0


async def test_workspace_diagnostics_probes_only_selected_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path))
    gateway_id = "gateway_" + "1" * 32
    workspace_id = "00000000-0000-4000-8000-000000000001"
    requests: list[tuple[str, str | None]] = []
    original_client = httpx.AsyncClient

    def respond(request: httpx.Request) -> httpx.Response:
        owner = request.headers.get("X-Backyard-Workspace-Id")
        requests.append((request.url.path, owner))
        assert request.url.path == "/api/v1/health"
        return httpx.Response(200, json={"status": "ok", "workspace_id": owner})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: original_client(
        **options, transport=httpx.MockTransport(respond),
    ))
    with closing(GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json", gateway_id=gateway_id)) as registry:
        for index, owner in enumerate((workspace_id, "00000000-0000-4000-8000-000000000002")):
            registry.upsert(WorkspaceTarget(
                gateway_id=gateway_id, workspace_id=owner, name=owner,
                root_path=str(tmp_path / owner), connection_kind="local",
                backend_url=f"http://127.0.0.1:{41000 + index}",
            ), activate=False)
        result = await collect_gateway_diagnostics(registry, gateway_id=gateway_id, selected_workspace_id=workspace_id)

    assert [(item.workspace_id, item.status) for item in result.workspaces] == [(workspace_id, "ready")]
    assert requests == [("/api/v1/health", workspace_id)]


def test_explicit_instance_log_stays_readable_outside_recent_log_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path))
    contract = load_runtime_log_contract()
    root = contract.root_for(tmp_path)
    old = contract.path_for(root, "service-plugin", "old-instance")
    newer = contract.path_for(root, "service-plugin", "new-instance")
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("old instance output")
    newer.write_text("new instance output")
    utime(old, (1, 1))
    utime(newer, (2, 2))
    selected = f"gateway:file:{old.name}"
    # 显式选择仍受原目录和列表上限约束，不能因新日志挤出原实例。
    recent = _candidate_gateway_logs(set(), max_entries=1)
    assert {item.log_path for item in recent} == {_launcher_log_path(), newer}
    explicit = _candidate_gateway_logs(set(), max_entries=1, selected_log_id=selected)
    assert {item.log_path for item in explicit} == {_launcher_log_path(), old}


@pytest.mark.parametrize("native_path", [
    "/private/diagnostic-selector-marker", r"C:\private\diagnostic-selector-marker",
    r"\\server\private\diagnostic-selector-marker",
], ids=["posix", "drive", "unc"])
@pytest.mark.parametrize("selector", ["workspace", "log"])
async def test_missing_diagnostic_selection_does_not_expand_the_raw_log_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    native_path: str, selector: str,
) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BACKYARD_SERVICE_LOG_PATH", str(tmp_path / "launcher.log"))
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")
    with pytest.raises(LookupError) as caught:
        await collect_gateway_diagnostics(
            registry, gateway_id="gateway_diagnostic_selector",
            selected_workspace_id=native_path if selector == "workspace" else None,
            selected_log_id=native_path if selector == "log" else None,
        )
    assert type(caught.value) is LookupError
    assert native_path in str(caught.value)
    assert f"stage=gateway-diagnostic-{selector}" in str(caught.value)
    cause = caught.value.__cause__
    assert type(cause) is LookupError and native_path in cause.args[0]
    diagnostic, = [record for record in caplog.records if record.name == "app.core.failures"]
    assert diagnostic.exc_info is None
    assert native_path in diagnostic.getMessage()
    assert "LookupError" in diagnostic.getMessage()
    assert registry.targets() == () and registry.registry_revision == 0


@pytest.fixture
def remote_diagnostics(monkeypatch: pytest.MonkeyPatch) -> Iterator[
    tuple[Mock, list[httpx.Response | httpx.RequestError], list[httpx.Request]]
]:
    registry = Mock(spec=GatewayWorkspaceRegistry)
    registry.remote_gateway_connection.return_value = SimpleNamespace(
        name="原远端", remote_gateway_id="gateway_00000000000040008000000000000002",
    )
    registry.gateway_id = "gateway_00000000000040008000000000000001"
    connection = registry.remote_gateway_connection.return_value
    connection.connection_id = "rgw_diagnostics"
    connection.registration_id = "registration"
    registry.connection_for_gateway.return_value = connection
    registry.connection_state.return_value.status = "connected"
    registry.acquire_remote_gateway_reference.return_value = SimpleNamespace(
        connection_id="rgw_diagnostics", base_url="http://diagnostics.test",
    )
    credentials = Mock(spec=FederationCredentialStore)
    credentials.get.return_value = FederationCredential(
        connection_id="rgw_diagnostics", peer_gateway_id="gateway_peer", token="private-test-token",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    monkeypatch.setattr("app.gateway.server.management_routes.FederationCredentialStore", lambda **_: credentials)
    responses: list[httpx.Response | httpx.RequestError] = []
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        response = responses.pop(0)
        if isinstance(response, httpx.RequestError):
            raise response
        return response

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        **options, transport=httpx.MockTransport(respond),
    ))
    yield registry, responses, requests


@pytest.fixture
def diagnostics_request(remote_diagnostics) -> Request:
    return Request({
        "app": SimpleNamespace(state=SimpleNamespace(registry=remote_diagnostics[0])),
        "state": {"request_id": "req_diagnostics_boundary"},
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/gateway/diagnostics",
        "raw_path": b"/api/gateway/diagnostics",
        "query_string": b"",
        "headers": [],
        "client": ("testclient", 123),
        "server": ("testserver", 80),
    })


@pytest.mark.parametrize("native_path", [
    "/private/diagnostics-marker", r"C:\private\diagnostics-marker", r"\\server\private\diagnostics-marker",
], ids=["posix", "drive", "unc"])
@pytest.mark.parametrize("failure", ["http-403", "http-503", "transport", "validation", "json"])
async def test_remote_diagnostics_failure_keeps_raw_logs_in_their_named_boundary(
    remote_diagnostics: tuple[Mock, list[httpx.Response | httpx.RequestError], list[httpx.Request]],
    diagnostics_request: Request, native_path: str, failure: str, caplog: pytest.LogCaptureFixture,
) -> None:
    registry, responses, requests = remote_diagnostics
    diagnostics = {
        "gateway_id": "gateway_peer", "gateway_name": "来源", "connection_kind": "local",
        "status": "ready", "checked_at": "2026-10-29T00:00:00Z",
        "control_directory": r"C:\Backyard\state\gateway", "log_directory": r"C:\Backyard\state\logs",
        "logs": [{"log_id": "gateway-stderr", "source": "gateway", "service": "gateway",
                  "label": "原始日志", "status": "available", "tail": native_path}],
    }
    native_error = httpx.ReadError("远端诊断读取失败: " + native_path)
    if failure.startswith("http-"):
        responses.append(httpx.Response(int(failure.removeprefix("http-")), json={"detail": native_path}))
        category, stage, status = httpx.HTTPStatusError, "diagnostics_request", 502
    elif failure == "transport":
        responses.append(native_error)
        category, stage, status = httpx.ReadError, "diagnostics_request", 502
    else:
        responses.append(
            httpx.Response(200, json={"data": {**diagnostics, "logs": native_path}})
            if failure == "validation" else httpx.Response(200, content=b'{"data":')
        )
        category = ValidationError if failure == "validation" else JSONDecodeError
        stage, status = "diagnostics_response", 400
    responses.append(httpx.Response(200, json={"data": diagnostics}))

    async def invoke():
        return await control_router.get_gateway_diagnostics(
            request=diagnostics_request,
            gateway_connection_id="rgw_diagnostics", workspace_id=None, log_id=None,
            tail_lines=300, include_tail=True, _="local-token", request_id="req_diagnostics_boundary", registry=registry,
        )

    with pytest.raises(HTTPException) as caught:
        await invoke()
    assert caught.value.status_code == status
    if failure == "transport":
        assert native_path in str(caught.value.detail)
    else:
        assert "diagnostics-marker" not in str(caught.value.detail)
    assert f"stage={stage}" in str(caught.value.detail)
    assert isinstance(caught.value.__cause__, category)
    original = caught.value.__cause__
    diagnostic, = [record for record in caplog.records if record.name == "app.core.failures"]
    assert diagnostic.exc_info is None
    assert category.__name__ in diagnostic.getMessage()
    if failure == "transport":
        assert original is native_error
    if failure.startswith("http-"):
        assert isinstance(original, httpx.HTTPStatusError)
        assert original.response.json()["detail"] == native_path
        assert original.response.text in caplog.text
        assert f"status={original.response.status_code}" in str(caught.value.detail)
    if isinstance(original, ValidationError):
        assert original.errors()[0]["input"] == native_path
    if failure in {"transport", "http-403", "http-503"}:
        assert "diagnostics-marker" in caplog.text
    if failure == "validation":
        assert "diagnostics-marker" not in caplog.text
    recovered = await invoke()
    assert recovered.data is not None
    assert recovered.data.logs[0].tail == native_path
    assert recovered.data.gateway_name == "原远端"
    assert recovered.data.gateway_connection_id == "rgw_diagnostics"
    assert recovered.data.control_directory == diagnostics["control_directory"]
    assert recovered.data.log_directory == diagnostics["log_directory"]
    assert [request.headers["X-Request-ID"] for request in requests] == ["req_diagnostics_boundary"] * 2
    assert all(request.headers["X-Backyard-Federation-Token"] == "private-test-token" for request in requests)
    assert not responses


@pytest.mark.parametrize("error, status", [(KeyError("未知远端"), 404), (ValueError("工作区不属于所选远端"), 400)])
async def test_remote_diagnostics_preflight_preserves_business_rejection(
    remote_diagnostics: tuple[Mock, list[httpx.Response | httpx.RequestError], list[httpx.Request]],
    diagnostics_request: Request, error: Exception, status: int,
) -> None:
    registry, _, requests = remote_diagnostics
    registry.remote_gateway_connection.side_effect = error
    with pytest.raises(HTTPException) as caught:
        await control_router.get_gateway_diagnostics(
            request=diagnostics_request,
            gateway_connection_id="rgw_diagnostics", workspace_id=None, log_id=None,
            tail_lines=300, include_tail=True, _="local-token", request_id="req_diagnostics_preflight", registry=registry,
        )
    assert caught.value.status_code == status and caught.value.detail == str(error)
    assert caught.value.__cause__ is error and not requests


@pytest.mark.parametrize("target_gateway_id", [
    "gateway_00000000000040008000000000000001", "", "/private/diagnostic-target",
])
async def test_remote_diagnostics_rejects_conflicting_or_invalid_gateway_before_upstream(
    remote_diagnostics: tuple[Mock, list[httpx.Response | httpx.RequestError], list[httpx.Request]],
    diagnostics_request: Request, target_gateway_id: str,
) -> None:
    registry, _, requests = remote_diagnostics
    with pytest.raises(HTTPException) as caught:
        await control_router.get_gateway_diagnostics(
            request=diagnostics_request,
            gateway_connection_id="rgw_diagnostics", workspace_id=None, log_id=None,
            tail_lines=300, include_tail=True, _="local-token", request_id="req_diagnostics_target",
            registry=registry, target_gateway_id=target_gateway_id,
        )
    assert caught.value.status_code == 400
    registry.acquire_remote_gateway_reference.assert_not_called()
    assert not requests


async def test_two_log_catalog_readers_never_trigger_health_or_full_diagnostics(tmp_path, monkeypatch):
    import asyncio

    from app.gateway import diagnostics

    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path))
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")

    async def reject_probe(*args, **kwargs):
        raise AssertionError("日志目录不能触发健康探测或完整诊断")

    monkeypatch.setattr(registry, "list_dtos", reject_probe)
    monkeypatch.setattr(diagnostics, "collect_gateway_diagnostics", reject_probe)
    first, second = await asyncio.gather(*[diagnostics.collect_gateway_log_catalog(registry) for _ in range(2)])
    assert first == second
