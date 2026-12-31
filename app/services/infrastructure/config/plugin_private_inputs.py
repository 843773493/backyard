"""配置 owner 持有的插件私有输入；普通配置只保存精确不可变引用。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import deepcopy
from typing import TYPE_CHECKING, Protocol, cast

from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import ValidationError
from pydantic import JsonValue, Secret
from pydantic import ValidationError as ModelValidationError

from app.core.identifier import create_uuid_hex
from app.schemas.gateway.secrets import (
    CreateSecretRequest,
    ResolvedSecret,
    SecretBinding,
    SecretMetadataDTO,
    SecretUse,
)
from configs.plugin_parameters import PluginPrivateInputReference

if TYPE_CHECKING:
    from app.services.infrastructure.config_service import ConfigService

_ENV_REFERENCE = re.compile(r"^(?:\$\{([A-Za-z_][A-Za-z0-9_]*)\}|env:([A-Za-z_][A-Za-z0-9_]*))$")
_PRIVATE_ONE_OF_AMBIGUITY = "插件私有输入的 oneOf 分支不能唯一确定"
_PRIVATE_ONE_OF_MARKER = "private-input-oneOf-ambiguous"


def _environment_name(value: object) -> str | None:
    match = _ENV_REFERENCE.fullmatch(value) if isinstance(value, str) else None
    return (match[1] or match[2]) if match else None


def _is_reference(value: object) -> bool:
    return isinstance(value, Mapping) and value.get("kind") == "plugin_secret"


def private_input_references(value: object) -> tuple[PluginPrivateInputReference, ...]:
    """从来源或恢复快照中提取正式插件私有引用，不解析秘密正文。"""
    references: list[PluginPrivateInputReference] = []

    def visit(node: object) -> None:
        if isinstance(node, Mapping):
            if _is_reference(node):
                references.append(PluginPrivateInputReference.model_validate(dict(node)))
                return
            for child in node.values():
                visit(child)
        elif isinstance(node, (list, tuple)):
            for child in node:
                visit(child)

    visit(value)
    return tuple(references)


def check_private_input_source(document: object, source_key: str) -> None:
    if any(reference.source_key != source_key for reference in private_input_references(document)):
        raise ValueError("插件凭据引用不属于当前配置来源")


def plugin_secret_use(reference: PluginPrivateInputReference) -> SecretUse:
    """将配置引用转换为密钥库核验的精确用途。"""
    return SecretUse(id="sec_" + reference.version, binding=SecretBinding(
        purpose="plugin", target=reference.gateway_id, workspace_id=reference.workspace_id,
        layer=reference.source_key, package_id=reference.package_id, plugin_id=reference.plugin_id,
        parameter=reference.parameter_pointer, package_version=reference.package_version, version=reference.version,
    ))


class _PluginCredentials(Protocol):
    gateway_id: str

    def create(self, request: CreateSecretRequest) -> SecretMetadataDTO: ...
    def resolve(self, uses: list[SecretUse]) -> dict[str, ResolvedSecret]: ...
    def release_plugin_versions(self, uses: list[SecretUse]) -> list[str]: ...


def has_parameter_references(value: object) -> bool:
    """仅判断是否需要取得 schema；不据此认定字段是秘密或直接解引用。"""
    if _is_reference(value) or _environment_name(value):
        return True
    if isinstance(value, Mapping):
        return any(has_parameter_references(child) for child in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_parameter_references(child) for child in value)
    return False


def _secret_field(_validator, write_only, _value, _schema) -> Iterator[ValidationError]:
    if write_only:
        yield ValidationError("private-parameter")


def _secret_errors(errors: Iterator[ValidationError]) -> Iterator[ValidationError]:
    for error in errors:
        if error.validator == "writeOnly" or error.validator_value == _PRIVATE_ONE_OF_MARKER:
            yield error
        yield from _secret_errors(iter(error.context))


def requires_private_delivery(values: dict[str, JsonValue], schema: Mapping[str, object] | None) -> bool:
    errors = list(_secret_errors(_SecretFields(schema or {}).iter_errors(values)))
    if any(error.validator_value == _PRIVATE_ONE_OF_MARKER for error in errors):
        raise ValueError(_PRIVATE_ONE_OF_AMBIGUITY)
    return any(_is_reference(error.instance) or _environment_name(error.instance) for error in errors)


def _source_constraint(name: str, validate: Callable | None) -> Callable:
    def check(validator, constraint, instance, schema) -> Iterator[ValidationError]:
        if name == "writeOnly":
            if constraint and not (_is_reference(instance) or _environment_name(instance)):
                yield ValidationError("writeOnly 参数必须使用插件凭据引用")
        elif not (schema.get("writeOnly") and (_is_reference(instance) or _environment_name(instance))) and validate is not None:
            yield from validate(validator, constraint, instance, schema)
    return check


# 引用在来源中代替实际值，实际值仍由原版 JSON Schema 完整校验。
_SourceValidator = validators.extend(Draft202012Validator, {
    **{name: _source_constraint(name, validate) for name, validate in Draft202012Validator.VALIDATORS.items()},
    "writeOnly": _source_constraint("writeOnly", None),
})


def _secret_one_of(validator, choices, instance, _schema) -> Iterator[ValidationError]:
    source_validator = _SourceValidator(validator.schema, _resolver=validator._resolver)
    matching = [index for index, choice in enumerate(choices)
                if source_validator.evolve(schema=choice).is_valid(instance)]
    if len(matching) != 1:
        yield ValidationError(
            _PRIVATE_ONE_OF_AMBIGUITY,
            validator="oneOf",
            validator_value=_PRIVATE_ONE_OF_MARKER,
        )
        return
    yield from validator.descend(instance, choices[matching[0]], schema_path=matching[0])


_SecretFields = validators.extend(_SourceValidator, {
    "writeOnly": _secret_field,
    "oneOf": _secret_one_of,
})


def _private_errors(schema: Mapping[str, object] | None, values: dict[str, JsonValue]) -> list[ValidationError]:
    if schema is None:
        return []
    errors = list(_secret_errors(_SecretFields(schema).iter_errors(values)))
    if any(error.validator_value == _PRIVATE_ONE_OF_MARKER for error in errors):
        raise ValueError(_PRIVATE_ONE_OF_AMBIGUITY)
    return errors


def validate_plugin_parameters(schema: Mapping[str, object] | None, source: dict[str, JsonValue],
                               resolved: dict[str, JsonValue] | None = None) -> None:
    if schema is None:
        if source:
            raise ValueError("插件未声明参数")
        return
    checks = [(_SourceValidator(schema), source)]
    if resolved is not None:
        checks.append((Draft202012Validator(schema), resolved))
    for validator, value in checks:
        error = next(validator.iter_errors(value), None)
        if error is not None:
            # 不复制 jsonschema 的 message/instance/schema，避免错误链携带秘密正文。
            raise ValueError(f"插件参数不符合 schema: constraint={error.validator}")


def validate_private_input(schema: Mapping[str, object] | None, source: dict[str, JsonValue],
                           pointer: str, value: JsonValue) -> None:
    """沿 JSON Schema 自身的遍历定位 writeOnly，复用其 $ref／组合／数组规则。"""
    if schema is None:
        raise ValueError("插件未声明参数 schema")
    parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:]]
    candidate = deepcopy(source)
    current: JsonValue = candidate
    location: list[str | int] = []
    for index, part in enumerate(parts):
        if isinstance(current, dict):
            location.append(part)
            if index == len(parts) - 1:
                current[part] = {"kind": "plugin_secret"}
            else:
                current = current.setdefault(part, {})
        elif isinstance(current, list) and re.fullmatch(r"0|[1-9][0-9]*", part) and int(part) < len(current):
            location.append(int(part))
            if index == len(parts) - 1:
                current[int(part)] = {"kind": "plugin_secret"}
            else:
                current = current[int(part)]
        else:
            raise ValueError("插件私有参数位置不是可写的对象字段或已有数组项")
    declared = [error for error in _private_errors(schema, candidate) if list(error.absolute_path) == location]
    if not declared:
        raise ValueError("参数位置不是此包版本声明的 writeOnly 字段")
    for field in declared:
        error = next(Draft202012Validator(schema).evolve(schema=field.schema).iter_errors(value), None)
        if error is not None:
            raise ValueError(f"插件私有输入不符合 schema: constraint={error.validator}")


class PluginPrivateInputStore:
    def __init__(self, *, vault: _PluginCredentials, workspace_id: str | None) -> None:
        self.vault = vault
        self.gateway_id, self.workspace_id = vault.gateway_id, workspace_id

    @classmethod
    def workspace(cls, service: ConfigService, *, gateway_id: str, workspace_id: str) -> PluginPrivateInputStore:
        from app.services.infrastructure.gateway_secrets.client import (
            WorkspacePluginSecrets,
        )

        return cls(vault=WorkspacePluginSecrets(service.gateway_requests, gateway_id),
                   workspace_id=workspace_id)

    def write(self, *, package_id: str, plugin_id: str, parameter_pointer: str, source_key: str,
              package_version: str, value: Secret[JsonValue]) -> PluginPrivateInputReference:
        reference = PluginPrivateInputReference(gateway_id=self.gateway_id, workspace_id=self.workspace_id,
            package_id=package_id, plugin_id=plugin_id, parameter_pointer=parameter_pointer, version=create_uuid_hex(),
            source_key=source_key, package_version=package_version)
        use = plugin_secret_use(reference)
        self.vault.create(CreateSecretRequest(id=use.id, purpose="plugin", bindings=(use.binding,),
            name=f"Plugin {plugin_id[:80]} {reference.version[:12]}",
            value=json.dumps(value.get_secret_value(), ensure_ascii=False, allow_nan=False)))
        return reference

    def remove_unreferenced(self, *, candidates: Iterable[PluginPrivateInputReference],
                            retained: Iterable[PluginPrivateInputReference]) -> tuple[str, ...]:
        """只回收当前 owner 明确释放且不被来源、活动或待应用快照引用的版本。"""
        owner = self.gateway_id, self.workspace_id
        keep = {ref.version for ref in retained if (ref.gateway_id, ref.workspace_id) == owner}
        uses = [plugin_secret_use(ref) for ref in candidates
                if (ref.gateway_id, ref.workspace_id) == owner and ref.version not in keep]
        return tuple(key.removeprefix("sec_") for key in self.vault.release_plugin_versions(uses)) if uses else ()

    def resolve(self, values: dict[str, JsonValue], *, package_id: str, plugin_id: str, package_version: str,
                schema: Mapping[str, object] | None) -> dict[str, JsonValue]:
        secret_paths = {tuple(map(str, error.absolute_path))
                        for error in _private_errors(schema, values)}
        def visit(value: JsonValue, pointer: str) -> JsonValue:
            name = _environment_name(value)
            parts = tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:])
            if name is not None and parts in secret_paths:
                if name not in os.environ:
                    raise ValueError(f"插件私有参数的目标环境变量未配置: {name}")
                return os.environ[name]
            if _is_reference(value) and parts in secret_paths:
                try:
                    reference = PluginPrivateInputReference.model_validate(value)
                except ModelValidationError:
                    raise ValueError("插件私有引用结构无效") from None
                if (reference.gateway_id, reference.workspace_id, reference.package_id,
                    reference.plugin_id, reference.parameter_pointer, reference.package_version) != (
                        self.gateway_id, self.workspace_id, package_id, plugin_id, pointer, package_version):
                    raise ValueError("插件私有引用不属于当前目标、插件或参数位置")
                use = plugin_secret_use(reference)
                try:
                    resolved = self.vault.resolve([use])[use.id]
                except KeyError:
                    raise ValueError(f"插件私有输入版本不存在: {reference.version}") from None
                except PermissionError:
                    raise ValueError("插件凭据与精确目标或不可变版本不一致") from None
                return cast(JsonValue, json.loads(resolved.value.get_secret_value()))
            if isinstance(value, dict):
                return {key: visit(child, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
                        for key, child in value.items()}
            if isinstance(value, list):
                return [visit(child, pointer + f"/{index}") for index, child in enumerate(value)]
            return value
        return cast(dict[str, JsonValue], visit(values, ""))
