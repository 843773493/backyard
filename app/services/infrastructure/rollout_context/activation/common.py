"""activation catalog 的行编码、错误码与受保护 lineage manifest 投影（9.2）。

writer（``resource_activation_store``）与 reader（``resource_activation_reads``）
共享同一份列序、typed detail key 编码与 lineage manifest digest 语义。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Final, NamedTuple, Protocol

from app.domain.itemized.errors import CodeCarryingError
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.identity.detail_ref import DetailRef
from app.domain.itemized.resource_activation import (
    ResourceActivationContractError,
    ResourceActivationSnapshotRef,
    ResourceMemberBinding,
    ResourceProvenanceRef,
    SourceLineageRef,
)
from app.services.infrastructure.rollout_context.assembly.detail_identity import (
    detail_ref_from_key,
    detail_ref_key,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    strict_non_negative_int,
    strict_text,
)

SCHEMA_UNAVAILABLE_CODE: Final = "resource-activation-schema-unavailable"
LINEAGE_MANIFEST_SCHEMA: Final = "resource-activation-lineage-manifest:v2"

# activation storage 的错误码：只在此定义一次，store/reads 统一引用，
# 杜绝同一 code 在多个文件里裸写导致的漂移。
SCHEMA_INVALID_CODE: Final = "resource-activation-schema-invalid"
SCHEMA_CONFLICT_CODE: Final = "resource-activation-schema-conflict"
SNAPSHOT_CONFLICT_CODE: Final = "resource-activation-snapshot-conflict"
HASH_MISMATCH_CODE: Final = "resource-activation-hash-mismatch"
LINEAGE_INVALID_CODE: Final = "resource-activation-lineage-invalid"
LINEAGE_BODY_UNAVAILABLE_CODE: Final = "resource-activation-lineage-unavailable"

SNAPSHOT_COLUMNS: Final = (
    "session_id",
    "thread_id",
    "activation_snapshot_id",
    "snapshot_kind",
    "parent_execution_snapshot_id",
    "activation_policy_revision",
    "activation_policy_hash",
    "activation_policy_json",
    "registry_generation",
    "execution_id",
    "turn_id",
    "model_call_id",
    "captured_at",
    "bindings_hash",
    "activation_provenance_hash",
    "binding_count",
    "lineage_manifest_digest",
    "lineage_detail_ref",
    "created_at",
)

SNAPSHOT_FACT_COLUMNS: Final = (
    "activation_policy_revision", "activation_policy_hash", "activation_policy_json", "registry_generation",
    "bindings_hash", "activation_provenance_hash", "binding_count", "lineage_manifest_digest",
)

BINDING_COLUMNS: Final = (
    "session_id",
    "thread_id",
    "activation_snapshot_id",
    "activation_ordinal",
    "resource_id",
    "display_uri",
    "resource_kind",
    "owner_scope",
    "facet",
    "revision",
    "availability",
    "content_length",
    "content_hash",
    "effective_boundary",
    "captured_registry_generation",
    "source_lineage_digest",
    "snapshot_ref",
    "detail_ref",
)

ASSEMBLY_BINDING_COLUMNS: Final = (
    "assembly_id",
    "session_id",
    "thread_id",
    "activation_snapshot_id",
)


class ResourceActivationStoreError(CodeCarryingError, RuntimeError):
    """activation storage 的显式失败；``code`` 是闭合错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)


