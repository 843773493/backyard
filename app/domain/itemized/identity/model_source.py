"""私有 reasoning 的完整来源事实；不记录秘密或密钥修订号。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields

MODEL_SOURCE_EXTENSION = "backyard.model-source"


@dataclass(frozen=True, slots=True)
class ModelSource:
    gateway_id: str
    workspace_id: str
    provider_id: str
    model_id: str
    protocol: str
    endpoint: str
    model: str
    authentication: str

    def to_dict(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in _SOURCE_FIELDS}

    def to_extensions(self) -> dict[str, object]:
        return {MODEL_SOURCE_EXTENSION: {
            "extension_version": "1", "protection": "public", "value": self.to_dict(),
        }}

    @staticmethod
    def validated_fields(value: object) -> dict[str, str] | None:
        """历史没有完整来源时保持未知，禁止用旧 Provider ID 补齐。"""
        if not isinstance(value, Mapping) or value.keys() != _SOURCE_KEYS:
            return None
        result = {}
        for name in _SOURCE_FIELDS:
            label = value[name]
            if not isinstance(label, str) or not label:
                return None
            result[name] = label
        return result

    @classmethod
    def from_dict(cls, value: object) -> ModelSource | None:
        source = cls.validated_fields(value)
        return cls(**source) if source is not None else None

    @classmethod
    def from_extensions(cls, extensions: Mapping[str, object]) -> ModelSource | None:
        envelope = extensions.get(MODEL_SOURCE_EXTENSION)
        if not isinstance(envelope, Mapping) or envelope.get("extension_version") != "1":
            return None
        return cls.from_dict(envelope.get("value"))


_SOURCE_FIELDS = tuple(field.name for field in fields(ModelSource))
_SOURCE_KEYS = frozenset(_SOURCE_FIELDS)
