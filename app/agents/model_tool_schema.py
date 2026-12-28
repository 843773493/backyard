from __future__ import annotations

import hashlib
import json
import threading
from functools import cache, lru_cache, partial
from typing import Any, cast

from cachetools import LRUCache
from jsonschema import Draft202012Validator, validators
from jsonschema.protocols import Validator
from jsonschema_rs import Draft202012Validator as CompiledDraft202012Validator
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel
from referencing import Registry, Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

from app.domain.itemized.hashing import canonical_json_bytes

_SCHEMA_VALIDATION_CACHE: LRUCache[tuple[type[Validator], bool, bytes], bool] = LRUCache(maxsize=256)
_SCHEMA_VALIDATION_LOCK = threading.Lock()


class CallBoundStructuredTool(StructuredTool):
    """把受信身份和完整 JSON 参数分开传入，不占用任何公开 schema 字段。"""

    def _to_args_and_kwargs(
        self, tool_input: str | dict[str, Any], tool_call_id: str | None,
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        args, kwargs = super()._to_args_and_kwargs(tool_input, tool_call_id)
        if args:
            raise TypeError("带调用身份的工具只接受 object 参数")
        # config／run_manager 等也可能是公开字段，不能经过 BaseTool 的 kwargs 注入通道。
        return (tool_call_id or "", self.name, kwargs), {}


@lru_cache(maxsize=256)
def _shared_public_model(
    input_model: type[BaseModel], name: str, description: str,
) -> type[BaseModel]:
    # 仍由 LangChain 过滤注入字段并缓存 JSON Schema；不持有运行工具及其闭包。
    definition = StructuredTool(name=name, description=description, args_schema=input_model)
    return cast(type[BaseModel], definition.tool_call_schema)


def _get_tool_call_schema(tool: BaseTool) -> type[BaseModel] | dict[str, Any] | None:
    if (
        isinstance(tool, BaseTool)
        and type(tool).tool_call_schema is BaseTool.tool_call_schema
        and not isinstance(tool.args_schema, dict)
        and tool._tool_call_schema_memo is None
    ):
        # 回填框架原 memo，后续 SDK 直接读取也复用同一模型；name、description、
        # args_schema 重新赋值及 model_copy 的失效继续由 BaseTool 负责。
        tool._tool_call_schema_memo = _shared_public_model(
            tool.get_input_schema(), tool.name, tool.description,
        )
    return getattr(tool, "tool_call_schema", None)


@cache
def _generated_schema_checker() -> CompiledDraft202012Validator:
    # 编译标准元模式，正则与 URI 仍由原方言的格式检查器解释。
    return CompiledDraft202012Validator(
        Draft202012Validator.META_SCHEMA, offline=True, validate_formats=True,
        formats={name: partial(Draft202012Validator.FORMAT_CHECKER.conforms, format=name)
                 for name in ("regex", "uri", "uri-reference")},
    )


def _checked_schema(
    schema: dict[str, Any], *, generated: bool,
) -> tuple[dict[str, Any], bytes, type[Validator]]:
    """校验公开契约及本地引用；禁止隐式联网或未知方言降级。"""
    # 每次读取当前完整定义并隔离嵌套容器，避免调用方修改 validator/schema 后污染后续校验。
    encoded = canonical_json_bytes(schema)
    schema = json.loads(encoded)
    dialect = schema.get("$schema", Draft202012Validator.META_SCHEMA["$id"])
    if not isinstance(dialect, str):
        raise TypeError("工具 JSON Schema 的 $schema 必须是 URI 字符串")
    # 使用库已登记的标准方言，不让 validator_for 对未知 URI 警告后降级。
    validator_type = validators.validator_for({"$schema": dialect}, default=Draft202012Validator)
    if dialect.rstrip("#") != validator_type.META_SCHEMA.get("$id", validator_type.META_SCHEMA.get("id", "")).rstrip("#"):
        raise ValueError(f"工具 JSON Schema 方言不受支持: {schema.get('$schema')!r}")
    # 只保留精确内容的成功回执；不缓存可变 schema、validator 或参数验证结果。
    compiled = generated and "$schema" not in schema
    key = (validator_type, compiled, hashlib.sha256(encoded).digest())
    with _SCHEMA_VALIDATION_LOCK:
        checked = _SCHEMA_VALIDATION_CACHE.get(key, False)
    # 仅优化 Pydantic 生成的标准声明。显式方言、字典契约和错误详情沿用原校验器。
    if not checked and (not compiled or not _generated_schema_checker().is_valid(schema)):
        validator_type.check_schema(schema)
    # 规范 JSON 的所有引用和方言关键字都含字面 $。不存在时可直接证明引用集合为空。
    if not checked and b"$" in encoded:
        resource = Resource.from_contents(schema, default_specification=DRAFT202012)
        registry = Registry().with_resource("", resource)
        pending = [(resource, registry.resolver().in_subresource(resource))]
        while pending:
            current, resolver = pending.pop()
            if isinstance(current.contents, dict):
                for keyword in ("$ref", "$dynamicRef", "$recursiveRef"):
                    reference = current.contents.get(keyword)
                    if reference is None:
                        continue
                    if not isinstance(reference, str) or (reference and not reference.startswith("#")):
                        raise ValueError(f"工具 JSON Schema 只支持本地引用: {keyword}={reference!r}")
                    try:
                        resolver.lookup(reference)
                    except Unresolvable as error:
                        raise ValueError(f"工具 JSON Schema 本地引用无法解析: {reference!r}") from error
            pending.extend((child, resolver.in_subresource(child)) for child in current.subresources())
    if not checked:
        with _SCHEMA_VALIDATION_LOCK:
            _SCHEMA_VALIDATION_CACHE[key] = True
    return schema, encoded, validator_type


def model_tool_schema_validator(schema: dict[str, Any], *, generated: bool = False) -> Validator:
    """只有实际参数校验才需要独立的 validator 和引用注册表。"""
    schema, _, validator_type = _checked_schema(schema, generated=generated)
    resource = Resource.from_contents(schema, default_specification=DRAFT202012)
    return validator_type(schema, registry=Registry().with_resource("", resource))


def get_model_tool_schema(tool: BaseTool) -> type[BaseModel]:
    """返回 LangChain 面向模型公开的权威 Pydantic 工具参数模型。"""
    tool_call_schema = _get_tool_call_schema(tool)
    if not isinstance(tool_call_schema, type) or not issubclass(
        tool_call_schema,
        BaseModel,
    ):
        raise TypeError(
            "工具缺少模型可见的 Pydantic tool_call_schema: "
            f"tool_name={tool.name} tool_type={type(tool).__name__}"
        )
    return tool_call_schema


def validate_model_tool_arguments(
    tool: BaseTool,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """按公开契约校验，保留字典参数及本地模型既有转换和额外字段策略。"""
    if not isinstance(arguments, dict):
        raise TypeError(
            "模型工具参数必须是 object: "
            f"tool_name={tool.name} actual_type={type(arguments).__name__}"
        )
    tool_call_schema = _get_tool_call_schema(tool)
    if isinstance(tool_call_schema, dict):
        # 定义校验可复用，当前调用参数始终经过真实 validator。
        model_tool_schema_validator(tool_call_schema).validate(arguments)
        return dict(arguments)

    # LangChain 的公开 subset model 不继承原模型的 extra 配置，但不得因此
    # 放宽本地工具的 forbid 或丢失 allow；注入字段仍不参与公开模型校验。
    public_model = get_model_tool_schema(tool)
    input_model = cast(type[BaseModel], tool.get_input_schema())
    injected = arguments.keys() & (input_model.model_fields.keys() - public_model.model_fields.keys())
    if injected:
        raise ValueError(f"工具 {tool.name} 的后端注入参数不得由模型提供: {sorted(injected)}")
    parsed = public_model.model_validate(arguments, extra=input_model.model_config.get("extra"))
    # subset 的序列化器仍按其原 ignore 配置编译，显式保留本次 allow 的字段。
    return {**parsed.model_dump(), **(parsed.model_extra or {})}


def filter_tool_event_injected_arguments(
    tool: BaseTool,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """移除工具事件的后端注入值，保留 Provider 原参数及其校验错误。"""
    if not isinstance(arguments, dict):
        raise TypeError(
            "工具事件参数必须是 object: "
            f"tool_name={tool.name} actual_type={type(arguments).__name__}"
        )

    tool_call_schema = _get_tool_call_schema(tool)
    if not isinstance(tool_call_schema, dict) and not (
        isinstance(tool_call_schema, type)
        and issubclass(tool_call_schema, BaseModel)
    ):
        raise TypeError(
            "工具缺少模型可见的 JSON Schema: "
            f"tool_name={tool.name} tool_type={type(tool).__name__}"
        )
    # 与 LangChain callback 使用同一注入参数过滤规则。观察链不能再次校验、
    # 转换或丢弃原参数，否则 schema 错误调用会失去 canonical claim 身份。
    # 真正的参数校验仍由 BaseTool 执行 owner 完成。
    return tool._filter_injected_args(arguments)


def freeze_model_tool_schema(tool: BaseTool) -> tuple[dict[str, Any], bytes]:
    """同一份已校验的公开定义，分别供模型读取和目录冻结。"""
    tool_call_schema = _get_tool_call_schema(tool)
    parameters = (
        dict(tool_call_schema)
        if isinstance(tool_call_schema, dict)
        else get_model_tool_schema(tool).model_json_schema()
    )
    if not isinstance(parameters, dict):
        raise TypeError(
            "模型可见工具 JSON Schema 不是 object: "
            f"tool_name={tool.name} tool_type={type(tool).__name__}"
        )
    if not isinstance(tool_call_schema, dict):
        extra = cast(type[BaseModel], tool.get_input_schema()).model_config.get("extra")
        if extra in {"forbid", "allow"}:
            parameters = {**parameters, "additionalProperties": extra == "allow"}
    schema, encoded, _ = _checked_schema(parameters, generated=not isinstance(tool_call_schema, dict))
    return schema, encoded


def export_model_tool_json_schema(tool: BaseTool) -> dict[str, Any]:
    """导出发送给模型及请求回放使用的公开 JSON Schema。"""
    return freeze_model_tool_schema(tool)[0]
