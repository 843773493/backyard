"""文件内部校验不回显原输入，传输清单校验发生在受理之前。"""

from __future__ import annotations

import errno
import hashlib
import json
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from backyard_plugin_sdk.failures import failure_message
from backyard_plugin_sdk.http import (
    verify_local_control_request,
    verify_runtime_control_token,
)
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import workspace, workspace_file_transfers
from app.api.deps import (
    get_workspace_file_watch_service,
    get_workspace_service,
    verify_local_token,
)
from app.core.trace_middleware import TraceMiddleware
from app.schemas.internal_v2.workspace import WorkspaceFileReferencesDTO
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileOperationReceiptDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_service import WorkspaceService

WORKSPACE_ID = "workspace-file-validation"
ROOT = f"backyard://workspace/{WORKSPACE_ID}/resources/files/root"
BASE = "/api/v1/workspace/files"
REQUEST_ID = "req-file-validation"
OPERATION_ID = "op_" + "1" * 32
INTENT = {
    "client_operation_id": OPERATION_ID, "client_sequence": 1, "expected_directory_revision": 1,
    "directory_key": {"workspace_id": WORKSPACE_ID, "scope": "workspace", "root": ROOT, "path": ROOT},
}
MANIFEST = {"client_id": OPERATION_ID, "files": [{"path": "entry.txt", "size": 0, "hashes": []}]}
NATIVE_PATHS = ["/private/file-validation-secret", r"C:\x\file-validation-secret", r"\\target\x\file-validation-secret"]
ENDPOINTS = [
    ("POST", "/references", {"paths": ["entry.txt"]}, "file_references"),
    ("POST", "/events", {"paths": []}, "resolve_watch_roots"),
    ("GET", "", None, "list_files"),
    ("GET", "/content", None, "get_file_content"),
    ("PUT", "/content", {"content": "new", "expected_revision": "1" * 64}, "update_file_content"),
    ("GET", "/raw", None, "prepare_file_download"),
    ("GET", "/download", None, "prepare_file_download"),
    ("POST", "/entries", {"intent": INTENT, "name": "entry.txt", "kind": "file"}, "create_file_entry"),
    ("POST", "/paste", {"intent": INTENT, "source_paths": ["source.txt"]}, "paste_file_entries"),
    ("POST", "/copy", {"intent": INTENT, "source_path": "source.txt"}, "copy_file_entry"),
    ("POST", "/transfers", {**MANIFEST, "intent": INTENT}, "begin"),
    ("GET", "/operations", None, "status"),
    ("POST", "/reveal", None, "reveal_file_entry"),
    ("GET", "/directory-revision", None, "file_directory_revision"),
]


@pytest.fixture
def boundary_client() -> Iterator[tuple[TestClient, Mock, Mock]]:
    from app.main import app as workspace_app

    service = Mock(spec=WorkspaceService, workspace_id=WORKSPACE_ID)
    service.file_operations.upload_receiver.begin = AsyncMock()
    service.file_paths = Mock(workspace=Path("/explicit-unit-placeholder"), workspace_uri=ROOT)
    service.file_paths.resolve.return_value = (service.file_paths.workspace, ROOT)
    watcher = Mock(spec=WorkspaceFileWatchService)
    application = FastAPI()
    application.add_middleware(TraceMiddleware)
    application.include_router(workspace.router, prefix="/api/v1")
    application.include_router(workspace_file_transfers.router, prefix="/api/v1")
    for error_type in (HTTPException, RequestValidationError):
        application.add_exception_handler(error_type, workspace_app.exception_handlers[error_type])
    application.dependency_overrides[verify_local_token] = lambda: "local"
    application.dependency_overrides[verify_local_control_request] = lambda: None
    application.dependency_overrides[verify_runtime_control_token] = lambda: "local"
    application.dependency_overrides[get_workspace_service] = lambda: service
    application.dependency_overrides[get_workspace_file_watch_service] = lambda: watcher
    with TestClient(application, raise_server_exceptions=False, headers={
        "X-Request-ID": REQUEST_ID, "X-Backyard-Navigation-Actor": "local",
    }) as client:
        yield client, service, watcher


