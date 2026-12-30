"""Gateway Web UI 图片资源路由。"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Annotated

from anyio import CapacityLimiter, to_thread
from backyard_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.gateway.auth import (
    GatewayAuthContext,
    verify_gateway_content_access,
    verify_gateway_token,
)
from app.gateway.plugins.theme_assets import SCENE_ASSET_TYPES
from app.gateway.routes._shared import (
    _gateway_root,
)
from app.gateway.theme import (
    MAX_UI_ASSET_BYTES,
    delete_ui_asset,
    import_ui_asset,
    list_ui_assets,
    resolve_ui_asset,
)
from app.gateway.theme.assets import render_ui_asset_thumbnail
from app.gateway.theme.wallpaper_library import (
    WallpaperCatalog,
    WallpaperSource,
    configure_manual_wallpapers,
    list_wallpapers,
    resolve_wallpaper_file,
    wallpaper_preview,
)
from app.protocol.http_operations import http_operation
from app.schemas.gateway.ui_settings import (
    GatewayUIAssetDTO,
    GatewayUIAssetListDTO,
)
from app.schemas.internal_v2.common import APIResponse

router = APIRouter()

_THEME_PACKAGE = "/api/gateway/theme-packages/{gateway_id}/{package_id}/{version}/{plugin_id}/{theme_id}"
_PACKAGE_ASSET_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable", "Vary": "Cookie"}
_THUMBNAIL_WORKERS = CapacityLimiter(2)
_WALLPAPER_LIBRARY = "/api/gateway/wallpaper-library/{gateway_id}"


class ManualWallpaperDirectory(BaseModel):
    directory: str


def _require_wallpaper_gateway(request: Request, gateway_id: str) -> None:
    if gateway_id != request.app.state.service_plugins.gateway_id:
        raise HTTPException(409, "壁纸库不属于当前入口 Gateway")


@router.get(_WALLPAPER_LIBRARY + "/sources/{source}", response_model=APIResponse[WallpaperCatalog])
@http_operation("gateway", "read")
def get_wallpaper_catalog(
    gateway_id: str, source: WallpaperSource, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
):
    _require_wallpaper_gateway(request, gateway_id)
    try:
        result = list_wallpapers(source, _gateway_root())
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise HTTPException(409, str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.put(_WALLPAPER_LIBRARY + "/sources/manual", response_model=APIResponse[WallpaperCatalog])
@http_operation("gateway", "write")
def set_manual_wallpaper_directory(
    gateway_id: str, configuration: ManualWallpaperDirectory, request: Request,
    _: Annotated[str, Depends(verify_gateway_token)], request_id: Annotated[str, Depends(get_request_id)],
):
    _require_wallpaper_gateway(request, gateway_id)
    try:
        result = configure_manual_wallpapers(configuration.directory, _gateway_root())
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise HTTPException(422, str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(_WALLPAPER_LIBRARY + "/assets/{source}/{library_id}/{project_id}/{filename}")
@http_operation("gateway", "read")
def get_wallpaper_file(
    gateway_id: str, source: WallpaperSource, library_id: str, project_id: str, filename: str,
    request: Request, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_content_access)],
):
    if auth.kind != "local":
        raise HTTPException(403, "壁纸资源只允许入口 Gateway 本机凭据访问")
    _require_wallpaper_gateway(request, gateway_id)
    if filename not in {"thumbnail", "preview", *SCENE_ASSET_TYPES}:
        raise HTTPException(404, "不存在该壁纸资源")
    headers = {"Cache-Control": "private, no-cache", "Vary": "Cookie", "X-Content-Type-Options": "nosniff"}
    try:
        path = resolve_wallpaper_file(source, library_id, project_id, filename, _gateway_root())
        if filename in {"thumbnail", "preview"}:
            return Response(wallpaper_preview(path, thumbnail=filename == "thumbnail"), media_type="image/jpeg", headers=headers)
        return FileResponse(path, media_type=SCENE_ASSET_TYPES[filename], headers=headers)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except (OSError, TypeError, ValueError, RecursionError) as error:
        raise HTTPException(409, str(error)) from error


def _installed_theme(request: Request, auth: GatewayAuthContext, gateway_id: str, package_id: str,
                     version: str, plugin_id: str, theme_id: str):
    if auth.kind != "local":
        raise HTTPException(403, "插件主题资源只允许入口 Gateway 本机凭据访问")
    owner = request.app.state.service_plugins
    if gateway_id != owner.gateway_id:
        raise HTTPException(409, "主题资源不属于当前 Gateway")
    try:
        package = owner.packages.get(package_id, version)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    theme = next((theme for plugin in package.manifest.plugins if plugin.id == plugin_id
                  for theme in plugin.contributes.themes if theme.id == theme_id), None)
    if theme is None:
        raise HTTPException(404, "已安装包中不存在该主题")
    return package.root, theme


@router.get(_THEME_PACKAGE + "/background",
            response_class=FileResponse)
@router.get(_THEME_PACKAGE + "/ornament/{asset}",
            response_class=FileResponse)
@router.get(_THEME_PACKAGE + "/texture/{texture_path:path}",
            response_class=FileResponse)
@http_operation("gateway", "read")
async def get_plugin_theme_image(
    gateway_id: str, package_id: str, version: str, plugin_id: str, theme_id: str,
    request: Request, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_content_access)],
    asset: str = "background",
    texture_path: str | None = None,
):
    root, theme = _installed_theme(request, auth, gateway_id, package_id, version, plugin_id, theme_id)
    if texture_path is not None:
        image = next((texture.path for _, texture in theme.button_textures() if texture.path == texture_path), None)
    elif asset == "background":
        image = theme.background.image if theme.background else None
    else:
        composer = theme.surfaces.get("composer")
        image = composer.ornament.get(asset) if composer else None
    if image is None:
        raise HTTPException(404, "已安装主题中不存在该图片")
    path = root / image
    if not path.is_file():
        raise HTTPException(409, "已安装主题图片文件缺失")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0],
                        headers=_PACKAGE_ASSET_HEADERS)


@router.get(_THEME_PACKAGE + "/scene/{filename}", response_class=FileResponse)
@http_operation("gateway", "read")
async def get_plugin_theme_scene(
    gateway_id: str, package_id: str, version: str, plugin_id: str, theme_id: str, filename: str,
    request: Request, auth: Annotated[GatewayAuthContext, Depends(verify_gateway_content_access)],
):
    root, theme = _installed_theme(request, auth, gateway_id, package_id, version, plugin_id, theme_id)
    scene = theme.background.scene if theme.background else None
    media = SCENE_ASSET_TYPES.get(filename)
    if scene is None or media is None:
        raise HTTPException(404, "已安装主题中不存在该场景资源")
    path = root / scene.path / filename
    if not path.is_file():
        raise HTTPException(409, "已安装主题场景文件缺失")
    return FileResponse(path, media_type=media, headers=_PACKAGE_ASSET_HEADERS)


@router.get("/api/gateway/ui-assets", response_model=APIResponse[GatewayUIAssetListDTO])
@http_operation("gateway", "read")
async def get_gateway_ui_assets(
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
):
    try:
        assets = list_ui_assets(_gateway_root())
    except (OSError, TypeError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(
        data=GatewayUIAssetListDTO(items=assets),
        request_id=request_id,
    )


@router.post("/api/gateway/ui-assets", response_model=APIResponse[GatewayUIAssetDTO])
@http_operation("gateway", "write")
async def upload_gateway_ui_asset(
    file: Annotated[UploadFile, File()],
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
):
    content = await file.read(MAX_UI_ASSET_BYTES + 1)
    try:
        asset = import_ui_asset(
            content,
            original_filename=file.filename or "background",
            gateway_root=_gateway_root(),
            declared_content_type=file.content_type,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except OSError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return APIResponse(data=asset, request_id=request_id)


def _ui_asset_thumbnail(asset_id: str, gateway_root: Path) -> Response:
    path, asset = resolve_ui_asset(asset_id, gateway_root=gateway_root)
    return Response(render_ui_asset_thumbnail(path), media_type="image/webp", headers={
        **_PACKAGE_ASSET_HEADERS, "ETag": f'"{asset.sha256}-thumbnail-v1"',
    })


@router.get("/api/gateway/ui-assets/{asset_id}", response_class=FileResponse,
            responses={200: {"content": {"image/webp": {}}}})
@http_operation("gateway", "read")
async def get_gateway_ui_asset(
    asset_id: str,
    auth: Annotated[GatewayAuthContext, Depends(verify_gateway_content_access)],
    thumbnail: bool = False,
):
    if auth.kind != "local":
        raise HTTPException(status_code=403, detail="Gateway 主题图片只允许本机凭据访问")
    try:
        if thumbnail:
            return await to_thread.run_sync(_ui_asset_thumbnail, asset_id, _gateway_root(), limiter=_THUMBNAIL_WORKERS)
        path, asset = resolve_ui_asset(
            asset_id,
            gateway_root=_gateway_root(),
        )
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return FileResponse(
        path,
        media_type=asset.content_type,
        filename=asset.original_filename,
        headers={
            "ETag": f'"{asset.sha256}"',
            "Cache-Control": "private, max-age=31536000, immutable",
            "Vary": "Cookie",
        },
        content_disposition_type="inline",
    )


@router.delete(
    "/api/gateway/ui-assets/{asset_id}",
    response_model=APIResponse[GatewayUIAssetListDTO],
)
@http_operation("gateway", "write")
async def remove_gateway_ui_asset(
    asset_id: str,
    _: str = Depends(verify_gateway_token),
    request_id: str = Depends(get_request_id),
):
    theme_asset_root = _gateway_root()
    try:
        delete_ui_asset(asset_id, gateway_root=theme_asset_root)
    except KeyError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return APIResponse(
        data=GatewayUIAssetListDTO(items=list_ui_assets(theme_asset_root)),
        request_id=request_id,
    )
