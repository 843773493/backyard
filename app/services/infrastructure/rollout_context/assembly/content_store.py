"""保存普通请求的采用清单、精确重放所需的正文和退役后仍有引用的历史证据。"""

from __future__ import annotations

import json
import lzma
import sqlite3
from struct import Struct
from typing import TYPE_CHECKING

import zstandard

from app.domain.itemized.enums import SelectionKind
from app.domain.itemized.epoch.prefix_epoch import (
    PendingPrefixEpochTransition,
)
from app.domain.itemized.hashing import canonical_json_bytes
from app.domain.itemized.identity.refs import ContextRef
from app.domain.itemized.records import CanonicalItemRecord
from app.domain.itemized.selection import ContextSelectionEntry
from app.domain.itemized.serde.epoch import (
    consumed_transition_from_dict,
    seal_binding_format_version,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    require_historical_scope,
)

if TYPE_CHECKING:
    from app.services.infrastructure.rollout_context.storage.service import (
        RolloutStorage,
    )

_HEADER = Struct(">4sI")
_ASSEMBLY = b"AC05"
_ADOPTION = b"AA01"
_REPLAY_FIELDS = ("request_hash_preimage", "tool_snapshot", "tool_set_refs", "seal_binding")
_LIST_FIELDS = ("selection", "refs", "contributions", "_definition_frames")
ASSEMBLY_HEADER_FIELDS = (
    "assembly_id", "session_id", "thread_id", "plan_id", "plan_hash", "request_hash",
    "model_call_id", "execution_id", "turn_id", "selection_policy", "active_view_id",
)
_ASSEMBLY_HEADER_KEYS = frozenset((*ASSEMBLY_HEADER_FIELDS, "format_version", "sealed"))
_RETIRED_FIELDS = frozenset({
    "selection", "refs", "contributions", "_lineage",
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
    if binding is not None:
        version = seal_binding_format_version(binding)
        manifest["_lineage"] = {
            **({"format_version": version} if version > 1 else {}),
            "previous_assembly_id": binding["previous_assembly_id"],
            "consumed_transition": binding["prefix"]["consumed_transition"],
        }
    manifest["_definition_frames"] = []
    if snapshot["request_hash"] is None:
        # 已选工具的完整定义随 selection 持久化，省略项只保留身份。
        manifest["_adopted"] = {"seal_binding": binding}
        return manifest
    replay = canonical_json_bytes({key: snapshot[key] for key in _REPLAY_FIELDS})
    manifest["_replay"] = lzma.compress(replay, preset=3)
    return manifest


def pack_snapshot_manifest(manifest: dict[str, object]) -> bytes:
    compact = {key: value for key, value in manifest.items() if key != "_replay"}
    encoded = canonical_json_bytes(compact)
    if "_adopted" in compact:
        if "_replay" in manifest:
            raise ValueError("source-mismatch: 普通采用不能附带精确正文")
        # 每次工具续跑都会在写锁内提交普通采用。单帧自带校验，禁止追加重放尾部。
        header = zstandard.ZstdCompressor(level=5, write_checksum=True).compress(encoded)
        return _HEADER.pack(_ADOPTION, len(header)) + header
    header = lzma.compress(encoded, preset=3)
    return _HEADER.pack(_ASSEMBLY, len(header)) + header + manifest.get("_replay", b"")


def _manifest_end(raw: bytes) -> int:
    if not isinstance(raw, bytes) or len(raw) < _HEADER.size:
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    format_id, size = _HEADER.unpack_from(raw)
    end = _HEADER.size + size
    if format_id not in (_ASSEMBLY, _ADOPTION) or not _HEADER.size < end <= len(raw):
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    if format_id == _ADOPTION and end != len(raw):
        raise ValueError("source-mismatch: 普通采用不能附带精确正文")
    return end


def without_snapshot_replay(raw: bytes) -> bytes:
    return raw[:_manifest_end(raw)]


def pack_retired_manifest(manifest: dict[str, object]) -> bytes:
    """退役清单复用原封存行的身份，继续保留引用和 lineage。"""
    return pack_snapshot_manifest({
        key: value for key, value in manifest.items()
        if key not in _ASSEMBLY_HEADER_KEYS and key not in {"_replay", "_definition_frames"}
    } | {"_definition_frames": []})


def read_snapshot_manifest(raw: bytes) -> dict[str, object]:
    end = _manifest_end(raw)
    adopted = raw.startswith(_ADOPTION)
    header = raw[_HEADER.size:end]
    try:
        if adopted and not zstandard.get_frame_parameters(header).has_checksum:
            raise ValueError("普通采用清单缺少帧校验和")
        compact = json.loads(
            zstandard.ZstdDecompressor().decompress(header, allow_extra_data=False)
            if adopted else lzma.decompress(header)
        )
    except (ValueError, lzma.LZMAError, zstandard.ZstdError) as error:
        raise ValueError("source-mismatch: assembly content manifest 压缩清单损坏") from error
    if (not isinstance(compact, dict) or "_replay" in compact
            or ("_adopted" in compact) != adopted
            or any(not isinstance(compact.get(key), list) for key in _LIST_FIELDS)):
        raise ValueError("source-mismatch: assembly content manifest 清单字段不一致")
    if end < len(raw):
        compact["_replay"] = raw[end:]
    return compact


def expand_adopted_selection(
    connection: sqlite3.Connection, manifest: dict[str, object], *, retiring: bool = False,
) -> None:
    """只读选集使用原索引，无需加载 JSONL 或重建消息。"""
    selection = manifest["selection"]
    count = manifest.pop("selection_count")
    if len(selection) < count:
        explicit = {entry["plan_ordinal"] for entry in selection}
        # 退役只需要仍有投递、附件或来源用途的例外项。普通范围本身没有独立回执。
        table = "context_assembly_explicit_selections" if retiring else "context_assembly_selections"
        for row in connection.execute(
            "SELECT s.plan_ordinal,s.ref_id,s.ref_thread_id,s.ref_item_sequence,s.source_revision,"
            "s.content_length,s.content_hash,s.visibility,s.protection,i.semantic_kind,i.payload_kind,i.status "
            f"FROM {table} s JOIN item_catalog i "
            "ON i.item_sequence=s.ref_item_sequence AND i.item_id=s.ref_id "
            "WHERE s.assembly_id=? AND s.ref_type='canonical_item' AND s.included=1",
            (manifest["assembly_id"],),
        ):
            ordinal, item_id, thread, sequence, revision, length, digest, visibility, protection, kind, payload, status = row
            if ordinal in explicit:
                continue
            ref = ContextRef(
                "canonical_item", item_id, kind, payload, status, digest, revision,
                session_id=manifest["session_id"], thread_id=thread, item_sequence=sequence,
                content_length=length, visibility=visibility, protection=protection,
            )
            selection.append(ContextSelectionEntry(
                assembly_id=manifest["assembly_id"], plan_ordinal=ordinal, ref=ref,
                selection_kind=SelectionKind.CANONICAL_HISTORY.value, source_revision=revision,
                content_length=length, content_hash=digest, visibility=visibility, protection=protection,
            ).to_dict())
        selection.sort(key=lambda entry: entry["plan_ordinal"])
    if retiring:
        selected = len(selection) + connection.execute(
            "SELECT COALESCE(SUM(member_count),0) + COALESCE((SELECT selected_count FROM context_range_roots "
            "WHERE seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=:assembly)),0) "
            "FROM context_assembly_ranges "
            "WHERE seal_sequence=(SELECT seal_sequence FROM context_assemblies WHERE assembly_id=:assembly)",
            {"assembly": manifest["assembly_id"]},
        ).fetchone()[0]
        if selected != count:
            raise ValueError("source-mismatch: 退役请求的范围与选择数量不一致")
    elif len(selection) != count or any(entry["plan_ordinal"] != pos for pos, entry in enumerate(selection)):
        raise ValueError("source-mismatch: 普通请求选择索引缺失")
    manifest["refs"] = [entry["ref"] for entry in selection if entry["ref"]["ref_type"] != "tool_set"]


def restore_adopted_frames(
    connection: sqlite3.Connection, snapshot: dict[str, object], storage: RolloutStorage, checkpoint_ns: str,
) -> dict[str, CanonicalItemRecord]:
    """仅为冷续聊按已采用的帧分组重建消息。原前缀摘要会在领域构造时复核。"""
    from app.services.mapping.itemized.prefix_frames import (
        project_canonical_prefix_frames,
    )

    if snapshot["selection_policy"] == "derived_request":
        return {}
    state = snapshot["seal_binding"]["prefix"]["state"]
    index = state["frames"]
    if (not isinstance(index, dict) or set(index) != {"format_version", "entries"}
            or type(index["format_version"]) is not int or index["format_version"] != 1
            or not isinstance(index["entries"], list)):
        raise ValueError("source-mismatch: 普通采用帧索引格式非法")
    selected = [ref["ref_id"] for ref in snapshot["refs"] if ref["ref_type"] == "canonical_item"]
    frames = []
    previous_end = 0
    for entry in index["entries"]:
        if isinstance(entry, dict) and set(entry) == {"start", "count"}:
            start, count = entry["start"], entry["count"]
            if (type(start) is not int or type(count) is not int or start < previous_end
                    or count < 1 or start + count > len(selected)):
                raise ValueError("source-mismatch: 普通采用帧范围非法")
            previous_end = start + count
            frames.extend([item_id] for item_id in selected[start:previous_end])
            continue
        if isinstance(entry, list):
            if not entry or not all(isinstance(item_id, str) for item_id in entry):
                raise ValueError("source-mismatch: 普通采用帧分组非法")
        else:
            refs = entry.get("item_refs") if isinstance(entry, dict) else None
            if (not isinstance(refs, list) or not refs or not isinstance(refs[0], dict)
                    or refs[0].get("ref_type") == "canonical_item"):
                raise ValueError("source-mismatch: 普通采用不能内嵌历史正文")
        frames.append(entry)
    state["frames"] = frames
    ids = tuple(dict.fromkeys(item_id for group in frames if isinstance(group, list) for item_id in group))
    if not ids:
        return {}
    if not set(selected).issuperset(ids):
        raise ValueError("source-mismatch: 历史帧引用未登记的 Item")
    owner = current_scope(connection)
    items = {item.item_id: item for item in storage.read_items(
        *owner, checkpoint_ns=checkpoint_ns, item_ids=ids, connection=connection, require_all=False,
    )}
    missing = tuple(item_id for item_id in ids if item_id not in items)
    if missing:
        items.update((key, item) for key, (item, _) in storage.read_shared_fork_items(*owner, missing).items())
    pos = 0
    while pos < len(frames):
        group = frames[pos]
        if not isinstance(group, list):
            pos += 1
            continue
        projected, _ = project_canonical_prefix_frames(
            tuple(items[item_id] for item_id in group), provider_profile=state["provider_profile"], start_ordinal=pos,
        )
        if not projected or frames[pos:pos + len(projected)] != [group] * len(projected):
            raise ValueError("source-mismatch: 采用的 Item 分组与历史投影不符")
        frames[pos:pos + len(projected)] = [frame.to_dict() for frame in projected]
        pos += len(projected)
    return {} if missing else items


def load_snapshot(connection: sqlite3.Connection, raw: bytes) -> dict[str, object]:
    return restore_snapshot(connection, read_snapshot_manifest(raw))


def restore_snapshot(connection: sqlite3.Connection, manifest: dict[str, object]) -> dict[str, object]:
    if "_adopted" in manifest:
        require_historical_scope(connection, manifest["session_id"], manifest["thread_id"])
        expand_adopted_selection(connection, manifest)
        adopted = manifest.pop("_adopted")
        if "_replay" in manifest or manifest["request_hash"] is not None or set(adopted) != {"seal_binding"}:
            raise ValueError("source-mismatch: 普通采用包含非法重放字段")
        manifest.pop("_lineage", None)
        manifest.pop("_definition_frames")
        tools = [entry["ref"] for entry in manifest["selection"]
                 if entry["included"] and entry["ref"]["ref_type"] == "tool_set"]
        if len(tools) != 1:
            raise ValueError("source-mismatch: 普通请求必须采用唯一工具集")
        return {**manifest, **adopted, "request_hash_preimage": None,
                "tool_set_refs": tools, "tool_snapshot": tools[0]["tools"]}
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
    manifest, retired = project_retired_snapshot(connection, manifest, evidence_ordinals=evidence_ordinals)
    if retired:
        connection.execute(
            "UPDATE context_assembly_selections SET detail_ref=NULL WHERE assembly_id=? "
            "AND plan_ordinal IN (SELECT value FROM json_each(?))",
            (manifest["assembly_id"], json.dumps(retired)),
        )
    return pack_retired_manifest(manifest)


def project_retired_snapshot(
    connection: sqlite3.Connection, manifest: dict[str, object], *, evidence_ordinals: frozenset[int],
) -> tuple[dict[str, object], list[int]]:
    """同一退役投影也供 Fork 在只读来源上生成。"""
    manifest = {key: value for key, value in manifest.items() if key in _RETIRED_FIELDS or key in _ASSEMBLY_HEADER_KEYS}
    manifest["refs"] = []
    contributions = {source["contribution_id"]: source for source in manifest["contributions"]}
    # 普通本地历史引用已由原 selection 索引绑定。只有仍需 typed 清单的投递、
    # 附件和历史跨 owner 依赖继续保存完整引用。
    indexed_items = frozenset(row[0] for row in connection.execute(
        "SELECT selected.plan_ordinal FROM context_assembly_explicit_selections selected "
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
    retained = {entry["contribution_id"] for entry in selection}
    manifest["selection"] = selection
    manifest["contributions"] = [source for key, source in contributions.items() if key in retained]
    return manifest, retired