def _request(client: TestClient, method: str, suffix: str, payload: dict[str, object] | None):
    params = {"path": "entry.txt"}
    if suffix == "/operations":
        params = {"operation_id": OPERATION_ID, "expected_workspace_id": WORKSPACE_ID}
    if suffix == "/directory-revision":
        params["scope"] = "workspace"
    return client.request(method, BASE + suffix, params=params, json=payload)


def _operation(service: Mock, watcher: Mock, operation: str) -> Mock:
    if operation == "resolve_watch_roots":
        return watcher.resolve_watch_roots
    if operation == "begin":
        return service.file_operations.upload_receiver.begin
    if operation == "status":
        return service.file_operations.status
    return getattr(service, operation)


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), ENDPOINTS[7:11])
@pytest.mark.parametrize(("number", "status"), [
    (errno.ENOENT, 404), (errno.EEXIST, 409), (errno.EACCES, 403), (errno.ENOTDIR, 400), (None, 500),
])
@pytest.mark.parametrize("native", NATIVE_PATHS)
def test_collection_native_error_without_filename_keeps_status_and_diagnostic(
    boundary_client: tuple[TestClient, Mock, Mock], method: str, suffix: str,
    payload: dict[str, object] | None, operation: str, number: int | None, status: int, native: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, service, watcher = boundary_client
    failure = OSError(number, "private-strerror: " + native)
    original_args = failure.args
    assert failure.filename is None and failure.filename2 is None
    target = _operation(service, watcher, operation)
    target.side_effect = failure
    response = _request(client, method, suffix, payload)
    assert response.status_code == status, response.text
    assert response.headers["X-Request-ID"] == response.json()["request_id"] == REQUEST_ID
    assert f"error={type(failure).__name__}" in response.json()["detail"]
    assert f"errno={number}" in response.json()["detail"]
    assert "private-strerror" in response.json()["detail"]
    assert native in response.json()["detail"]
    diagnostics = [record for record in caplog.records if str(failure) in record.getMessage() and record.exc_info is None]
    assert len(diagnostics) == 1 and native in diagnostics[0].getMessage() + caplog.text
    assert failure.args == original_args and failure.__cause__ is None
    target.assert_called_once()


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), ENDPOINTS)
@pytest.mark.parametrize("native", NATIVE_PATHS)
def test_internal_file_validation_keeps_original_diagnostic(
    boundary_client: tuple[TestClient, Mock, Mock], method: str, suffix: str,
    payload: dict[str, object] | None, operation: str, native: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, service, watcher = boundary_client
    with pytest.raises(ValidationError) as captured:
        WorkspaceFileReferencesDTO.model_validate({"uris": [{native: native}]})
    failure = captured.value
    cause = RuntimeError("内部来源 " + native)
    failure.__cause__ = cause
    target = _operation(service, watcher, operation)
    target.side_effect = failure
    response = _request(client, method, suffix, payload)
    assert response.status_code == 500, response.text
    assert response.json() == {
        "code": 500, "message": "请求处理失败: stage=http_request, error=ValidationError, reason=" + failure_message(failure),
        "data": None, "request_id": REQUEST_ID,
    }
    assert response.headers["X-Request-ID"] == REQUEST_ID
    assert "file-validation-secret" not in response.text
    assert failure.__cause__ is cause
    diagnostics = [record for record in caplog.records if "ValidationError:" in record.getMessage() and record.exc_info is None]
    assert len(diagnostics) == 1 and "ValidationError" in caplog.text
    target.assert_called_once()


@pytest.mark.parametrize(("method", "suffix", "payload", "operation"), ENDPOINTS)
def test_file_business_input_rejection_keeps_400(
    boundary_client: tuple[TestClient, Mock, Mock], method: str, suffix: str,
    payload: dict[str, object] | None, operation: str,
) -> None:
    client, service, watcher = boundary_client
    target = _operation(service, watcher, operation)
    target.side_effect = ValueError("原文件参数不可用")
    response = _request(client, method, suffix, payload)
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "原文件参数不可用", "request_id": REQUEST_ID}
    assert response.headers["X-Request-ID"] == REQUEST_ID
    target.assert_called_once()


