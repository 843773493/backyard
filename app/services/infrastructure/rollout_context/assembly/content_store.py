"""保存最近请求的精确正文，以及历史仍消费的封存清单。"""

from __future__ import annotations

import json
import lzma
import sqlite3
from collections.abc import Iterator
from struct import Struct

from app.domain.itemized.epoch.prefix_epoch import (
    PendingPrefixEpochTransition,
    ProviderProfileItemFrame,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.serde.epoch import (
    consumed_transition_from_dict,
    provider_frame_from_dict,
    seal_binding_format_version,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.tool_definitions import (
    TOOL_DEFINITION_SOURCE_KIND,
    is_tool_definition_source,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    require_historical_scope,
)

_HEADER = Struct(">4sI")
_FORMAT = b"AC05"
_REPLAY_FIELDS = ("request_hash_preimage", "tool_snapshot", "tool_set_refs", "seal_binding")
_LIST_FIELDS = ("selection", "refs", "contributions", "_definition_frames")
ASSEMBLY_HEADER_FIELDS = (
    "assembly_id", "session_id", "thread_id", "plan_id", "plan_hash", "request_hash",
    "model_call_id", "execution_id", "turn_id", "selection_policy", "active_view_id",
)
_ASSEMBLY_HEADER_KEYS = frozenset((*ASSEMBLY_HEADER_FIELDS, "format_version", "sealed"))
_RETIRED_FIELDS = frozenset({
    "selection", "refs", "contributions", "_lineage", "_definition_frames",
    "retired_result_dispatch",
})


def store_snapshot(connection: sqlite3.Connection, snapshot: dict[str, object]) -> bytes:
    """冻结已提交给 seal 的请求字节。读取历史清单时无需解压精确正文。"""
    if not connection.in_transaction:
        raise RuntimeError("assembly content 写入必须位于封存事务内")
    require_historical_scope(connection, snapshot["session_id"], snapshot["thread_id"])
    return pack_snapshot_manifest(snapshot_manifest(snapshot))


def snapshot_manifest(snapshot: dict[str, object]) -> dict[str, object]:
    """分开封存清单与精确请求；格式迁移也沿用同一份业务字段。"""
    manifest = {key: value for key, value in snapshot.items() if key not in _REPLAY_FIELDS}
    binding = snapshot["seal_binding"]
    frames = []
    if binding is not None:
        version = seal_binding_format_version(binding)
        if any(source["source_kind"] == TOOL_DEFINITION_SOURCE_KIND for source in snapshot["contributions"]):
            frames = [
                frame for frame in binding["prefix"]["state"]["frames"]
                if any(is_tool_definition_source(ref.get("source_identity"))
                       for ref in (frame["item_refs"] if version >= 4 else (frame["item_ref"],)))
            ]
        manifest["_lineage"] = {
            **({"format_version": version} if version > 1 else {}),
            "previous_assembly_id": binding["previous_assembly_id"],
            "consumed_transition": binding["prefix"]["consumed_transition"],
        }
    manifest["_definition_frames"] = frames
    replay = canonical_json_bytes({key: snapshot[key] for key in _REPLAY_FIELDS})
    manifest["_replay"] = lzma.compress(replay, preset=3)
    return manifest


def pack_snapshot_manifest(manifest: dict[str, object]) -> bytes:
    compact = {key: value for key, value in manifest.items() if key != "_replay"}
    header = lzma.compress(canonical_json_bytes(compact), preset=3)
    return _HEADER.pack(_FORMAT, len(header)) + header + manifest.get("_replay", b"")


def _manifest_end(raw: bytes) -> int:
    if not isinstance(raw, bytes) or len(raw) < _HEADER.size:
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    format_id, size = _HEADER.unpack_from(raw)
    end = _HEADER.size + size
    if format_id != _FORMAT or not _HEADER.size < end <= len(raw):
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    return end


def without_snapshot_replay(raw: bytes) -> bytes:
    return raw[:_manifest_end(raw)]


def pack_retired_manifest(manifest: dict[str, object]) -> bytes:
    """退役清单复用原封存行的身份，继续保留引用和 lineage。"""
    return pack_snapshot_manifest({
        key: value for key, value in manifest.items()
        if key not in _ASSEMBLY_HEADER_KEYS and key != "_replay"
    })


def read_snapshot_manifest(raw: bytes) -> dict[str, object]:
    end = _manifest_end(raw)
    try:
        compact = json.loads(lzma.decompress(raw[_HEADER.size:end]))
    except (ValueError, lzma.LZMAError) as error:
        raise ValueError("source-mismatch: assembly content manifest 压缩清单损坏") from error
    if (not isinstance(compact, dict) or "_replay" in compact
            or any(not isinstance(compact.get(key), list) for key in _LIST_FIELDS)):
        raise ValueError("source-mismatch: assembly content manifest 清单字段不一致")
    if end < len(raw):
        compact["_replay"] = raw[end:]
    return compact


def load_snapshot(connection: sqlite3.Connection, raw: bytes) -> dict[str, object]:
    return restore_snapshot(connection, read_snapshot_manifest(raw))


def restore_snapshot(connection: sqlite3.Connection, manifest: dict[str, object]) -> dict[str, object]:
    if "_replay" not in manifest:
        raise KeyError("context-request-expired")
    require_historical_scope(connection, manifest["session_id"], manifest["thread_id"])
    try:
        replay = json.loads(lzma.decompress(manifest.pop("_replay")))
    except (TypeError, ValueError, lzma.LZMAError) as error:
        raise ValueError("source-mismatch: assembly content 精确正文损坏") from error
    manifest.pop("_lineage", None)
    manifest.pop("_definition_frames")
    if not isinstance(replay, dict) or set(replay) != set(_REPLAY_FIELDS) or set(replay) & manifest.keys():
        raise ValueError("source-mismatch: assembly content 精确正文字段不一致")
    return {**manifest, **replay}


def read_snapshot_tool_definition_frames(manifest: dict[str, object]) -> Iterator[ProviderProfileItemFrame]:
    if "_lineage" in manifest:
        version = seal_binding_format_version(manifest["_lineage"])
        for frame in manifest["_definition_frames"]:
            yield provider_frame_from_dict(frame, version)


def read_snapshot_seal_lineage(
    manifest: dict[str, object],
) -> tuple[str | None, PendingPrefixEpochTransition | None]:
    lineage = manifest.get("_lineage")
    if lineage is None:
        return None, None
    previous = lineage["previous_assembly_id"]
    if previous is not None and (not isinstance(previous, str) or not previous or previous == manifest["assembly_id"]):
        raise ValueError("source-mismatch: fork seal predecessor 非法")
    return previous, consumed_transition_from_dict(lineage["consumed_transition"], seal_binding_format_version(lineage))


def retire_snapshot(
    connection: sqlite3.Connection, manifest: dict[str, object], *, evidence_ordinals: frozenset[int],
) -> bytes:
    """移除精确正文与未再被消费的来源，保留 Fork 和投递使用的证据。"""
    manifest = {key: value for key, value in manifest.items() if key in _RETIRED_FIELDS or key in _ASSEMBLY_HEADER_KEYS}
    manifest["refs"] = []
    contributions = {source["contribution_id"]: source for source in manifest["contributions"]}
    # 普通本地历史引用已由原 selection 索引绑定。只有仍需 typed 清单的投递、
    # 附件和历史跨 owner 依赖继续保存完整引用。
    indexed_items = frozenset(row[0] for row in connection.execute(
        "SELECT selected.plan_ordinal FROM context_assembly_selections selected "
        "CROSS JOIN item_catalog item ON item.item_sequence=selected.ref_item_sequence "
        "WHERE selected.assembly_id=? AND selected.ref_type='canonical_item' AND selected.included=1 "
        "AND item.semantic_kind NOT IN ('runtime_notice','task_input') "
        "AND NOT EXISTS (SELECT 1 FROM item_resource_references resource "
        "WHERE resource.item_id=item.item_id AND resource.resource_kind='attachment')",
        (manifest["assembly_id"],),
    ))
    selection, retired = [], []
    for entry in manifest["selection"]:
        ordinal = entry["plan_ordinal"]
        if ordinal not in evidence_ordinals:
            continue
        ref = entry["ref"]
        if (ordinal in indexed_items and entry["contribution_id"] is None and entry["detail_ref"] is None
                and (ref["session_id"], ref["thread_id"]) == (manifest["session_id"], manifest["thread_id"])):
            continue
        source = contributions.get(entry["contribution_id"])
        if (ref["ref_type"] == "request_only" and source is not None
                and not (source["source_binding"] or {}).get("summary_result_ref")):
            retired.append(ordinal)
        else:
            selection.append(entry)
    if retired:
        connection.execute(
            "UPDATE context_assembly_selections SET detail_ref=NULL WHERE assembly_id=? "
            "AND plan_ordinal IN (SELECT value FROM json_each(?))",
            (manifest["assembly_id"], json.dumps(retired)),
        )
    retained = {entry["contribution_id"] for entry in selection}
    manifest["selection"] = selection
    manifest["contributions"] = [source for key, source in contributions.items() if key in retained]
    return pack_retired_manifest(manifest)
