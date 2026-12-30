"""tool_result 的调用身份与 request/attempt 载体正文比较。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import replace

from app.domain.itemized.identity.item_projection import (
    ItemProjectionManifest,
)
from app.domain.itemized.identity.tool_call_identity import provider_tool_call_id
from app.domain.itemized.records import CanonicalItemRecord


def _strict_db_text(value: object, *, field: str) -> str:
    """读取 SQLite 文本列，不把损坏值强转成可比较的字符串。"""
    if not isinstance(value, str):
        raise TypeError(f"{field} 必须是字符串")
    return value


def _strict_db_optional_text(value: object, *, field: str) -> str | None:
    if value is None:
        return None
    return _strict_db_text(value, field=field)


def _comparable_tool_result_payload(
    item: CanonicalItemRecord,
) -> object:
    """提取工具结果正文，排除每个 producer 独有的生命周期 ID。"""

    value = item.payload
    if not isinstance(value, Mapping):
        return value
    # on_tool_end 与下一次 model call 的 ToolMessage 可能分别生成 canonical
    # result。result_id、tool invocation/attempt ID 是 producer 生命周期身份，
    # 不是用户可见结果正文；同一 tool_call_id 的这些字段不同不应制造冲突。
    comparable = {
        key: item
        for key, item in value.items()
        if key not in {"result_id", "tool_invocation_id", "tool_attempt_id", "tool_execution", "tool_ui"}
    }
    tool_call_id = comparable.get("tool_call_id")
    if isinstance(tool_call_id, str) and tool_call_id:
        comparable["tool_call_id"] = provider_tool_call_id(
            item.projection_identity, tool_call_id
        )
    return comparable


def read_tool_result_summaries(
    connection: sqlite3.Connection, view_id: str, item_ids: Sequence[str], *,
    snapshot_upper: int | None = None, context_cutoff: int | None = None,
    commit_cutoff: int | None = None,
) -> dict[str, ItemProjectionManifest]:
    """调用和结果均按同 view 的精确身份合并可见回执，保留选中载体的原始身份。"""
    if not item_ids:
        return {}
    rows = connection.execute(
        "WITH requested AS MATERIALIZED (SELECT item.item_id,item.semantic_kind,item.execution_id,item.tool_call_id,"
        "item.projection_manifest_json,"
        "json_extract(item.projection_manifest_json,'$.projection_identity.model_call_id') model_call_id,"
        "membership.source_kind FROM json_each(:item_ids) requested "
        "CROSS JOIN item_catalog item ON item.item_id=requested.value "
        "CROSS JOIN context_view_items membership ON membership.item_id=item.item_id "
        "AND membership.view_id=:view_id AND membership.visible=1 "
        "WHERE item.semantic_kind IN ('tool_call','tool_result') "
        "AND (:snapshot_upper IS NULL OR membership.logical_item_ordinal<=:snapshot_upper) "
        "AND (:context_cutoff IS NULL OR membership.context_selected=1 AND membership.context_ordinal<=:context_cutoff "
        "AND item.commit_id<=:commit_cutoff)), calls AS ("
        "SELECT *,CASE WHEN substr(tool_call_id,1,length(model_call_id)+11)=model_call_id||':tool-call:' "
        "THEN substr(tool_call_id,length(model_call_id)+12) ELSE tool_call_id END raw_id "
        "FROM requested WHERE model_call_id IS NOT NULL) "
        "SELECT item_id,projection_manifest_json FROM requested WHERE semantic_kind='tool_result' "
        "UNION ALL SELECT calls.item_id,result.projection_manifest_json "
        "FROM calls CROSS JOIN item_catalog result INDEXED BY item_catalog_model_tool_index ON result.tool_call_id IN "
        "(calls.raw_id,calls.model_call_id||':tool-call:'||calls.raw_id) "
        "AND result.item_id!=calls.item_id AND result.execution_id=calls.execution_id AND result.semantic_kind='tool_result' "
        "AND json_extract(result.projection_manifest_json,'$.projection_identity.model_call_id')=calls.model_call_id "
        "CROSS JOIN context_view_items membership ON membership.item_id=result.item_id AND membership.view_id=:view_id "
        "AND membership.visible=1 AND membership.source_kind=calls.source_kind "
        "WHERE (:snapshot_upper IS NULL OR membership.logical_item_ordinal<=:snapshot_upper) "
        "AND (:context_cutoff IS NULL OR membership.context_selected=1 AND membership.context_ordinal<=:context_cutoff "
        "AND result.commit_id<=:commit_cutoff)",
        {"view_id": view_id, "item_ids": json.dumps(tuple(item_ids)), "snapshot_upper": snapshot_upper,
         "context_cutoff": context_cutoff, "commit_cutoff": commit_cutoff},
    )
    result: dict[str, ItemProjectionManifest] = {}
    for item_id, value in rows:
        manifest = ItemProjectionManifest.from_dict(json.loads(value))
        previous = result.get(item_id)
        if previous is None:
            result[item_id] = manifest
            continue
        # request／runtime 是同一结果的合法载体，分别保留内容身份；
        # 调用摘要只合并两者已有的安全事实，不按载体落盘先后丢失执行证据。
        for field in ("tool_outcome", "tool_execution", "tool_ui"):
            known, incoming = getattr(previous, field), getattr(manifest, field)
            if known is not None and incoming is not None and known != incoming:
                raise RuntimeError(f"同一工具调用的结果载体{field}冲突: {item_id}")
        result[item_id] = replace(
            previous, tool_outcome=previous.tool_outcome or manifest.tool_outcome,
            tool_ui=previous.tool_ui or manifest.tool_ui,
            tool_execution=previous.tool_execution or manifest.tool_execution,
        )
    return result


def _same_tool_result_payload(first: CanonicalItemRecord, second: CanonicalItemRecord) -> bool:
    left, right = _comparable_tool_result_payload(first), _comparable_tool_result_payload(second)
    if not isinstance(left, dict) or not isinstance(right, dict):
        return left == right
    # 信封与实际目标工具保留各自名称；只在同一调用的两个载体间比较正文。
    if "invoke_extension_tool" in {left.get("name"), right.get("name")}:
        left.pop("name", None)
        right.pop("name", None)
    # 编排明细只随真实 attempt 提交。普通正文、媒体和同类载体仍须逐一相符。
    if {first.producer_ref["producer_kind"], second.producer_ref["producer_kind"]} == {"tool", "provider"}:
        actual = left if first.producer_ref["producer_kind"] == "tool" else right
        artifact = actual.get("artifact")
        if actual.get("name") == "run_code" and isinstance(artifact, Mapping) and "calls" in artifact:
            remaining = {key: value for key, value in artifact.items() if key != "calls"}
            if remaining:
                actual["artifact"] = remaining
            else:
                del actual["artifact"]
    return left == right


def _tool_result_identity(
    item: CanonicalItemRecord,
) -> tuple[str, str] | None:
    """返回 tool result 的原始与 provider 规范化调用身份。"""

    payload = item.payload if isinstance(item.payload, Mapping) else {}
    raw_tool_call_id = payload.get("tool_call_id")
    if not isinstance(raw_tool_call_id, str) or not raw_tool_call_id:
        raw_tool_call_id = (item.tool_result_evidence.tool_call_id if item.tool_result_evidence is not None else None)
    if not isinstance(raw_tool_call_id, str) or not raw_tool_call_id:
        return None
    return (
        raw_tool_call_id,
        provider_tool_call_id(item.projection_identity, raw_tool_call_id),
    )


def _select_existing_tool_result(
    connection: sqlite3.Connection,
    item: CanonicalItemRecord,
    *, attempt_only: bool = False,
) -> sqlite3.Row | None:
    """按同一 Turn、ModelCall 与规范化 provider call identity 选择既有结果。

    checkpoint carrier 通常只保存原始 call ID，而 stream carrier 可能保存
    ``{model_call_id}:tool-call:{call_id}``。两者是同一次工具结果；但同一
    Turn 允许 provider 重用原始 ID，因此多候选时必须用显式 model provenance
    消歧，无法消歧就失败。
    """

    identity = _tool_result_identity(item)
    if identity is None or item.projection_identity is None or item.projection_identity.model_call_id is None:
        return None
    raw_tool_call_id, normalized_tool_call_id = identity
    model_call_id = item.projection_identity.model_call_id
    # 先按 typed 调用坐标缩小候选，不反复解码同一 Turn（含全部内部历史）的结果。
    # 候选按载体类型和数量消歧，不依赖历史排序，避免为排序扫描整个类别索引。
    rows = connection.execute(
        "SELECT item_id, commit_id, projection_manifest_json, tool_call_id FROM item_catalog "
        "WHERE semantic_kind='tool_result' AND turn_id IS ? AND tool_call_id IN (?,?) "
        "AND json_extract(projection_manifest_json,'$.projection_identity.model_call_id')=?",
        (item.turn_id, normalized_tool_call_id, f"{model_call_id}:tool-call:{normalized_tool_call_id}", model_call_id),
    ).fetchall()
    incoming_request = item.projection_identity.projection_message_id is not None
    scoped_candidates: list[sqlite3.Row] = []
    same_carrier: list[sqlite3.Row] = []
    for row in rows:
        identity = ItemProjectionManifest.from_dict(json.loads(row[2])).projection_identity
        existing_raw_tool_call_id = row[3]
        if identity is None or not isinstance(existing_raw_tool_call_id, str) or not existing_raw_tool_call_id:
            raise RuntimeError(f"既有 tool_result 缺少 typed call identity: {row[0]}")
        if (
            provider_tool_call_id(identity, existing_raw_tool_call_id)
            != normalized_tool_call_id
        ):
            continue
        if attempt_only and identity.projection_message_id is not None:
            continue
        scoped_candidates.append(row)
        if (identity.projection_message_id is not None) == incoming_request:
            same_carrier.append(row)
    # P 与 A 是同一结果的不同投影；复用时优先同类，不能把已有合法双载体当歧义。
    preferred = same_carrier or scoped_candidates
    if len(preferred) == 1:
        return preferred[0]
    if len(preferred) > 1:
        raise RuntimeError(
            "tool_result canonical identity 歧义，拒绝猜测复用: "
            f"turn_id={item.turn_id}, tool_call_id={raw_tool_call_id}"
        )
    return None
