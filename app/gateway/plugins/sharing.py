"""按源 Gateway 的当前配置只读分享完整 ZIP 或单个声明。"""

from __future__ import annotations

import logging
import zipfile
from pathlib import Path
from typing import cast

from app.gateway.plugins.packages import PluginPackageStore
from app.schemas.gateway.plugin_installation import (
    PluginShareCatalogDTO,
    PluginShareItem,
)
from app.schemas.gateway.plugin_templates import PluginTemplateContribution
from app.schemas.gateway.service_plugin import PluginPackageManifest
from configs.plugin_versions import TEAM_PLUGIN_PACKAGE

logger = logging.getLogger(__name__)
_MAX_PAGE_BYTES = 128 * 1024


def grants(payload: dict[str, object], recipient: str) -> list[dict[str, str]]:
    plugins = cast(dict[str, object], payload.get("plugins", {}))
    sharing = cast(dict[str, object], plugins.get("sharing", {}))
    return [entry for entry in cast(list[dict[str, str]], sharing.get("entries", []))
            if entry["recipient_gateway_id"] == recipient]


def require_grant(payload: dict[str, object], recipient: str, item: PluginShareItem) -> dict[str, str]:
    matches = [entry for entry in grants(payload, recipient)
               if entry["package_id"] == item.package_id and entry["package_version"] == item.package_version
               and entry["digest"] == item.digest and entry.get("plugin_id") == item.plugin_id
               and entry.get("template_id") == item.template_id]
    if len(matches) != 1 or item.package_id == TEAM_PLUGIN_PACKAGE:
        raise PermissionError("未唯一授权此接收方、版本、摘要和共享内容，或共享已撤销")
    return matches[0]


def _require_independent_package(manifest: PluginPackageManifest) -> None:
    if manifest.package_id == TEAM_PLUGIN_PACKAGE or any(
            plugin.workspace_host_contract_version is not None for plugin in manifest.plugins):
        raise ValueError("应用内部组件不能单独分享")


def shared_template(packages: PluginPackageStore, item: PluginShareItem) -> PluginTemplateContribution:
    package = packages.get(item.package_id, item.package_version)
    _require_independent_package(package.manifest)
    if item.digest != f"sha256:{package.digest}" or item.target is not None:
        raise ValueError("模板来源已变化")
    for plugin in package.manifest.plugins:
        if plugin.id == item.plugin_id:
            for template in plugin.contributes.templates:
                if template.id == item.template_id and template.shareable:
                    return template
    raise ValueError("该插件未声明可分享的指定模板")


def archive_path(grant: dict[str, str]) -> Path:
    path = Path(grant["archive_path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.suffix != ".zip":
        raise ValueError("请指定完整的原始 ZIP 绝对路径，不能使用开发目录、链接或缺失的原件")
    return path


def prepare_export(packages: PluginPackageStore, grant: dict[str, str], item: PluginShareItem, copy: Path) -> None:
    # 固定本次读取的字节，避免校验通过后文件被替换。只在下载期间持有副本。
    with archive_path(grant).open("rb") as source, copy.open("xb") as output:
        while chunk := source.read(256 * 1024):
            if output.tell() + len(chunk) > 256 * 1024 * 1024:
                raise ValueError("共享制品超过 256 MiB")
            output.write(chunk)
    manifest, _ = packages.inspect_zip(copy, item.digest)
    _require_independent_package(manifest)
    if (not manifest.redistributable or manifest.package_id != item.package_id
            or manifest.version != item.package_version or manifest.target != item.target):
        raise ValueError("完整制品禁止再分发或不匹配所选包、版本和平台")


def share_catalog(packages: PluginPackageStore, payload: dict[str, object], gateway_id: str,
                  recipient: str, cursor: int) -> PluginShareCatalogDTO:
    entries = grants(payload, recipient)
    items: list[PluginShareItem] = []
    size = 0
    end = min(len(entries), cursor + 32)
    for index in range(cursor, end):
        entry = entries[index]
        try:
            item = PluginShareItem(package_id=entry["package_id"], package_version=entry["package_version"],
                digest=entry["digest"], plugin_id=entry.get("plugin_id"), template_id=entry.get("template_id"))
            require_grant(payload, recipient, item)
            if item.template_id is None:
                manifest = packages.shared_archive_manifest(archive_path(entry))
                _require_independent_package(manifest)
                if (manifest.package_id != item.package_id or manifest.version != item.package_version
                        or not manifest.redistributable):
                    raise ValueError("原件不匹配或禁止再分发")
                item = item.model_copy(update={"target": manifest.target})
            else:
                shared_template(packages, item)
            length = len(item.model_dump_json().encode())
            if length > _MAX_PAGE_BYTES:
                raise ValueError("共享目录单项超过大小限制")
        except (OSError, KeyError, TypeError, ValueError, zipfile.BadZipFile) as error:
            logger.warning("跳过不可用的共享声明 %s@%s: %s", entry["package_id"], entry["package_version"], error)
            continue
        if size + length > _MAX_PAGE_BYTES:
            end = index
            break
        items.append(item)
        size += length
    return PluginShareCatalogDTO(gateway_id=gateway_id, recipient_gateway_id=recipient,
        items=items, next_cursor=end if end < len(entries) else None)
