from __future__ import annotations

import gc
import weakref
from typing import Any, ClassVar

import pytest
from cachetools import LRUCache
from jsonschema import Draft202012Validator, SchemaError
from jsonschema import ValidationError as JsonSchemaValidationError
from langchain_core.tools import StructuredTool, tool
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.errors import PydanticInvalidForJsonSchema

from app.agents import model_tool_schema
from app.agents.model_tool_schema import (
    export_model_tool_json_schema,
    filter_tool_event_injected_arguments,
    get_model_tool_schema,
    model_tool_schema_validator,
    validate_model_tool_arguments,
)


@pytest.fixture
def schema_checks(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    monkeypatch.setattr(model_tool_schema, "_SCHEMA_VALIDATION_CACHE", LRUCache(maxsize=2))
    checked = []
    check_schema = Draft202012Validator.check_schema

    def track(parameters):
        checked.append(parameters)
        check_schema(parameters)

    monkeypatch.setattr(Draft202012Validator, "check_schema", staticmethod(track))
    return checked


def test_public_model_reused_across_tools_without_sharing_execution_context() -> None:
    class Input(BaseModel):
        count: int = Field(ge=1)

    def create(label: str) -> StructuredTool:
        return StructuredTool(
            name="shared", description="共享声明，独立运行上下文", args_schema=Input,
            func=lambda count: f"{label}:{count}",
        )

    first, second = create("first"), create("second")
    first_export = export_model_tool_json_schema(first)
    second_export = export_model_tool_json_schema(second)
    assert first.tool_call_schema is second.tool_call_schema
    assert first_export == second_export
    first_export["properties"]["count"]["minimum"] = -1
    assert export_model_tool_json_schema(second)["properties"]["count"]["minimum"] == 1
    assert first.invoke({"count": "2"}) == "first:2"
    assert second.invoke({"count": 3}) == "second:3"
    with pytest.raises(ValidationError):
        validate_model_tool_arguments(second, {"count": 0})
    references = weakref.ref(first), weakref.ref(second)
    del first, second
    gc.collect()
    assert all(reference() is None for reference in references)


def test_public_model_tracks_reassignment_and_model_copy() -> None:
    class Input(BaseModel):
        value: str

    class Replacement(BaseModel):
        value: int

    target = StructuredTool(name="original", description="原定义", args_schema=Input)
    original = get_model_tool_schema(target)
    target.name = "renamed"
    renamed = get_model_tool_schema(target)
    assert renamed is not original
    assert renamed.model_json_schema()["title"] == "renamed"
    target.description = "新描述"
    assert get_model_tool_schema(target).model_json_schema()["description"] == "新描述"
    target.args_schema = Replacement
    assert export_model_tool_json_schema(target)["properties"]["value"]["type"] == "integer"
    copied = target.model_copy(update={"name": "original", "description": "原定义", "args_schema": Input})
    assert get_model_tool_schema(copied) is original
    assert export_model_tool_json_schema(target)["properties"]["value"]["type"] == "integer"


def test_shared_public_model_keeps_injected_fields_private() -> None:
    class Input(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True)
        value: str
        runtime: ToolRuntime

    targets = [StructuredTool(name="injected", description="后端注入", args_schema=Input) for _ in range(2)]
    for target in targets:
        assert set(export_model_tool_json_schema(target)["properties"]) == {"value"}
        with pytest.raises(ValueError, match="后端注入参数不得由模型提供"):
            validate_model_tool_arguments(target, {"value": "ok", "runtime": {}})
    assert targets[0].tool_call_schema is targets[1].tool_call_schema


def test_custom_public_schema_remains_owned_by_tool() -> None:
    class CustomSchemaTool(StructuredTool):
        @property
        def tool_call_schema(self) -> dict[str, Any]:
            return {"type": "object", "properties": {self.description: {"type": "string"}}}

    target = CustomSchemaTool(name="custom", description="before", args_schema={"type": "object"})
    assert set(export_model_tool_json_schema(target)["properties"]) == {"before"}
    target.description = "after"
    assert set(export_model_tool_json_schema(target)["properties"]) == {"after"}


def test_model_tool_schema_excludes_runtime_from_all_public_operations() -> None:
    @tool
    def runtime_aware(value: str, count: int, runtime: ToolRuntime) -> str:
        """组合公开参数，运行时由后端注入。"""
        del runtime
        return f"{value}:{count}"

    with pytest.raises(PydanticInvalidForJsonSchema):
        runtime_aware.args_schema.model_json_schema()

    schema = get_model_tool_schema(runtime_aware)
    parameters = export_model_tool_json_schema(runtime_aware)
    validated = validate_model_tool_arguments(
        runtime_aware,
        {"value": "ready", "count": 2},
    )

    assert set(schema.model_fields) == {"value", "count"}
    assert set(parameters["properties"]) == {"value", "count"}
    assert parameters["required"] == ["value", "count"]
    assert validated == {"value": "ready", "count": 2}

    event_arguments = filter_tool_event_injected_arguments(
        runtime_aware,
        {
            "value": "ready",
            "count": 2,
            "runtime": object(),
        },
    )

    assert event_arguments == {"value": "ready", "count": 2}


def test_model_tool_argument_validation_uses_public_schema() -> None:
    @tool
    def count_items(count: int) -> int:
        """返回项目数量。"""
        return count

    with pytest.raises(ValidationError):
        validate_model_tool_arguments(count_items, {"count": "invalid"})

    arguments = {"count": "invalid", "foreign_state": {"status": "completed"}}
    assert filter_tool_event_injected_arguments(count_items, arguments) == arguments

    with pytest.raises(TypeError, match="actual_type=list"):
        validate_model_tool_arguments(count_items, [])  # type: ignore[arg-type]


def test_model_tool_schema_reports_tool_identity_when_public_schema_is_missing() -> (
    None
):
    class _ToolWithoutPublicSchema:
        name = "missing_public_schema"
        tool_call_schema = None

    with pytest.raises(
        TypeError,
        match=("tool_name=missing_public_schema tool_type=_ToolWithoutPublicSchema"),
    ):
        get_model_tool_schema(_ToolWithoutPublicSchema())  # type: ignore[arg-type]


def test_model_tool_schema_exports_dictionary_schema_for_protocol_tools() -> None:
    class _ToolWithDictionarySchema:
        name = "dictionary_schema"
        tool_call_schema: ClassVar[dict[str, Any]] = {"type": "object"}

    assert export_model_tool_json_schema(
        _ToolWithDictionarySchema(),  # type: ignore[arg-type]
    ) == {"type": "object"}


def test_model_tool_arguments_validate_dictionary_schema_for_protocol_tools() -> None:
    class _ToolWithDictionarySchema:
        name = "dictionary_schema"
        tool_call_schema: ClassVar[dict[str, Any]] = {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        }

    assert validate_model_tool_arguments(
        _ToolWithDictionarySchema(),  # type: ignore[arg-type]
        {"value": "ready", "extra": "forwarded"},
    ) == {"value": "ready", "extra": "forwarded"}

    with pytest.raises(JsonSchemaValidationError):
        validate_model_tool_arguments(  # type: ignore[arg-type]
            _ToolWithDictionarySchema(),
            {"value": 123},
        )


def test_declared_draft_is_used_instead_of_default() -> None:
    validator = model_tool_schema_validator({
        "$schema": "http://json-schema.org/draft-07/schema#", "type": "object",
        "dependencies": {"flag": ["other"]},
    })
    with pytest.raises(JsonSchemaValidationError, match="dependency"):
        validator.validate({"flag": True})
    validator.validate({"flag": True, "other": 1})


@pytest.mark.parametrize("schema, message", [
    ({"$schema": "https://unsupported.invalid/schema"}, "方言不受支持"),
    ({"$ref": "https://offline.invalid/schema"}, "只支持本地引用"),
    ({"$ref": "#/$defs/missing"}, "本地引用无法解析"),
])
def test_unsupported_contract_is_rejected_before_execution(schema, message) -> None:
    with pytest.raises(ValueError, match=message):
        model_tool_schema_validator(schema)


def test_schema_export_isolated_from_dictionary_owner() -> None:
    schema = {"type": "object", "$defs": {"value": {"enum": ["a", "b"]}},
              "properties": {"value": {"$ref": "#/$defs/value"}}}
    target = StructuredTool(name="dictionary", description="字典契约", args_schema=schema,
                            func=lambda **arguments: arguments)
    exported = export_model_tool_json_schema(target)
    exported["$defs"]["value"]["enum"].append("mutated")
    assert schema["$defs"]["value"]["enum"] == ["a", "b"]


def test_dictionary_arguments_check_schema_once_and_observe_definition_changes(
    schema_checks: list[object],
) -> None:
    schema = {
        "type": "object", "$defs": {"value": {"type": "string"}},
        "properties": {"value": {"$ref": "#/$defs/value"}}, "required": ["value"],
    }
    target = StructuredTool(name="changing", description="可更新的字典契约", args_schema=schema,
                            func=lambda **arguments: arguments)
    assert validate_model_tool_arguments(target, {"value": "ready"}) == {"value": "ready"}
    assert len(schema_checks) == 1
    target.args_schema["$defs"]["value"]["type"] = "integer"
    with pytest.raises(JsonSchemaValidationError):
        validate_model_tool_arguments(target, {"value": "ready"})
    assert len(schema_checks) == 2
    assert validate_model_tool_arguments(target, {"value": 2}) == {"value": 2}
    assert export_model_tool_json_schema(target)["$defs"]["value"] == {"type": "integer"}
    assert len(schema_checks) == 2


def test_schema_receipt_does_not_share_mutable_validator_or_reference_tree(
    schema_checks: list[object],
) -> None:
    schema = {"type": "object", "$defs": {"value": {"enum": ["original"]}},
              "properties": {"value": {"$ref": "#/$defs/value"}}}
    first = model_tool_schema_validator(schema)
    first.schema["$defs"]["value"]["enum"].append("changed")
    second = model_tool_schema_validator(schema)
    assert second is not first
    second.validate({"value": "original"})
    with pytest.raises(JsonSchemaValidationError):
        second.validate({"value": "changed"})
    assert schema["$defs"]["value"]["enum"] == ["original"]
    assert len(schema_checks) == 1


@pytest.mark.parametrize("schema,error", [
    ({"type": "unknown"}, SchemaError),
    ({"$ref": "#/$defs/missing"}, ValueError),
])
def test_schema_receipts_never_publish_failed_validation(
    schema_checks: list[object], schema: dict[str, object], error: type[Exception],
) -> None:
    for _ in range(2):
        with pytest.raises(error):
            model_tool_schema_validator(schema)
    assert len(schema_checks) == 2


def test_schema_receipts_evict_old_definitions_and_recheck_changed_references(
    schema_checks: list[object],
) -> None:
    for kind in ("string", "integer", "boolean", "boolean", "string"):
        model_tool_schema_validator({"type": kind})
    assert len(schema_checks) == 4
    schema = {"$defs": {"value": {"type": "string"}}, "$ref": "#/$defs/value"}
    model_tool_schema_validator(schema).validate("valid")
    schema["$ref"] = "https://offline.invalid/schema"
    for _ in range(2):
        with pytest.raises(ValueError, match="只支持本地引用"):
            model_tool_schema_validator(schema)
    assert len(schema_checks) == 7


@pytest.mark.parametrize("extra", ["forbid", "allow", "ignore"])
def test_local_model_keeps_defaults_conversions_and_extra_policy(extra) -> None:
    class LocalInput(BaseModel):
        model_config = ConfigDict(extra=extra)
        count: int
        label: str = "default"

    target = StructuredTool(name="local", description="本地模型", args_schema=LocalInput,
                            func=lambda **arguments: arguments)
    assert validate_model_tool_arguments(target, {"count": "2"}) == {"count": 2, "label": "default"}
    exported = export_model_tool_json_schema(target)
    if extra == "forbid":
        assert exported["additionalProperties"] is False
        with pytest.raises(ValidationError, match="extra_forbidden"):
            validate_model_tool_arguments(target, {"count": 2, "extra": 3})
    else:
        result = validate_model_tool_arguments(target, {"count": "2", "extra": 3})
        assert result == {"count": 2, "label": "default", **({"extra": 3} if extra == "allow" else {})}


def test_local_allow_does_not_grant_access_to_injected_arguments() -> None:
    class LocalInput(BaseModel):
        model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)
        value: str
        runtime: ToolRuntime

    @tool(args_schema=LocalInput)
    def local(value: str, runtime: ToolRuntime, **extra) -> str:
        """后端运行时不属于公开的可扩展字段。"""
        del runtime, extra
        return value

    assert validate_model_tool_arguments(local, {"value": "ok", "extra": 1}) == {"value": "ok", "extra": 1}
    with pytest.raises(ValueError, match="后端注入参数不得由模型提供"):
        validate_model_tool_arguments(local, {"value": "ok", "runtime": {"privilege": "forged"}})


