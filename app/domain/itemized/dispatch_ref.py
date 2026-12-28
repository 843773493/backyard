"""Saver 签发的不可变派发引用；不携带运行时模型或可变来源状态。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import InitVar, dataclass, field, fields, replace
from typing import cast
from uuid import UUID

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.epoch.prefix_epoch import EpochReason
from app.domain.itemized.hashing import freeze_item_value, sha256_jcs
from app.domain.itemized.history_pages import HistoryPages
from app.domain.itemized.identity.refs import ToolSetRef
from app.domain.itemized.serde.registry import parse_tool_set_ref

_PENDING_HASH = object()


@dataclass(frozen=True, slots=True)
class SealedContextDispatchRef:
    session_id: str
    thread_id: str
    execution_id: str
    turn_id: str | None
    checkpoint_ns: str
    attempt_key: str
    callback_model_call_id: str
    sealed_model_call_id: str
    assembly_id: str
    plan_hash: str | None
    request_hash: str | None
    provider_version: str
    projector_id: str
    projector_version: str
    target_format: str
    prefix_epoch: str
    epoch_reason: EpochReason
    prefix_hash: str
    prefix_byte_length: int
    frame_hashes: tuple[str, ...] | HistoryPages[str]
    tool_set_refs: tuple[ToolSetRef, ...]
    tool_policy_hash: str
    reference_hash: str

    def __getattribute__(self, name: str) -> object:
        value = object.__getattribute__(self, name)
        if name == "reference_hash" and value is _PENDING_HASH:
            # 进程内普通派发按 Saver 签发的同一对象核对。只有导出或独立复核才需要完整摘要。
            value = self._binding_hash()
            object.__setattr__(self, name, value)
        return value

    def _manifest(self, *, identities: bool) -> dict[str, object]:
        payload = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "reference_hash"}
        payload["tool_set_refs"] = [(ref.identity_ref() if identities else ref).to_dict() for ref in self.tool_set_refs]
        payload["frame_hashes"] = list(self.frame_hashes)
        return payload

    def binding_identity(self) -> dict[str, object]:
        """以已核验的工具清单身份绑定派发，供普通请求校验及诊断定位。"""
        payload = self._manifest(identities=True)
        if object.__getattribute__(self, "reference_hash") is _PENDING_HASH:
            object.__setattr__(self, "reference_hash", sha256_jcs(payload))
        payload["reference_hash"] = self.reference_hash
        return payload

    def to_dict(self) -> dict[str, object]:
        return {**self._manifest(identities=False), "reference_hash": self.reference_hash}

    @classmethod
    def from_dict(cls, value: object) -> SealedContextDispatchRef:
        if not isinstance(value, Mapping) or set(value) != {field.name for field in fields(cls)}:
            raise ValueError("sealed-assembly binding violation: dispatch reference manifest 非法")
        payload = dict(value)
        payload["tool_set_refs"] = tuple(parse_tool_set_ref(ref) for ref in payload["tool_set_refs"])
        payload["frame_hashes"] = tuple(payload["frame_hashes"])
        payload["epoch_reason"] = EpochReason(payload["epoch_reason"])
        reference = cls(**payload)
        if (reference.plan_hash is None) != (reference.request_hash is None):
            raise ValueError("sealed-assembly binding violation: 派发摘要不完整")
        if reference._binding_hash() != payload["reference_hash"]:
            raise ValueError("sealed-assembly binding violation: dispatch reference hash 不一致")
        return reference

    @classmethod
    def from_snapshot(
        cls, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str,
        attempt_key: str, callback_model_call_id: str,
    ) -> SealedContextDispatchRef:
        """从独立传入的快照签发或复核，重新验证实际内容。"""
        if snapshot.plan_hash is not None:
            snapshot.validate_hashes()
        return cls.from_validated_seal(
            snapshot, checkpoint_ns=checkpoint_ns, attempt_key=attempt_key,
            callback_model_call_id=callback_model_call_id,
        )

    @classmethod
    def from_validated_seal(
        cls, snapshot: ContextAssemblySnapshot, *, checkpoint_ns: str,
        attempt_key: str, callback_model_call_id: str,
    ) -> SealedContextDispatchRef:
        """仅投影本次已核验的封存结果，不重新编码整份请求。"""
        if attempt_key != snapshot.plan_id or not isinstance(checkpoint_ns, str):
            raise ValueError("sealed-assembly binding violation: attempt/namespace 非法")
        UUID(callback_model_call_id)
        binding = snapshot.seal_binding
        if binding is None or snapshot.model_call_id is None:
            raise ValueError("sealed-assembly binding violation: 缺少 prefix/model-call binding")
        prefix = binding.prefix
        reference = cls(
            session_id=snapshot.session_id, thread_id=snapshot.thread_id,
            execution_id=snapshot.execution_id, turn_id=snapshot.turn_id,
            checkpoint_ns=checkpoint_ns, attempt_key=attempt_key,
            callback_model_call_id=callback_model_call_id,
            sealed_model_call_id=snapshot.model_call_id, assembly_id=snapshot.assembly_id,
            plan_hash=snapshot.plan_hash, request_hash=snapshot.request_hash,
            provider_version=snapshot.provider_version, projector_id=snapshot.projector_id,
            projector_version=snapshot.projector_version, target_format=snapshot.target_format,
            prefix_epoch=prefix.state.epoch.token, epoch_reason=prefix.state.epoch.reason,
            prefix_hash=prefix.prefix_hash, prefix_byte_length=prefix.prefix_byte_length,
            frame_hashes=prefix.state.frame_hashes,
            tool_set_refs=snapshot.tool_set_refs,
            tool_policy_hash=prefix.state.tool_compatibility_key,
            reference_hash=cast(str, _PENDING_HASH),
        )
        if reference.request_hash is None:
            for ref in reference.tool_set_refs:
                ref.validate_manifest()
            return reference
        return replace(reference, reference_hash=reference._binding_hash())

    def _binding_hash(self) -> str:
        # 普通派发绑定工具清单已核验的内容摘要和归属。精确封存沿用原完整投影。
        for ref in self.tool_set_refs:
            ref.validate_manifest()
        return sha256_jcs(self._manifest(identities=self.request_hash is None))

    def validate_snapshot(self, snapshot: ContextAssemblySnapshot) -> None:
        expected = type(self).from_snapshot(
            snapshot, checkpoint_ns=self.checkpoint_ns, attempt_key=self.attempt_key,
            callback_model_call_id=self.callback_model_call_id,
        )
        if self != expected:
            raise ValueError("sealed-assembly binding violation: reference 与 sealed payload 不一致")


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class DispatchWire(Mapping[str, object]):
    """Saver 本次交付的只读投影。回调仅持有 reference，不能反向持有正文。"""

    body: Mapping[str, object]
    snapshot: ContextAssemblySnapshot
    checkpoint_ns: InitVar[str]
    callback_model_call_id: InitVar[str]
    reference: SealedContextDispatchRef = field(init=False)

    def __post_init__(self, checkpoint_ns: str, callback_model_call_id: str) -> None:
        # 每次构造都签发新对象，不能给已有引用另配一份正文。
        object.__setattr__(self, "body", freeze_item_value(self.body))
        object.__setattr__(self, "reference", SealedContextDispatchRef.from_validated_seal(
            self.snapshot, checkpoint_ns=checkpoint_ns, attempt_key=self.snapshot.plan_id,
            callback_model_call_id=callback_model_call_id,
        ))

    def __getitem__(self, key: str) -> object:
        return self.body[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.body)

    def __len__(self) -> int:
        return len(self.body)

    def __repr__(self) -> str:
        return repr(self.body)
