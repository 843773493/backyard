"""合并各自已授权的来源页。续页只回到未交付完的原目标。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from urllib.parse import quote, urlencode

import httpx
from pydantic import BaseModel, Field

from app.core.config_sources import config_revision
from app.schemas.config_nodes import ConfigFieldPageDTO
from app.schemas.gateway.config import GatewayConfigSourcesDTO
from app.schemas.internal_v2.config import ConfigSourcesDTO
from app.services.infrastructure.config.assisted_settings_receipts import SettingsTarget
from app.services.infrastructure.config.state import ConfigConflictError
from app.services.infrastructure.gateway_client_common import GatewayCall


async def owner_fields(request, target: SettingsTarget, query: str, offset: int, limit: int) -> ConfigFieldPageDTO:
    """跨端只读目录与匹配页，不把整份来源正文送回查询方。"""
    workspace = target.scope == "workspace"
    prefix = "/api/v1/config/sources" if workspace else "/api/gateway/config/sources"
    listed = await request(target, prefix, GatewayCall.GET, ConfigSourcesDTO if workspace else GatewayConfigSourcesDTO)
    layers = {"workspace"} if workspace and not target.source_key else {"user", "user_local", "source"}
    if workspace:
        layers.add("workspace")
    selected = max((s for s in listed.sources if s.source_key and s.layer in layers
                    and (not target.source_key or target.source_key == s.source_key)),
                   key=lambda s: s.precedence, default=None)
    if not selected:
        raise ConfigConflictError("指定范围没有匹配来源")
    key = selected.source_key
    params = urlencode({"query": query, "offset": offset, "limit": limit})
    page = await request(target, f"{prefix}/{quote(key, safe='')}/fields?{params}", GatewayCall.GET, ConfigFieldPageDTO)
    if (page.gateway_id, page.workspace_id, page.source_key) != (target.gateway_id, target.workspace_id, key):
        raise ConfigConflictError("设置匹配页与目标不符")
    return page


def source_results(page: ConfigFieldPageDTO, target: SettingsTarget, *, plugin: bool = False) -> dict:
    if plugin:
        if ((page.gateway_id, page.workspace_id, page.source_key) != (target.gateway_id, target.workspace_id, "installed_plugins")
                or any(not row.installation_id for row in page.items)):
            raise ConfigConflictError("插件参数页与所选目标不符")
        return {"state": "listed", "domain": "plugin_field", "revision": page.revision,
                "target": target.model_dump(exclude_none=True), "next_offset": page.next_offset,
                "items": [dict(row.model_dump(exclude_none=True), domain="plugin_field", scope=target.scope)
                          for row in page.items]}
    target = target.model_copy(update={"source_key": page.source_key, "workspace_id": page.workspace_id})
    return {"state": "listed", "revision": page.revision, "target": target.model_dump(exclude_none=True),
            "items": [dict(row.model_dump(exclude_none=True), domain="field", scope=target.scope,
                           source_key=page.source_key) for row in page.items], "next_offset": page.next_offset}


class _PreferenceMatch(BaseModel):
    id: str = Field(pattern=r"^/[^/]+$", max_length=2048)
    name: str = Field(max_length=180)
    evidence: str = Field(max_length=180)
    rank: int = Field(ge=0, le=10000)


class _PreferencePage(BaseModel):
    client_ref: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: str = Field(min_length=1, max_length=128)
    items: list[_PreferenceMatch] = Field(max_length=30)
    next_offset: int | None = Field(default=None, ge=0)


async def _branch(name: str, read: Awaitable[dict], deadline: float) -> dict:
    try:
        async with asyncio.timeout_at(deadline):
            page = await read
            if name != "client":
                return page
            if page.get("state") != "listed":
                # 未能选定窗口时保留目录和具体状态，错误内容不能提供下一步操作。
                if page.get("state") not in {"denied", "unavailable", "busy", "ambiguous", "conflict", "expired", "cancelled", "unknown", "rejected"}:
                    raise ValueError("工作台返回的查询状态无效")
                return {key: page[key] for key in ("state", "reason", "clients", "total") if key in page}
            parsed = _PreferencePage.model_validate(page)
            return {**parsed.model_dump(), "state": "listed",
                    "items": [dict(row.model_dump(), domain="client") for row in parsed.items]}
    except (TimeoutError, httpx.TimeoutException):
        return {"state": "timeout"}
    except PermissionError:
        return {"state": "denied"}
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        return {"state": "denied" if status in {401, 403} else "unavailable", "http_status": status}
    except (ValueError, ConfigConflictError, OSError, httpx.TransportError) as error:
        return {"state": "unavailable", "reason": type(error).__name__}


async def search_pages(reads: dict[str, Awaitable[dict]], *, query: str, offset: int, limit: int,
                       deadline: float, cursor: str | None, can_read: bool) -> dict:
    """仅对实际交付的行推进该分支。首屏按匹配分数合并，权限异常不当作零命中。"""
    async with asyncio.TaskGroup() as group:
        tasks = {name: group.create_task(_branch(name, read, deadline)) for name, read in reads.items()}
    branches, candidates = {}, []
    for name, task in tasks.items():
        page = task.result()
        if page["state"] != "listed":
            branches[name] = page
            continue
        owner = {"client_ref": page["client_ref"]} if name == "client" else {"target": page["target"]}
        domain = "client" if name == "client" else page.get("domain", "field")
        revision = page["revision"]
        binding = {"domain": domain, **owner}
        identity = {"query": query, "revision": revision, **binding}
        if cursor and cursor != config_revision({**identity, "offset": offset}):
            raise ConfigConflictError("设置目录或目标已变化，请从首页重新查询")
        branches[name] = {"state": "complete", **owner}
        for index, row in enumerate(page["items"]):
            if can_read:
                action = {**binding, "identity": row["id"], "revision": revision}
                if domain == "plugin_field":
                    action["revision"] = row["installation_id"]
                row["next_action"] = {"tool": "read_settings", "arguments": action}
            candidates.append((-row["rank"], index, name, row))
    items, size = [], 0
    delivered = dict.fromkeys(tasks, 0)
    for _, _, name, row in sorted(candidates):
        size += len(json.dumps(row, ensure_ascii=False).encode())
        if len(items) >= limit or size > 48 * 1024:
            break
        items.append(row)
        delivered[name] += 1
    for name, task in tasks.items():
        page = task.result()
        if page["state"] != "listed":
            continue
        branch = branches[name]
        if delivered[name] == len(page["items"]) and page.get("next_offset") is None:
            continue
        if not delivered[name] and len(tasks) == 1:
            raise ValueError("单项设置超出交付预算，请缩小范围")
        next_offset = offset + delivered[name]
        arguments = {"domain": "client" if name == "client" else page.get("domain", "field"), "query": query, "offset": next_offset,
                     **{key: page[key] for key in ("client_ref", "target") if key in page}}
        branch.update(state="more", next_action={"tool": "search_settings", "arguments": {
            **arguments, "limit": limit, "cursor": config_revision({**arguments, "revision": page["revision"]}),
        }})
    ready = sum(b["state"] in {"complete", "more"} for b in branches.values())
    state = "failed" if not ready else "partial" if ready < len(tasks) else "listed"
    return {"state": state, "items": items, "sources": branches,
            "complete": all(b["state"] == "complete" for b in branches.values())}