@pytest.mark.parametrize("extra,error", [
    ({"properties": {"value": {"type": "unknown"}}}, SchemaError),
    ({"patternProperties": {"[": {"type": "integer"}}}, SchemaError),
    ({"$dynamicRef": "#/$defs/missing"}, ValueError),
    ({"$dynamicRef": "https://offline.invalid/schema"}, ValueError),
])
def test_generated_schema_validates_nested_keywords_and_local_refs(extra, error) -> None:
    class InvalidSchema(BaseModel):
        model_config = ConfigDict(json_schema_extra=extra)

    class CustomTool(StructuredTool):
        @property
        def tool_call_schema(self) -> type[BaseModel]:
            return InvalidSchema

    tool = CustomTool(name="invalid", description="动态工具", args_schema=InvalidSchema)
    with pytest.raises(error):
        export_model_tool_json_schema(tool)


def test_generated_schema_receipt_does_not_replace_dictionary_validation(schema_checks) -> None:
    class Input(BaseModel):
        query: str

    target = StructuredTool(name="query", description="查询", args_schema=Input)
    schema = export_model_tool_json_schema(target)
    assert not schema_checks
    model_tool_schema_validator(schema)
    assert schema_checks == [schema]


@pytest.mark.parametrize("extra", ["forbid", "ignore", "allow"])
def test_frozen_schema_matches_independent_langchain_declaration(extra) -> None:
    from app.domain.itemized.hashing import canonical_json_bytes

    class Input(BaseModel):
        model_config = ConfigDict(extra=extra, arbitrary_types_allowed=True)
        runtime: ToolRuntime
        count: int = Field(ge=1, description="次数")
        tags: list[str] = Field(default_factory=list)

    tool = StructuredTool(name="freeze", description="完整契约", args_schema=Input)
    reference = StructuredTool(name=tool.name, description=tool.description, args_schema=Input)
    expected = dict(reference.tool_call_schema.model_json_schema())
    if extra != "ignore":
        expected["additionalProperties"] = extra == "allow"
    schema, encoded = model_tool_schema.freeze_model_tool_schema(tool)
    assert encoded == canonical_json_bytes(expected)
    assert schema == expected
    assert "runtime" not in schema["properties"]
    schema["properties"]["count"].clear()
    assert export_model_tool_json_schema(tool) == expected


