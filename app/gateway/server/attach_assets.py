from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app.core.env import get_project_root
from app.protocol.http_operations import http_operation

router = APIRouter()


def _terminal_assets(root: Path, client: Path) -> dict[str, Path]:
    return {
        "terminalUserActions.js": client / "terminalUserActions.js",
        "terminalConnection.js": client / "terminalConnection.js",
        "terminalShortcuts.js": client / "terminalShortcuts.js",
        "terminalSnapshot.js": client / "terminalSnapshot.js",
        "shared/commandText.js": root / "node_modules/@backyard/plugin-sdk/dist/terminal-command-markers.js",
        "shared/realtime.js": root / "src/shared/realtime.js",
        "shared/streamReader.js": root / "src/shared/streamReader.js",
        "shared/sseRuntime.js": root / "src/shared/sseRuntime.js",
        "shared/sseRuntimeValidators.js": root / "src/shared/sseRuntimeValidators.js",
        "protocol/messages.js": root / "node_modules/@backyard/plugin-sdk/dist/terminal-protocol.js",
        "vendor/ui/action-button.css": root / "packages/ui/src/action-button/button.css",
        "vendor/xterm/xterm.css": root / "node_modules/@xterm/xterm/css/xterm.css",
        "vendor/xterm/xterm.js": root / "node_modules/@xterm/xterm/lib/xterm.js",
        "vendor/xterm/addon-fit.js": root / "node_modules/@xterm/addon-fit/lib/addon-fit.js",
        "vendor/xterm/addon-search.js": root / "node_modules/@xterm/addon-search/lib/addon-search.js",
        "vendor/xterm/addon-unicode11.js": root / "node_modules/@xterm/addon-unicode11/lib/addon-unicode11.js",
    }


def _browser_assets(root: Path, client: Path) -> dict[str, Path]:
    return {
        "browserClientUtils.js": client / "browserClientUtils.js",
        "browserCollaborationUi.js": client / "browserCollaborationUi.js",
        "browserDebugElementTree.js": client / "browserDebugElementTree.js",
        "browserElementContext.js": client / "browserElementContext.js",
        "browserViewportPresentation.js": client / "browserViewportPresentation.js",
        "browserInputEvents.js": client / "browserInputEvents.js",
        "browserModalUi.js": client / "browserModalUi.js",
        "browserShortcuts.js": client / "browserShortcuts.js",
        "browserToolbarEvents.js": client / "browserToolbarEvents.js",
        "browserNativeWindow.js": client / "browserNativeWindow.js",
        "vendor/novnc.js": root / "node_modules/.cache/backyard/browser-window/rfb.js",
        "protocol/messages.js": root / "node_modules/@backyard/plugin-sdk/dist/browser-protocol.js",
    }


def _attach_asset(*, kind: str, path: str) -> FileResponse:
    if kind not in {"terminal", "browser"}:
        raise HTTPException(status_code=404, detail=f"未知 attach 前端: {kind}")
    root = get_project_root(os.environ.get("BACKYARD_FRONTEND_ROOT"))
    client = root / "src/clients/shared/web-ui/attach" / kind
    fixed = _terminal_assets(root, client) if kind == "terminal" else _browser_assets(root, client)
    fixed.update({
        "": client / "index.html", "index.html": client / "index.html",
        "main.js": client / "main.js", "styles.css": client / "styles.css",
        "resourceUri.js": client.parent / "resourceUri.js",
        "serviceAddress.js": client.parent / "serviceAddress.js",
        "shared/resourceAppearance.js": root / "src/shared/resourceAppearance.js",
        "shared/resourceAppearance.css": root / "src/shared/resourceAppearance.css",
        "vendor/codicon/codicon.css": root / "src/clients/web/node_modules/@vscode/codicons/dist/codicon.css",
        "vendor/codicon/codicon.ttf": root / "src/clients/web/node_modules/@vscode/codicons/dist/codicon.ttf",
    })
    label = kind.capitalize()
    target = fixed.get(path)
    if target is None:
        if path.startswith("protocol/generated/"):
            source = root / "node_modules/@backyard/plugin-sdk/dist/generated"
            relative = path.removeprefix("protocol/generated/")
        elif path.startswith("@bufbuild/protobuf/"):
            source = root / "node_modules/@bufbuild/protobuf/dist/esm"
            relative = path.removeprefix("@bufbuild/protobuf/")
            if not relative or "." not in relative.rsplit("/", 1)[-1]:
                relative = relative.rstrip("/") + "/index.js"
                relative = relative.lstrip("/")
        else:
            raise HTTPException(404, f"未知 {label} attach 资产")
        target = (source / relative).resolve()
        if not target.is_relative_to(source.resolve()) or target.suffix != ".js":
            raise HTTPException(404, f"{label} attach 资产越界或类型不支持")
    if not target.is_file():
        raise HTTPException(404, f"{label} attach 资产缺失: {path}")
    return FileResponse(target, headers={"Cache-Control": "no-store"} if kind == "browser" else None)


@router.get("/api/gateway/attach/protocol/{path:path}")
@http_operation("protocol", "dispatch")
async def serve_attach_protocol_asset(path: str) -> FileResponse:
    if path.startswith("generated/backyard/terminal/"):
        kind = "terminal"
    elif path.startswith("generated/backyard/browser/"):
        kind = "browser"
    elif path.startswith("generated/backyard/common/"):
        # common 生成文件被两个 attach 客户端共享，使用任一静态协议前端回源即可。
        kind = "terminal"
    else:
        raise HTTPException(
            status_code=404,
            detail=(
                "无法从协议资源路径判断 attach 前端，"
                f"仅支持 terminal/browser generated namespace: {path}"
            ),
        )
    return _attach_asset(kind=kind, path=f"protocol/{path}")


@router.get("/api/gateway/attach/{kind}/{path:path}")
@http_operation("protocol", "dispatch")
async def serve_attach_asset(kind: str, path: str) -> FileResponse:
    return _attach_asset(kind=kind, path=path)
