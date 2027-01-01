"""仅跟随显式父引用，在一个 owner 候选内解析并缓存节点。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import copy
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast
from urllib.parse import quote, unquote, urlsplit
from weakref import ReferenceType, ref

from backyard_plugin_sdk.failures import validation_issues
from jsonpointer import resolve_pointer
from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry
from referencing.exceptions import Unresolvable

from app.core.config_sources import (
    StableConfigFile,
    parse_stable_config_file,
    read_stable_config_file,
)
from app.core.resource_uri import parse_resource_uri

from .merge import SettingsMerger
from .schema import config_document_schema
from .values import ConfigValue, FieldOrigin, NodeLocation, ResolvedNode, freeze

# 解析结果不可变；校验直接接受只读映射和元组，不为每个模型物化整个工作区。
_Validator = validators.extend(Draft202012Validator, type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
    "object": lambda _checker, value: isinstance(value, Mapping),
    "array": lambda _checker, value: isinstance(value, (list, tuple)),
}))


class ConfigNodeValidationError(ValueError):
    """配置 owner 已核定的安全问题；原生异常仍沿 cause 留给诊断。"""

    def __init__(self, error: ValidationError, *, source_uri: str, document_path: bool) -> None:
        self.issues = validation_issues(error)
        # 只公开已知字段名，不将任意额外键或其值复制到诊断。
        if (error.validator == "additionalProperties"
                and tuple(error.absolute_path) == ("settings", "gateway", "user_data")
                and "source" in error.instance):
            self.issues[0].update(
                path=["settings", "gateway", "user_data", "source"], path_exact=True,
                message="不支持 settings.gateway.user_data.source，请使用 settings.gateway.user_data.shared_source",
            )
        if not document_path:
            # 合并后的 settings/options 坐标不等于任一来源文档的原文路径。
            for issue in self.issues:
                issue["path_exact"] = False
        super().__init__(f"配置节点校验失败: {self.issues[0]['message']}")
        self.source_uri = source_uri


class ConfigGraph:
    def __init__(
        self,
        *,
        domain: Literal["gateway", "workspace"],
        version: int,
        owner_id: str,
        entry: Path,
        aliases: Mapping[str, Path],
        settings_schema: dict[str, object],
        options_schema: dict[str, object],
        source_uri: Callable[[Path], str],
        source_key: Callable[[Path], str],
        authorize_source: Callable[[Path], bool],
        registered_uris: Mapping[str, Path] | None = None,
        read_source: Callable[[Path], StableConfigFile] = read_stable_config_file,
        source_documents: Mapping[str, Mapping[str, ConfigValue]] | None = None,
        document_overrides: Mapping[str, Mapping[str, ConfigValue]] | None = None,
        scope_settings_override: Mapping[str, ConfigValue] | None = None,
        proxy_environment: Mapping[str, str] | None = None,
        document_schema: dict[str, object] | None = None,
    ) -> None:
        self.domain, self.version, self.owner_id = domain, version, owner_id
        # 入口、别名和登记 URI 可以指向同一文件。只在本次建图时共享路径解析。
        @cache
        def resolve_path(path: Path) -> Path:
            return path.expanduser().resolve()

        self.entry = NodeLocation(resolve_path(entry))
        self._aliases = {key: resolve_path(path) for key, path in aliases.items()}
        allowed_aliases = {f"builtin:{domain}", f"user:{domain}", f"user:{domain}_local"}
        if self._aliases.keys() - allowed_aliases:
            raise ValueError("配置别名不属于当前配置域")
        self._registered_uris = {
            uri: resolve_path(path) for uri, path in (registered_uris or {}).items()
        }
        for uri in self._registered_uris:
            self._require_config_uri(uri)
        self._source_uri_provider, self._authorize_source, self._read_source = source_uri, authorize_source, read_source
        self._source_key_provider = source_key
        self._source_keys: dict[str, str] = {}
        # active/pending 的固定来源由原快照 owner 提供；禁止读取当前文件补齐历史定义。
        self._source_documents = source_documents
        self._document_overrides = document_overrides or {}
        self._documents: dict[Path, Mapping[str, ConfigValue]] = {}
        self._source_locations: dict[str, Path] = {}
        self._dependencies: dict[Path, StableConfigFile] = {}
        self._previous_graph: ReferenceType[ConfigGraph] | None = None
        self._nodes: dict[NodeLocation, ResolvedNode] = {}
        self._scope: ResolvedNode | None = None
        self._scope_settings_override = scope_settings_override
        self.proxy_environment = MappingProxyType(dict(proxy_environment or {}))
        self._local_settings: dict[NodeLocation, Mapping[str, ConfigValue]] = {}
        self._validated: set[tuple[NodeLocation, Literal["settings", "options"]]] = set()
        self._resolving: list[NodeLocation] = []
        self._merger = SettingsMerger(settings_schema)
        # schema 由原配置 owner 校验；候选只验证数据，不能每次按模型重复元校验相同的 $defs。
        self._settings_validator = _Validator(settings_schema, registry=Registry())
        self._options_validator = _Validator(options_schema, registry=Registry())
        self._document_validator = _Validator(
            document_schema if document_schema is not None else config_document_schema(domain=domain, version=version),
            registry=Registry(),
        )

    @property
    def source_keys(self) -> Mapping[str, str]:
        """来源键由实际 owner 登记；消费者不从 URI 文本或 basename 猜身份。"""
        return MappingProxyType(self._source_keys)

    @property
    def dependencies(self) -> Mapping[Path, StableConfigFile]:
        """失败候选的缺失来源也保留；后续观察和提交仍由原 owner 决定。"""
        return MappingProxyType(self._dependencies)

    @property
    def source_documents(self) -> Mapping[str, Mapping[str, ConfigValue]]:
        """原快照可保存已读定义，避免重启时拿新父链解释旧 active。"""
        return MappingProxyType({uri: self._documents[path] for uri, path in self._source_locations.items()
                                 if path in self._documents})

    @property
    def source_locations(self) -> Mapping[str, Path]:
        """原 owner 用于监听和 URI 定位；原生路径不进入来源快照。"""
        return MappingProxyType(self._source_locations)

    @property
    def nodes(self) -> tuple[ResolvedNode, ...]:
        """只返回本图已解析的唯一节点，不展开尚未使用的根或 profile。"""
        return tuple(self._nodes.values())

    def resolve_scope(self) -> ResolvedNode:
        if self._scope is None:
            if self.entry in self._resolving:
                raise ValueError("配置继承出现循环：未完成的 scope 不能作为自身祖先上下文")
            scope = self._resolve(self.entry)
            if self._scope_settings_override is not None:
                # 原运行时设置是可见的逻辑子节点，不伪造文件或另建合并优先级。
                location = NodeLocation(self.entry.path, "/runtime_override")
                node_id = self.owner_id + "#runtime_override"
                local = cast(Mapping[str, ConfigValue], freeze(self._scope_settings_override))
                merged, origins = self._merger.merge(
                    scope.settings, local, origin=FieldOrigin(node_id, "", ("settings",)),
                    inherited_origins=scope.origins,
                )
                self._local_settings[location] = local
                self._source_keys[""] = "workspace_runtime_override"
                scope = ResolvedNode(node_id, location, scope, merged, origins)
                self._nodes[location] = scope
            self._validate_node(scope, "settings")
            self._scope = scope
        return self._scope

    def local_settings(self, node: ResolvedNode) -> Mapping[str, ConfigValue]:
        """返回节点自己的定义，包含无文件的运行时子节点。"""
        return self._local_settings[node.location]

    def at_scope(self, scope: ResolvedNode) -> ConfigGraph:
        """从同一份来源视图解析声明所在的作用域；上下文引用缓存仅在该作用域内有效。"""
        if scope is self.resolve_scope():
            return self
        graph = copy(self)
        graph.entry = scope.location
        graph._scope = scope
        graph._scope_settings_override = None
        graph._nodes = {node.location: node for node in scope.chain}
        graph._local_settings = {node.location: self.local_settings(node) for node in scope.chain}
        graph._validated = set()
        graph._resolving = []
        return graph

    def node_reference(self, node: ResolvedNode) -> str:
        """给配置 writer 返回可冷启动解析的表达式；原生路径只由目标 owner 解释。"""
        if node.location == self.resolve_scope().location:
            return f"context:{self.domain}"
        source = next((alias for alias, path in self._aliases.items() if path == node.location.path),
                      quote(node.location.path.as_posix(), safe="/:"))
        return source + ("#" + quote(node.location.pointer, safe="/~") if node.location.pointer else "")

    def resolve_provider(self, provider_id: str) -> ResolvedNode:
        scope = self.resolve_scope()
        path = ("workspace", "llm", "providers", provider_id, "config_ref")
        return self._selected_node(scope, path)

    def resolve_model(self, provider_id: str, model_id: str) -> ResolvedNode:
        scope = self.resolve_scope()
        path = ("workspace", "llm", "providers", provider_id, "models", model_id, "config_ref")
        return self._selected_node(scope, path)

    def resolve_tool_network(self, profile_id: str) -> ResolvedNode:
        """仅解析登记的网络引用，不要求该节点同时具有模型连接参数。"""
        scope = self.resolve_scope()
        path = ("workspace", "tooling", "network", "profiles", profile_id, "config_ref")
        location = self._selected_location(scope, path)
        return self._resolve(location)

    def _selected_node(self, scope: ResolvedNode, path: tuple[str, ...]) -> ResolvedNode:
        result = self._resolve(self._selected_location(scope, path))
        self._validate_node(result, "options")
        return result

    def _selected_location(self, scope: ResolvedNode, path: tuple[str, ...]) -> NodeLocation:
        if self.domain != "workspace":
            raise ValueError("仅 Workspace 配置域支持此配置引用")
        reference: ConfigValue = scope.settings
        for key in path:
            if not isinstance(reference, Mapping) or key not in reference:
                raise ValueError("配置对象缺少 config_ref 或稳定身份不存在")
            reference = reference[key]
        if not isinstance(reference, str) or not reference:
            raise TypeError("config_ref 必须为非空字符串")
        origin = scope.origins.locate(path)
        declaration = next(node.location for node in scope.chain if node.node_id == origin.node_id)
        return self._reference_location(reference, declaration)

    def resolve_reference(self, reference: str, *, declared_at: NodeLocation) -> ResolvedNode:
        self.resolve_scope()
        result = self._resolve(self._reference_location(reference, declared_at))
        self._validate_node(result, "options")
        return result

    def _validate_node(self, node: ResolvedNode, kind: Literal["settings", "options"]) -> None:
        key = (node.location, kind)
        if key in self._validated:
            return
        previous = self._previous_graph() if self._previous_graph else None
        if previous is None or previous._nodes.get(node.location) is not node or key not in previous._validated:
            if kind == "settings":
                self._validate(self._settings_validator, node.settings, self.entry)
            else:
                options = {key: value for key, value in node.settings.items() if key in {"network", "model_options"}}
                self._validate(self._options_validator, options, node.location)
        self._validated.add(key)

    def _reference_location(self, reference: str, declared_at: NodeLocation) -> NodeLocation:
        source, separator, fragment = reference.partition("#")
        pointer = unquote(fragment) if separator else ""
        if pointer and (not pointer.startswith("/profiles/") or pointer.count("/") != 2):
            raise ValueError("配置引用只能指向根或一个 profiles 节点")
        if source.startswith("context:"):
            if pointer:
                raise ValueError("上下文引用不接受 fragment")
            if source == f"context:{self.domain}":
                return self.resolve_scope().location
            if source.startswith("context:provider/") and self.domain == "workspace":
                provider_id = source.removeprefix("context:provider/")
                if not provider_id or "/" in provider_id:
                    raise ValueError("Provider 上下文引用必须包含一个稳定 ID")
                return self.resolve_provider(provider_id).location
            raise ValueError("上下文引用不属于当前配置域")
        if source in self._aliases:
            return NodeLocation(self._aliases[source], pointer)
        if source in self._registered_uris:
            return NodeLocation(self._registered_uris[source], pointer)
        if not source:
            return NodeLocation(declared_at.path, pointer)
        parsed = urlsplit(source)
        if parsed.scheme and not Path(source).is_absolute():
            raise ValueError("未知配置别名、未登记 URI 或不支持的网络来源")
        # 文件引用和 fragment 分别解码；文件名里的 # 不得变成节点分隔符。
        path = Path(unquote(source)).expanduser()
        if not path.is_absolute():
            path = declared_at.path.parent / path
        return NodeLocation(path.resolve(), pointer)

    def reuse_validated_nodes_from(self, previous: ConfigGraph) -> None:
        """只借用同一 owner 和 schema 的验证结果，不保留旧图或跳过本次依赖读取。"""
        def same_schema(current: Mapping, prior: Mapping) -> bool:
            # owner 给相同的 $defs 加上入口引用。只认同一份定义，避免把 true 和 1 当成相同约束。
            return current is prior or (current.keys() == prior.keys() and all(
                value is prior[key] for key, value in current.items()
            ))

        if (self.owner_id == previous.owner_id and self.domain == previous.domain
                and self.version == previous.version
                and self._document_validator.schema is previous._document_validator.schema
                and same_schema(self._settings_validator.schema, previous._settings_validator.schema)
                and same_schema(self._options_validator.schema, previous._options_validator.schema)
                and previous._source_documents is None):
            self._previous_graph = ref(previous)

    def _document(self, path: Path) -> Mapping[str, ConfigValue]:
        if path in self._documents:
            return self._documents[path]
        if self.domain == "gateway" and ".bkyd" in path.parts:
            raise PermissionError("Gateway 禁止读取工作区配置来源")
        if not self._authorize_source(path):
            raise PermissionError("配置来源不在当前 owner 的可读范围")
        uri = self._source_uri(path)
        if uri in self._source_locations and self._source_locations[uri] != path:
            raise ValueError("不同配置文件不能使用同一来源 URI")
        self._source_locations[uri] = path
        self._source_keys[uri] = self._source_key_provider(path)
        if self._source_documents is not None:
            if uri not in self._source_documents:
                raise ValueError(f"固定配置快照缺少来源定义: source={uri}")
            document = self._source_documents[uri]
        else:
            snapshot = self._read_source(path)
            self._dependencies[path] = snapshot
            previous = self._previous_graph() if self._previous_graph else None
            if (previous is not None and uri not in self._document_overrides
                    and uri not in previous._document_overrides and previous._source_locations.get(uri) == path
                    and snapshot.raw_bytes is not None and path in previous._documents
                    and snapshot.raw_bytes == previous._dependencies[path].raw_bytes):
                self._documents[path] = previous._documents[path]
                return self._documents[path]
            document = (self._document_overrides[uri] if uri in self._document_overrides
                        else parse_stable_config_file(snapshot))
            if document is None:
                raise FileNotFoundError("声明的配置来源不存在")
        self._validate(self._document_validator, document, NodeLocation(path))
        immutable = cast(Mapping[str, ConfigValue], freeze(document))
        self._documents[path] = immutable
        return immutable

    def _validate(self, validator: Draft202012Validator, value: object, location: NodeLocation) -> None:
        try:
            validator.validate(value)
        except Unresolvable as error:
            raise ValueError("配置 schema 引用无法解析；禁止自动下载远端 schema") from error
        except ValidationError as error:
            # 正文、原生路径及秘密仅保留在原始异常链，不拼入普通错误。
            raise ConfigNodeValidationError(
                error, source_uri=self._source_uri(location.path),
                document_path=validator is self._document_validator,
            ) from error

    def _resolve(self, location: NodeLocation) -> ResolvedNode:
        if location in self._nodes:
            return self._nodes[location]
        if location in self._resolving:
            chain = " → ".join(self._node_id(item) for item in (*self._resolving, location))
            raise ValueError(f"配置继承出现循环: {chain}")
        self._resolving.append(location)
        try:
            document = self._document(location.path)
            # jsonpointer 的缺键异常会包含完整文档；使用其 default API 保持秘密不外泄。
            definition = resolve_pointer(document, location.pointer, default=None)
            if definition is None:
                raise ValueError(f"配置引用未指向节点: source={self._source_uri(location.path)}, node={location.pointer}")
            definition = cast(Mapping[str, ConfigValue], definition)
            settings = definition["settings"]
            self._local_settings[location] = settings
            parent_ref = definition.get("extends")
            parent = self._resolve(self._reference_location(parent_ref, location)) if isinstance(parent_ref, str) else None
            # 本次已经重新鉴权、读取文件并解析父引用。父节点或本地定义任一变化均从此处重算。
            previous = self._previous_graph() if self._previous_graph else None
            node_id = self._node_id(location)
            if (previous is not None and (prior := previous._nodes.get(location)) is not None
                    and prior.node_id == node_id and prior.parent is parent
                    and previous._local_settings[location] is settings):
                self._nodes[location] = prior
                return prior
            origin = FieldOrigin(node_id, self._source_uri(location.path),
                                 (*self._pointer_parts(location.pointer), "settings"))
            merged, origins = self._merger.merge(
                parent.settings if parent else None, settings,
                origin=origin, inherited_origins=parent.origins if parent else None,
            )
            result = ResolvedNode(node_id, location, parent,
                                  cast(Mapping[str, ConfigValue], merged), origins)
            self._nodes[location] = result
            return result
        finally:
            self._resolving.pop()

    def _node_id(self, location: NodeLocation) -> str:
        return f"{self.owner_id}|{self._source_uri(location.path)}#{location.pointer}"

    def _source_uri(self, path: Path) -> str:
        uri = self._source_uri_provider(path)
        self._require_config_uri(uri)
        return uri

    def _require_config_uri(self, uri: str) -> None:
        parsed = parse_resource_uri(uri)
        if parsed.kind != "config":
            raise ValueError("配置来源 URI 必须为已登记的 config 资源")
        if (self.domain == "gateway" and parsed.scope == "workspace") or (self.domain == "workspace" and parsed.scope == "gateway"):
            raise PermissionError("配置来源 URI 不属于当前配置域")

    @staticmethod
    def _pointer_parts(pointer: str) -> tuple[str, ...]:
        return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:])