def test_freeze_does_not_construct_registry_without_references(monkeypatch: pytest.MonkeyPatch) -> None:
    class Input(BaseModel):
        value: str

    def forbidden_registry():
        pytest.fail("无引用声明导出时不需要构造注册表")

    monkeypatch.setattr(model_tool_schema, "Registry", forbidden_registry)
    target = StructuredTool(name="no_refs", description="普通字段", args_schema=Input)
    assert export_model_tool_json_schema(target)["properties"]["value"]["type"] == "string"
    target.args_schema = {"type": "object", "properties": {"value": {"type": "invalid"}}}
    with pytest.raises(SchemaError):
        export_model_tool_json_schema(target)


def test_frozen_dictionary_rechecks_nested_reference_and_isolates_bytes() -> None:
    from app.domain.itemized.hashing import canonical_json_bytes

    schema = {
        "type": "object", "$defs": {"名字": {"type": "string"}},
        "properties": {"v": {"anyOf": [{"$ref": "#/$defs/名字"}, {"type": "null"}]}},
    }
    target = StructuredTool(name="nested_refs", description="嵌套引用", args_schema=schema)
    public, encoded = model_tool_schema.freeze_model_tool_schema(target)
    assert encoded == canonical_json_bytes({**schema, "description": target.description})
    target.args_schema["properties"]["v"]["anyOf"][0]["$ref"] = "#/$defs/missing"
    with pytest.raises(ValueError, match="本地引用无法解析"):
        model_tool_schema.freeze_model_tool_schema(target)
    assert canonical_json_bytes(public) == encoded
