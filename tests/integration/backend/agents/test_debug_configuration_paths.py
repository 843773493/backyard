"""通过真实 Gateway 检查调试路径错误，不启动目标程序或模型。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.developer_tools import (
    scripted_client as scripted_client,  # noqa: PLC0414 - pytest 装具。
)
from tests.support.model_stream.developer_tools import (  # noqa: F401 - pytest 装具。
    scripted_debug_backend_port,
    scripted_debug_gateway_port,
    scripted_gateway_process,
    scripted_model_info,
    scripted_model_replay,
)


@pytest.fixture
def debug_path_targets(
    request: pytest.FixtureRequest, integration_workspace_root_path: str,
) -> tuple[TestRunContext, Path, Path, Path]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    root = Path(integration_workspace_root_path)
    source = root / "debug-path-errors" / "entry.mjs"
    source.parent.mkdir(exist_ok=True)
    source.write_text("export {};\n", encoding="utf-8")
    outside = context.runtime_root_for_node(request.node.nodeid) / "outside-debug-directory"
    outside.mkdir(parents=True, exist_ok=True)
    return context, root, source, outside


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["configurations", "start"])
async def test_debug_path_errors_keep_uri_and_leave_configuration_unchanged(
    scripted_client: httpx.AsyncClient,
    debug_path_targets: tuple[TestRunContext, Path, Path, Path],
    entrypoint: str,
) -> None:
    context, root, source, outside = debug_path_targets
    client = scripted_client
    created = await client.post("/api/v1/sessions", json={"title": "调试路径错误合同"})
    assert created.status_code == 200, created.text
    session_id = created.json()["data"]["session_id"]
    main = await client.get(f"/api/v1/sessions/{session_id}/main-thread")
    assert main.status_code == 200, main.text
    thread_id = main.json()["data"]["thread_id"]
    params = {"session_id": session_id, "thread_id": thread_id}
    before = await client.get("/api/v1/debug/node", params=params)
    assert before.status_code == 200, before.text
    state = before.json()["data"]
    configurations_path = "/api/v1/debug/node/workspace/configurations"
    saved_before = await client.get(configurations_path)
    assert saved_before.status_code == 200, saved_before.text

    references = await client.post("/api/v1/workspace/files/references", json={
        "paths": [str(source), str(root / "missing.mjs"), str(root / "missing-directory")],
    })
    assert references.status_code == 200, references.text
    source_uri, script_uri, directory_uri = references.json()["data"]["uris"]
    receipts = []
    cases = [
        (value, "", 404, script_uri, False)
        for value in ("missing.mjs", str(root / "missing.mjs"), script_uri)
    ] + [
        (source_uri, value, 404, directory_uri, False)
        for value in ("missing-directory", str(root / "missing-directory"), directory_uri)
    ] + [(source_uri, str(outside), 400, None, False)]
    if entrypoint == "configurations":
        cases += [(source_uri, "", 404, script_uri, True)]
    for index, (script, directory, status, uri, missing_breakpoint) in enumerate(cases):
        payload = {"working_directory": directory}
        if entrypoint == "start":
            payload.update(params, path=script)
        else:
            payload.update({"name": "路径检查", "script_path": script})
            if missing_breakpoint:
                payload["breakpoints"] = [{"path": str(root / "missing.mjs"), "line": 1}]
        request_id = f"req_debug_path_{entrypoint}_{index}"
        response = await client.post(
            "/api/v1/debug/node/start" if entrypoint == "start" else configurations_path, json=payload,
            headers={"X-Request-ID": request_id},
        )
        assert response.status_code == status, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        assert str(root) not in response.text and str(outside) not in response.text
        if uri is not None:
            assert uri in response.json()["detail"]
        else:
            assert response.json()["detail"] == "调试工作目录必须位于当前 workspace 内"
        after = await client.get("/api/v1/debug/node", params=params)
        assert after.status_code == 200, after.text
        assert after.json()["data"] == state
        receipts.append({"request_id": request_id, "status": status, "response": response.json()})

    saved_after = await client.get(configurations_path)
    assert saved_after.status_code == 200, saved_after.text
    assert saved_after.json()["data"] == saved_before.json()["data"]

    # 拒绝无效目标后，有效原生绝对路径仍能正常创建配置。
    repaired = await client.post(configurations_path, json={
        "name": f"可访问目标 {entrypoint}", "script_path": str(source),
        "working_directory": str(source.parent),
    })
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["data"]["configuration_id"] is not None
    assert str(root) not in repaired.text
    (context.artifacts_dir / f"{entrypoint}-path-errors.json").write_text(
        json.dumps(receipts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["configurations", "breakpoints"])
async def test_breakpoint_source_read_error_uses_uri_and_recovers_after_repair(
    scripted_client: httpx.AsyncClient,
    debug_path_targets: tuple[TestRunContext, Path, Path, Path],
    entrypoint: str,
) -> None:
    context, root, source, _outside = debug_path_targets
    client = scripted_client
    initial = await client.post("/api/v1/debug/node/workspace/configurations", json={
        "name": f"有效入口-{entrypoint}", "script_path": str(source),
    })
    assert initial.status_code == 200, initial.text
    state = initial.json()["data"]
    invalid = source.with_name(f"invalid-{entrypoint}.mjs")
    body = b"const value = '\xff';\n"
    invalid.write_bytes(body)
    references = await client.post("/api/v1/workspace/files/references", json={"paths": [str(invalid)]})
    assert references.status_code == 200, references.text
    uri = references.json()["data"]["uris"][0]
    receipts = []

    for index, value in enumerate((invalid.relative_to(root).as_posix(), str(invalid), uri)):
        breakpoint = {"path": value, "line": 1}
        request_id = f"req_debug_source_{entrypoint}_{index}"
        route = "/api/v1/debug/node/workspace/configurations"
        if entrypoint == "configurations":
            method = "POST"
            payload = {"name": "断点源码检查", "script_path": str(source), "breakpoints": [breakpoint]}
        else:
            method = "PATCH"
            route += f"/{state['configuration_id']}/breakpoints"
            payload = {"expected_revision": state["revision"], "source_digest": hashlib.sha256(body).hexdigest(), "add": [breakpoint]}
        response = await client.request(method, route, json=payload, headers={"X-Request-ID": request_id})
        assert response.status_code == 409, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
        assert uri in response.json()["detail"]
        assert "不是 UTF-8 文本" in response.json()["detail"]
        assert str(root) not in response.text
        after = await client.get(f"/api/v1/debug/node/workspace/configurations/{state['configuration_id']}")
        assert after.status_code == 200, after.text
        assert after.json()["data"] == state
        assert invalid.read_bytes() == body
        receipts.append(response.json())

    # 修复同一源码后重试原请求，由产品入口生成真实锚点和摘要。
    repaired = b"const value = 42;\r\nconsole.log(value);\r\n"
    invalid.write_bytes(repaired)
    if method == "PATCH":
        payload["source_digest"] = hashlib.sha256(repaired).hexdigest()
    response = await client.request(method, route, json=payload)
    assert response.status_code == 200, response.text
    breakpoint = response.json()["data"]["breakpoints"][0]
    assert breakpoint["path"] == invalid.relative_to(root).as_posix()
    assert breakpoint["source_line"] == "const value = 42;"
    assert breakpoint["source_digest"] == hashlib.sha256(repaired).hexdigest()
    assert breakpoint["relocation_status"] == "current"
    assert str(root) not in response.text
    (context.artifacts_dir / f"{entrypoint}-source-errors.json").write_text(
        json.dumps(receipts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
