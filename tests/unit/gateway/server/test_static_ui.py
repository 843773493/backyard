import gzip
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.gateway.server.attach_assets import router as attach_router
from app.gateway.server.static_ui import install_static_web_ui


def write_assets(root: Path) -> None:
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<main>Backyard UI</main>", encoding="utf-8")
    (root / "mcp-oauth-callback.html").write_text("<main>私有回调</main>", encoding="utf-8")
    (root / "assets" / "main.js").write_text(
        "globalThis.backyard=true;",
        encoding="utf-8",
    )
    (root / "assets" / "font-ABC12345.ttf").write_bytes(b"font-v1")
    (root / "assets" / "lookalike-ABC12345.js").write_text("unlisted", encoding="utf-8")
    (root / "assets" / "worker.js").write_text("worker-v1", encoding="utf-8")
    (root / "immutable-assets.json").write_text(json.dumps(["assets/font-ABC12345.ttf"]), encoding="utf-8")


@pytest.fixture
def static_ui_client(tmp_path: Path) -> Iterator[TestClient]:
    write_assets(tmp_path)
    app = FastAPI()
    install_static_web_ui(app, assets_root=tmp_path)
    with TestClient(app) as client:
        yield client


def test_static_ui_serves_assets_and_spa_fallback(
    static_ui_client: TestClient,
) -> None:
    assert static_ui_client.get("/").text == "<main>Backyard UI</main>"
    assert static_ui_client.get("/assets/main.js").text == "globalThis.backyard=true;"
    assert static_ui_client.get("/sessions/ses_test").text == "<main>Backyard UI</main>"


@pytest.mark.parametrize("kind", ["terminal", "browser"])
@pytest.mark.parametrize("split_frontend", [False, True])
def test_attach_assets_follow_selected_frontend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, split_frontend: bool,
) -> None:
    backend = tmp_path / "backend"
    frontend = tmp_path / "frontend" if split_frontend else backend
    for root in {backend, frontend}:
        root.mkdir()
        (root / "pyproject.toml").touch()
    monkeypatch.setenv("BACKYARD_PROJECT_ROOT", str(backend))
    if split_frontend:
        monkeypatch.setenv("BACKYARD_FRONTEND_ROOT", str(frontend))
    else:
        monkeypatch.delenv("BACKYARD_FRONTEND_ROOT", raising=False)
    files = {
        "index.html": frontend / f"src/clients/shared/web-ui/attach/{kind}/index.html",
        "vendor/codicon/codicon.css": frontend / "src/clients/web/node_modules/@vscode/codicons/dist/codicon.css",
        "vendor/codicon/codicon.ttf": frontend / "src/clients/web/node_modules/@vscode/codicons/dist/codicon.ttf",
    }
    sdk = frontend / "node_modules/@backyard/plugin-sdk"
    for relative in (f"backyard/{kind}/v1/{kind}_input_pb.js", "backyard/common/v1/error_pb.js"):
        files[f"protocol/generated/{relative}"] = sdk / "dist/generated" / relative
    if kind == "terminal":
        files["terminalConnection.js"] = frontend / "src/clients/shared/web-ui/attach/terminal/terminalConnection.js"
        files["vendor/xterm/addon-unicode11.js"] = frontend / "node_modules/@xterm/addon-unicode11/lib/addon-unicode11.js"
    for asset, file in files.items():
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"selected frontend {asset}", encoding="utf-8")
    (sdk / "dist/private.js").write_text("outside the generated directory", encoding="utf-8")
    # 发行 SDK 只有 dist，不能依赖 workspace 链接中恰好存在的源码。
    assert not (sdk / "src").exists()
    app = FastAPI()
    app.include_router(attach_router)
    with TestClient(app) as client:
        for asset in files:
            response = client.get(f"/api/gateway/attach/{kind}/{asset}")
            assert response.status_code == 200
            assert response.text == f"selected frontend {asset}"
            if asset.startswith("protocol/generated/"):
                shared = client.get(f"/api/gateway/attach/{asset}")
                assert shared.status_code == 200
                assert shared.content == response.content
        assert client.get(f"/api/gateway/attach/{kind}/missing.js").status_code == 404
        assert client.get("/api/gateway/attach/protocol/generated/unknown/v1/index.js").status_code == 404
        escaped = client.get(f"/api/gateway/attach/{kind}/protocol/generated/%2e%2e/private.js")
        assert escaped.status_code == 404
        assert "越界" in escaped.json()["detail"]


def test_static_ui_normalizes_backslash_mount_paths(
    static_ui_client: TestClient,
) -> None:
    response = static_ui_client.get("/assets%5Cmain.js")

    assert response.text == "globalThis.backyard=true;"


def test_static_ui_does_not_turn_unknown_api_into_spa(
    static_ui_client: TestClient,
) -> None:
    response = static_ui_client.get("/api/unknown")

    assert response.status_code == 404
    assert "Backyard UI" not in response.text


def test_static_ui_rejects_unmatched_websocket(static_ui_client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect), static_ui_client.websocket_connect("/api/unknown"):
        pytest.fail("静态页面不能建立业务 WebSocket")


