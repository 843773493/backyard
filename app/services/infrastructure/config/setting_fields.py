"""来源字段目录。只用当前来源的定义、实际键和显式 JSON Pointer。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from urllib.parse import urlsplit

from jsonpointer import JsonPointer, JsonPointerException, resolve_pointer
from jsonschema import Draft202012Validator
from referencing import Registry

from app.core.config_sources import config_revision
from app.core.fuzzy import is_subsequence, normalize_query, query_terms
from app.core.secret_values import looks_like_secret_value
from app.schemas.config_nodes import ConfigFieldMatchDTO, ConfigFieldPageDTO
from app.services.infrastructure.config.source_document import (
    is_source_placeholder,
    parse_source_text,
    redact_source_payload,
)
from configs.inheritance.values import json_pointer
from configs.network import ExplicitProxy

_PRIVATE = re.compile(r"(?:^|[_-])(?:password|passwd|secret|token|api[_-]?key|authorization|cookie|private_key|headers|env)$", re.IGNORECASE)
_MANAGED = (("plugins", "runtime"), ("plugins", "configuration"), ("mcp", "servers"))
REMOVE = object()


def source_scope(key: str) -> str:
    return {"workspace_local_mutable_override": "所有工作区（仅继承此来源的工作区）",
            "workspace_root_mutable_override": "当前项目",
            "workspace_mutable_override": "所有工作区（安装新包时覆盖）",
            "inline": "内置默认值（只读）"}.get(key, key)


def parts(pointer: str) -> tuple[str, ...]:
    try:
        path = tuple(JsonPointer(pointer).parts)
    except JsonPointerException as error:
        raise ValueError("需要以 / 开头的 JSON Pointer") from error
    if not path or not all(path) or len(path) > 32:
        raise ValueError("请指定完整设置路径")
    return path


def plugin_identity(pointer: str) -> tuple[str, ...]:
    # 前三段是安装清单标识，不占用参数自身的路径深度。
    prefix, *segments = pointer.split("/", 4)
    if prefix or len(segments) != 4 or not all(segments):
        raise ValueError("插件字段缺少安装标识或参数路径")
    return parts("/" + "/".join(segments[:3]))


def source_path(path: tuple[str, ...], scope: str) -> tuple[str, ...]:
    if path[0] == "profiles":
        return path
    if path[0] in {"model_options", "network"}:
        return ("settings", *path)
    return ("settings", scope, *path)


def source_values(payload: Mapping, scope: str) -> dict:
    settings = payload.get("settings", {})
    return {**settings.get(scope, {}), **{k: v for k, v in settings.items() if k != scope},
            "profiles": payload.get("profiles", {})}


def field_root(schema: dict, scope: str) -> dict:
    defs = schema["$defs"]
    fields = dict(defs["scopeSettings"]["properties"])
    del fields[scope]
    fields.update(defs[scope + "Settings"]["properties"])
    fields["profiles"] = schema["properties"]["profiles"]
    return {"type": "object", "properties": fields, "$defs": defs, "additionalProperties": False}


def _resolve(root: dict, node: dict, seen: frozenset[str] = frozenset(), *, current: object = REMOVE) -> dict:
    """解析当前层。候选字段以原 Schema 为准，分支条件仅匹配已有实例。"""
    if not isinstance(node, dict):
        return {} if node else {"readOnly": True, "writeOnly": True}
    ref = node.get("$ref")
    if ref:
        if not ref.startswith("#/") or ref in seen:
            raise ValueError("配置定义包含外部或循环引用")
        seen = seen | {ref}
        branches = [resolve_pointer(root, ref[1:])]
        node = {key: value for key, value in node.items() if key != "$ref"}
    else:
        branches = []
    branches.extend(node.get("allOf", ()))
    validator = None
    if current is not REMOVE and any(k in node for k in ("oneOf", "anyOf", "if")):
        validator = Draft202012Validator(root, registry=Registry())
    if validator is not None and "if" in node:
        applied = "then" if validator.evolve(schema=node["if"]).is_valid(current) else "else"
        branches.append(node.get(applied, {}))
    for keyword in ("anyOf", "oneOf"):
        choices = node.get(keyword, ())
        active = [child for child in choices if validator is not None and validator.evolve(schema=child).is_valid(current)]
        branches.extend(active or choices)
    for child in branches:
        resolved = _resolve(root, child, seen, current=current)
        combined = {**resolved, **node}
        for keyword in ("properties", "patternProperties"):
            children = {**resolved.get(keyword, {}), **node.get(keyword, {})}
            for key in resolved.get(keyword, {}).keys() & node.get(keyword, {}).keys():
                children[key] = {"allOf": [node[keyword][key], resolved[keyword][key]]}
            if children:
                combined[keyword] = children
        for flag in ("readOnly", "writeOnly", "x-backyard-user-action"):
            if resolved.get(flag):
                combined[flag] = True
        if resolved.get("format") == "password":
            combined["writeOnly"] = True
        node = combined
    return node


def _child(root: dict, node: dict, key: str, current: object = REMOVE) -> dict:
    # 显式字段和所有匹配的模式同时生效，任何一处限制都不能被另一处放宽。
    matches = [s for pattern, s in node.get("patternProperties", {}).items() if re.search(pattern, key)]
    if key in node.get("properties", {}):
        matches.insert(0, node["properties"][key])
    child = matches[0] if matches else node.get("additionalProperties", True)
    if len(matches) > 1:
        child = {"allOf": matches}
    if child is False or (node.get("type") not in (None, "object") and not node.get("properties")):
        raise ValueError("字段路径不属于当前配置定义，数组须整体编辑")
    resolved = _resolve(root, child, current=current)
    if node.get("x-backyard-user-action") or resolved.get("x-backyard-user-action"):
        resolved = {**resolved, "readOnly": True, "x-backyard-user-action": True}
    elif node.get("readOnly"):
        resolved = {**resolved, "readOnly": True}
    return resolved


def protected(key: str, node: dict, parent: tuple[str, ...] = ()) -> bool:
    if key == "auth" and parent[-2:] == ("network", "proxy"):
        return True
    normalized = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return bool(node.get("writeOnly") or node.get("format") == "password" or _PRIVATE.search(normalize_query(normalized)))


def field_schema(root: dict, path: tuple[str, ...], values: object = REMOVE) -> dict:
    node = _resolve(root, root, current=values)
    for index, key in enumerate(path):
        values = values.get(key, REMOVE) if isinstance(values, Mapping) else REMOVE
        node = _child(root, node, key, values)
        if protected(key, node, path[:index]):
            raise ValueError("凭据及只写字段请通过原凭据入口办理")
    return node


def edit_hints(root: dict, path: tuple[str, ...], *, writable: bool) -> dict:
    """查询时展开所有可选分支，切换模式时也能找到当前尚未填写的字段。"""
    node = field_schema(root, path)
    if not writable or node.get("readOnly"):
        return {"writable": False, "edit": "read_only"}
    if not (node.get("type") == "object" or node.get("properties") or node.get("additionalProperties")):
        return {"writable": True, "edit": "set"}
    hints = {"writable": False, "edit": "children"}
    children = {}
    for key in node.get("properties", {}):
        child = _child(root, node, key)
        if protected(key, child, path) or child.get("readOnly") or child.get("x-backyard-user-action"):
            continue
        children[key] = json_pointer((*path, key))
        if len(children) == 32:
            break
    hints["children"] = children
    discriminator = node.get("discriminator")
    if discriminator:
        hints["discriminator"] = discriminator["propertyName"]
        hints["variants"] = {
            mode: {"required": [key for key in variant.get("required", ()) if key in children],
                   "fields": [key for key in variant.get("properties", {}) if key in children]}
            for mode, ref in discriminator.get("mapping", {}).items()
            for variant in [_resolve(root, {"$ref": ref})]
        }
    return hints


def validate_edit(root: dict, path: tuple[str, ...], value: object, *, plugin: bool = False, layers: tuple[Mapping, ...] = ()) -> None:
    """同样审查整体替换和移除，不能经父对象清除受保护字段。"""
    for layer in layers:
        previous = resolve_pointer(layer, json_pointer(path), REMOVE)
        if previous is REMOVE:
            continue
        existing = field_schema(root, path, layer)
        if existing.get("readOnly") or (isinstance(previous, Mapping) and layer is layers[0]):
            raise ValueError("不能替换只读字段或已有对象，请按可写叶字段编辑")
        if isinstance(previous, (list, tuple)):
            # 删除或重排数组同样会替换其中已有的受保护字段。
            validate_edit(root, path, list(previous), plugin=plugin)
    # 新建无认证连接时，原 Schema 要求显式空串。禁止借此清除已有凭据。
    if not plugin and path[-2:] == ("model_options", "api_key") and value == "":
        parent = field_schema(root, path[:-1])
        if not _child(root, parent, "api_key").get("readOnly"):
            return
    node = field_schema(root, path, layers[-1] if layers else REMOVE)
    if not plugin and any(path[:min(len(path), len(prefix))] == prefix[:len(path)] for prefix in _MANAGED):
        raise ValueError("该设置须通过原插件或 MCP 管理入口修改")
    if node.get("readOnly") or plugin and any(key in {"command", "args", "cwd"} for key in path):
        raise ValueError("字段只读或需要通过专用操作修改")
    if value is REMOVE:
        if node.get("properties") or node.get("additionalProperties"):
            raise ValueError("请按叶字段恢复继承，避免清除无关子项")
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            validate_edit(root, (*path, key), child, plugin=plugin, layers=layers)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            prefix = node.get("prefixItems", [])
            items = _resolve(root, prefix[index] if index < len(prefix) else node.get("items", {}), current=child)
            validate_edit({"properties": {"item": items}, "$defs": root.get("$defs", {})}, ("item",), child, plugin=plugin)
    elif isinstance(value, str):
        if is_source_placeholder(value) or looks_like_secret_value(value) or redact_source_payload(value, path) != value:
            raise ValueError("不能在字段操作中传递凭据或脱敏占位符")
        if path[-1] == "endpoint":
            url = urlsplit(value)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.query or url.fragment or "\\" in value:
                raise ValueError("服务地址需要不含凭据、查询或片段的 HTTP(S) URL")
        if path[-3:] == ("network", "proxy", "url"):
            ExplicitProxy.validate_url(value)


def public_value(path: tuple[str, ...], value: object, *, schema: dict | None = None, node: dict | None = None) -> object:
    if isinstance(value, Mapping):
        result = {}
        for key, child in value.items():
            definition = _child(schema, node, key, child) if schema is not None and node is not None else {}
            if not protected(key, definition, path):
                result[key] = public_value((*path, key), child, schema=schema, node=definition)
        return result
    if isinstance(value, (list, tuple)):
        items = (node or {}).get("items", {})
        prefix = (node or {}).get("prefixItems", [])
        entries = []
        for index, child in enumerate(value):
            definition = _resolve(schema or {}, prefix[index] if index < len(prefix) else items, current=child)
            if protected(str(index), definition):
                return "[已隐藏]"
            entries.append(public_value((*path, str(index)), child, schema=schema, node=definition))
        return entries
    if isinstance(value, str):
        if (path[-3:] == ("network", "proxy", "url") or path[-1] == "endpoint") and any(c in value for c in "@?#"):
            return "[已隐藏]"
        if path[-1] == "system_prompt":
            return {"length": len(value), "digest": config_revision({"text": value})}
        if is_source_placeholder(value) or looks_like_secret_value(value):
            return "[已隐藏]"
    return value


def walk_fields(root: dict, values: Mapping, *, declared_only: bool = False) -> Iterator[tuple[tuple[str, ...], dict]]:
    def visit(node: dict, current: object, path: tuple[str, ...]):
        if len(path) >= 32 or node.get("writeOnly"):
            return
        actual = current if isinstance(current, Mapping) else {}
        keys = node.get("properties", {}).keys()
        for key in sorted(keys if declared_only else keys | actual.keys()):
            if key not in node.get("properties", {}) and node.get("additionalProperties") is False and not any(
                re.search(pattern, key) for pattern in node.get("patternProperties", {})
            ):
                # 运行时派生值没有来源定义，不可通过搜索获得编辑权。
                continue
            child = _child(root, node, key, actual.get(key, REMOVE))
            if protected(key, child, path):
                continue
            location = (*path, key)
            yield location, child
            if child.get("properties") or isinstance(actual.get(key), Mapping):
                yield from visit(child, actual.get(key), location)

    yield from visit(_resolve(root, root, current=values), values, ())


def declared_fields(schema: dict, values: dict | None = None) -> dict[str, dict]:
    # 使用同版本清单。自由键值和进程启动参数不能作为普通设置展示或送回模型。
    if not isinstance(schema, dict) or schema.get("writeOnly"):
        return {}
    result = {}
    for path, node in walk_fields(schema, values or {}, declared_only=True):
        if (node.get("properties") or any(key in {"command", "args", "cwd"} for key in path)
                or node.get("type") == "object" or not node.get("type")):
            continue
        result[json_pointer(path)[1:]] = {**node, "$defs": schema.get("$defs", {})}
    return result


def search_fields(root: dict, values: Mapping, query: str, *, offset: int, limit: int,
                  writable: bool) -> dict:
    fields = ((path, node) for path, node in walk_fields(root, values)
              if not any(path[:len(prefix)] == prefix for prefix in _MANAGED))
    return match_fields(fields, query, offset=offset, limit=limit, writable=writable)


def match_fields(fields: Iterable[tuple[tuple[str, ...], dict]], query: str, *, offset: int, limit: int,
                 writable: bool) -> dict:
    """只对已获准的字段定义排名，不读取对应值。"""
    phrase = normalize_query(query)
    terms = query_terms(phrase)
    hits = []
    for path, node in fields:
        pointer = json_pointer(path)
        # 路径查询仅匹配路径本身，避免单个分词占满另一来源的首屏。
        if phrase.startswith("/") and not normalize_query(pointer).startswith(phrase):
            continue
        label = node.get("title")
        if not isinstance(label, str) or not label:
            label = path[-1]
        description = node.get("description")
        aliases = node.get("x-aliases", ())
        if not isinstance(aliases, (list, tuple)) or not all(isinstance(alias, str) for alias in aliases):
            aliases = ()
        evidence = {"path": pointer, "title": label, "description": description if isinstance(description, str) else "",
                    "alias": " ".join(aliases)}
        rank, match = 0, "path"
        leaf = normalize_query(path[-1])
        for name, value in evidence.items():
            text = normalize_query(value)
            weight = {"path": 4, "title": 5, "description": 2, "alias": 3}[name]
            score = (10000 if name == "path" and text == phrase else
                     5000 if phrase and (name == "title" and text == phrase or name == "path" and leaf == phrase) else
                     2500 if name == "alias" and phrase in map(normalize_query, aliases) else
                     weight * (20 * int(phrase in text) + sum(len(term) for term in terms if term in text)))
            if not score and name in {"path", "title"} and is_subsequence(phrase, text):
                score = 1
            if score > rank:
                rank, match = score, name
        if rank:
            hits.append((-rank, len(path), pointer, label, match, evidence[match], node.get("readOnly")))
    hits.sort()
    items = [{"id": key, "name": title[:180], "match": matched, "evidence": reason[:180],
              "rank": -score, "writable": writable and not readonly}
             for score, _, key, title, matched, reason, readonly in hits[offset:offset + limit]]
    return {"items": items, "next_offset": offset + limit if offset + limit < len(hits) else None}


def field_revision(document) -> str:
    """续页与后续只读动作绑定原来源、原生效版本与 Schema，不能沿用新同名对象。"""
    return config_revision({"gateway": document.gateway_id, "workspace": getattr(document, "workspace_id", None),
                            "source": document.source_key, "active": document.active_revision,
                            "layer": document.layer_revision, "generation": document.source_generation,
                            "file": document.file_digest, "schema": document.json_schema})


def search_source_fields(document, query: str, *, offset: int, limit: int) -> ConfigFieldPageDTO:
    """只在选定来源内定位真实定义；未声明的继承字段不伪造跳转坐标。"""
    workspace = getattr(document, "workspace_id", None)
    scope = "workspace" if workspace else "gateway"
    local = source_values(parse_source_text(document.jsonc), scope)
    root = field_root(document.json_schema, scope)
    values = {**document.effective, "profiles": local["profiles"]}
    page = search_fields(root, values, query, offset=offset, limit=limit, writable=document.writable)
    items = []
    for item in page["items"]:
        path = parts(item["id"])
        value = resolve_pointer(local, item["id"], REMOVE)
        defined = value is not REMOVE
        if isinstance(value, Mapping):
            item["writable"] = False
        items.append(ConfigFieldMatchDTO(**item, definition_path=json_pointer(source_path(path, scope)) if defined else None))
    return ConfigFieldPageDTO(gateway_id=document.gateway_id, workspace_id=workspace, source_key=document.source_key,
                              revision=field_revision(document), items=items, next_offset=page["next_offset"])