class ResourceActivationLineageBodyStore(Protocol):
    """受保护 lineage body store：catalog 只保存 ref/digest，正文在此。"""

    def write_lineage_manifest(
        self,
        *,
        owner_session_id: str,
        owner_thread_id: str,
        activation_snapshot_id: str,
        checkpoint_ns: str,
        manifest: Mapping[str, object],
    ) -> DetailRef: ...

    def read_indexed_lineage(
        self,
        *,
        detail_ref: DetailRef,
        checkpoint_ns: str,
        storage_owner: tuple[str, str],
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[LineageIndex, str]: ...


def _optional_detail_ref_from_key(value: object, *, field: str) -> DetailRef | None:
    return None if value is None else _detail_ref_from_key(value, field=field)


def _detail_ref_key(ref: DetailRef, *, field: str) -> str:
    """复用 assembly 的唯一 typed detail key 编码；不接受裸 ID 或路径。"""

    if not isinstance(ref, DetailRef):
        raise ResourceActivationStoreError(
            SCHEMA_INVALID_CODE, f"{field} 必须是 typed DetailRef"
        )
    return detail_ref_key(ref)


def _detail_ref_from_key(value: object, *, field: str) -> DetailRef:
    return detail_ref_from_key(strict_text(value, field=field))


def lineage_manifest(snapshot: ResourceActivationSnapshotRef) -> dict[str, object]:
    """来源 manifest 的受保护投影：source 向量、derivation 版本与 digest。"""
    return _lineages(snapshot.bindings)


def _lineages(bindings: tuple[ResourceProvenanceRef, ...]) -> dict[str, object]:
    return {
        "schema": LINEAGE_MANIFEST_SCHEMA,
        "lineages": [
            {
                "resource_id": binding.resource_id,
                "activation_ordinal": binding.activation_ordinal,
                "source_lineage_ref": binding.source_lineage_ref.to_dict(),
                "source_lineage_digest": binding.source_lineage_digest,
                "members": [member.to_dict() for member in binding.members],
            }
            for binding in bindings
        ],
    }


def lineage_manifest_digest(snapshot: ResourceActivationSnapshotRef) -> str:
    """由内存 snapshot 确定性导出 lineage manifest digest。"""

    return _lineage_digest(snapshot.bindings)


@lru_cache(maxsize=4)
def _lineage_digest(bindings: tuple[ResourceProvenanceRef, ...]) -> str:
    # 仅复用完全一致的不可变绑定摘要。不保留正文、执行快照或当前授权。
    return sha256_jcs(_lineages(bindings))


class LineageEntry(NamedTuple):
    ordinal: int
    source: SourceLineageRef
    members: tuple[ResourceMemberBinding, ...]


@dataclass(slots=True)
class LineageIndex:
    """同一已校验正文的成员只解码一次，每次仍比对 catalog 的 ordinal 和摘要。"""

    entries: dict[str, Mapping[str, object]]
    _decoded: dict[str, LineageEntry] = field(default_factory=dict, init=False)

    def require_binding(self, *, resource_id: str, ordinal: int, digest: str) -> LineageEntry:
        raw = self.entries.get(resource_id)
        if raw is None:
            raise ResourceActivationStoreError(
                LINEAGE_INVALID_CODE, f"binding 缺失受保护 lineage manifest: {resource_id}",
            )
        entry = self._decoded.get(resource_id)
        source_ordinal = (
            strict_non_negative_int(raw.get("activation_ordinal"), field="lineage.activation_ordinal")
            if entry is None else entry.ordinal
        )
        if source_ordinal != ordinal:
            raise ResourceActivationStoreError(
                LINEAGE_INVALID_CODE, f"lineage ordinal 与 binding 不一致: {resource_id}",
            )
        source = SourceLineageRef.from_dict(raw.get("source_lineage_ref")) if entry is None else entry.source
        if raw.get("source_lineage_digest") != source.digest:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE, f"lineage digest 与 lineage ref 不一致: {resource_id}",
            )
        if digest != source.digest:
            raise ResourceActivationStoreError(
                HASH_MISMATCH_CODE, f"lineage digest 与 binding 列不一致: {resource_id}",
            )
        if entry is None:
            entry = LineageEntry(source_ordinal, source, _decode_member_bindings(raw["members"]))
            self._decoded[resource_id] = entry
        return entry


ReadIndexedLineage = Callable[[DetailRef], tuple[LineageIndex, str]]


def index_lineage_manifest(
    manifest: Mapping[str, object], digest: str,
) -> tuple[LineageIndex, str]:
    if not isinstance(manifest, Mapping) or manifest.get("schema") != (
        LINEAGE_MANIFEST_SCHEMA
    ):
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE,
            "受保护 lineage manifest schema 不匹配",
        )
    if set(manifest) != {"schema", "lineages"}:
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE, "受保护 lineage manifest 字段闭集不匹配"
        )
    entries = manifest.get("lineages")
    if not isinstance(entries, list):
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE,
            "受保护 lineage manifest 缺少 lineages",
        )
    result: dict[str, Mapping[str, object]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ResourceActivationStoreError(
                LINEAGE_INVALID_CODE, "lineage entry 必须是对象"
            )
        if set(entry) != {
            "resource_id", "activation_ordinal", "source_lineage_ref",
            "source_lineage_digest", "members",
        }:
            raise ResourceActivationStoreError(
                LINEAGE_INVALID_CODE, "受保护 lineage entry 字段闭集不匹配"
            )
        resource_id = strict_text(
            entry.get("resource_id"), field="lineage.resource_id"
        )
        if resource_id in result:
            raise ResourceActivationStoreError(
                LINEAGE_INVALID_CODE,
                f"lineage manifest 重复 resource_id: {resource_id}",
            )
        result[resource_id] = entry
    return LineageIndex(result), digest


def _decode_member_bindings(raw: object) -> tuple[ResourceMemberBinding, ...]:
    """成员只从已认证的 protected manifest 恢复，不建立第二 catalog 集合。"""

    if not isinstance(raw, list):
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE, "受保护 manifest members 必须是数组",
        )
    try:
        members = tuple(ResourceMemberBinding.from_dict(member) for member in raw)
    except ResourceActivationContractError as error:
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE, f"受保护 manifest 成员事实无效: {error}",
        ) from error
    identities = tuple(member.member_id for member in members)
    if identities != tuple(sorted(set(identities))):
        raise ResourceActivationStoreError(
            LINEAGE_INVALID_CODE, "受保护 manifest members 必须按唯一 member_id 排序",
        )
    return members