def test_static_ui_requires_index(tmp_path: Path) -> None:
    app = FastAPI()

    try:
        install_static_web_ui(app, assets_root=tmp_path)
    except FileNotFoundError as error:
        assert "index.html" in str(error)
    else:
        raise AssertionError("缺少 index.html 时必须快速失败")


@pytest.mark.parametrize("path", ["/", "/sessions/ses_test", "/assets/main.js", "/assets/worker.js", "/assets/lookalike-ABC12345.js"])
def test_entry_bundle_and_worker_revalidate(static_ui_client: TestClient, path: str) -> None:
    original = static_ui_client.get(path)
    assert original.status_code == 200
    assert original.headers["cache-control"] == "no-cache"
    unchanged = static_ui_client.get(path, headers={"If-None-Match": original.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.content == b""
    assert unchanged.headers["cache-control"] == "no-cache"


def test_only_build_listed_content_address_is_immutable(static_ui_client: TestClient) -> None:
    response = static_ui_client.get("/assets/font-ABC12345.ttf")
    assert response.content == b"font-v1"
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_bundle_upgrade_and_missing_worker_do_not_reuse_spa(static_ui_client: TestClient, tmp_path: Path) -> None:
    old = static_ui_client.get("/assets/worker.js")
    (tmp_path / "assets/worker.js").write_text("worker-version-two", encoding="utf-8")
    updated = static_ui_client.get("/assets/worker.js", headers={"If-None-Match": old.headers["etag"]})
    assert updated.status_code == 200
    assert updated.text == "worker-version-two"
    assert updated.headers["etag"] != old.headers["etag"]
    (tmp_path / "assets/worker.js").unlink()
    missing = static_ui_client.get("/assets/worker.js", headers={"If-None-Match": updated.headers["etag"]})
    assert missing.status_code == 404
    assert "Backyard UI" not in missing.text
    assert static_ui_client.get("/out/missing-worker").status_code == 404


def test_invalid_build_cache_manifest_fails(tmp_path: Path) -> None:
    write_assets(tmp_path)
    (tmp_path / "immutable-assets.json").write_text('{"unexpected":"manifest"}', encoding="utf-8")
    with pytest.raises(ValueError, match="缓存清单"):
        install_static_web_ui(FastAPI(), assets_root=tmp_path)


def test_oauth_callback_is_not_cached_and_access_log_omits_private_query(
    static_ui_client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = static_ui_client.get("/mcp-oauth-callback.html?code=private-code&state=private-state")
    assert response.text == "<main>私有回调</main>"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    access_logger = logging.getLogger("uvicorn.access")
    # SDK/uvicorn 的真实集成装具会改全局日志配置；本测试注入独立收集器并完整恢复。
    monkeypatch.setattr(access_logger, "handlers", [caplog.handler])
    monkeypatch.setattr(access_logger, "propagate", False)
    monkeypatch.setattr(access_logger, "disabled", False)
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        for target in ("/mcp-oauth-callback.html?code=private-code&state=private-state", "/api/gateway/workspaces?view=details"):
            logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", target, "1.1", 200)
    access_log = "\n".join(record.getMessage() for record in caplog.records if record.name == "uvicorn.access")
    assert '"GET /mcp-oauth-callback.html HTTP/1.1" 200' in access_log
    assert "private-code" not in access_log and "private-state" not in access_log
    assert "/api/gateway/workspaces?view=details" in access_log


@pytest.mark.parametrize("encoding,compressed", [("gzip, deflate, br", True), ("identity", False), ("gzip;q=0, *;q=1", False)])
def test_precompressed_asset_preserves_body_and_cache_variants(tmp_path: Path, encoding: str, compressed: bool) -> None:
    write_assets(tmp_path)
    name = "assets/chunk-ABC12345.js"
    body = b"globalThis.backyard=true;" * 100
    (tmp_path / name).write_bytes(body)
    packed = gzip.compress(body)
    (tmp_path / f"{name}.gz").write_bytes(packed)
    (tmp_path / "immutable-assets.json").write_text(json.dumps([name, f"{name}.gz"]))
    app = FastAPI()
    install_static_web_ui(app, assets_root=tmp_path)
    with TestClient(app) as client:
        response = client.get(f"/{name}", headers={"Accept-Encoding": encoding})
        assert response.content == body
        assert response.headers.get("content-encoding") == ("gzip" if compressed else None)
        assert response.headers["content-type"].startswith(("text/javascript", "application/javascript"))
        assert response.headers["content-length"] == str(len(packed) if compressed else len(body))
        assert response.headers["vary"] == "Accept-Encoding"
        assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert client.head(f"/{name}", headers={"Accept-Encoding": encoding}).headers["content-length"] == response.headers["content-length"]
        unchanged = client.get(f"/{name}", headers={"Accept-Encoding": encoding, "If-None-Match": response.headers["etag"]})
        assert unchanged.status_code == 304 and unchanged.content == b""
        assert unchanged.headers["vary"] == "Accept-Encoding"
        other = client.get(f"/{name}", headers={"Accept-Encoding": "identity" if compressed else "gzip", "If-None-Match": response.headers["etag"]})
        assert other.status_code == 200 and other.content == body