@pytest.mark.parametrize("shape", ["json", "sequence", "directory", "unknown-field"])
@pytest.mark.parametrize("native", NATIVE_PATHS)
def test_transfer_manifest_validation_hides_input_and_does_not_accept_operation(
    boundary_client: tuple[TestClient, Mock, Mock], shape: str, native: str,
) -> None:
    client, service, _ = boundary_client
    invalid = deepcopy(INTENT)
    if shape == "sequence":
        invalid["client_sequence"] = {native: native}
    elif shape == "directory":
        invalid["directory_key"]["path"] = native
    elif shape == "unknown-field":
        invalid[native] = native
    raw = "{\"" + native if shape == "json" else json.dumps({**MANIFEST, "intent": invalid})
    response = client.post(BASE + "/transfers", content=raw, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    assert "file-validation-secret" not in response.text and "input_value" not in response.text
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == REQUEST_ID
    begin = service.file_operations.upload_receiver.begin
    begin.assert_not_called()
    begin.return_value = WorkspaceFileOperationReceiptDTO(
        operation_id=OPERATION_ID, client_sequence=1, queue_seq=1, kind="upload",
        state="receiving", receipt_revision=1, effect="none",
    )
    healthy = client.post(BASE + "/transfers", json={**MANIFEST, "intent": INTENT})
    assert healthy.status_code == 202, healthy.text
    assert healthy.json()["data"]["operation_id"] == OPERATION_ID
    assert healthy.json()["request_id"] == healthy.headers["X-Request-ID"] == REQUEST_ID
    begin.assert_awaited_once()
    assert begin.call_args.args[2].intent.model_dump() == {
        **INTENT, "depends_on": [], "created_by_operation_id": None, "relative_child_path": "",
        "directory_revision_from_operation_id": None, "client_ref": None,
    }


@pytest.mark.parametrize("native", NATIVE_PATHS)
def test_real_file_response_validation_can_retry_without_modifying_source(
    boundary_client: tuple[TestClient, Mock, Mock], empty_workspace_scope: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch, native: str, caplog: pytest.LogCaptureFixture,
) -> None:
    client, _, _ = boundary_client
    workspace_id, root = empty_workspace_scope
    source = root / "entry.txt"
    content = b"original content\n"
    source.write_bytes(content)
    config = Mock(spec=ConfigService)
    config.get_workspace_preview_max_bytes.return_value = 1024
    config.get_workspace_preview_binary_sample_bytes.return_value = 1024
    service = WorkspaceService(config_service=config, workspace_root=root)
    language = Mock(return_value={native: native})
    monkeypatch.setattr(service, "_guess_language", language)
    assert isinstance(client.app, FastAPI)
    client.app.dependency_overrides[get_workspace_service] = lambda: service
    uri = f"backyard://workspace/{workspace_id}/resources/files/root/entry.txt"
    response = client.get(BASE + "/content", params={"path": uri})
    assert response.status_code == 500, response.text
    assert response.json()["message"].startswith("请求处理失败: stage=http_request, error=ValidationError, reason=")
    assert response.json()["request_id"] == response.headers["X-Request-ID"] == REQUEST_ID
    assert "file-validation-secret" not in response.text and source.read_bytes() == content
    diagnostics = [record for record in caplog.records if "ValidationError:" in record.getMessage() and record.exc_info is None]
    assert len(diagnostics) == 1 and "ValidationError" in caplog.text
    language.return_value = "plaintext"
    healthy = client.get(BASE + "/content", params={"path": uri})
    assert healthy.status_code == 200, healthy.text
    assert healthy.json()["data"]["path"] == uri
    assert healthy.json()["data"]["content"] == content.decode()
    assert healthy.json()["data"]["revision"] == hashlib.sha256(content).hexdigest()
    assert source.read_bytes() == content
    service.close()
