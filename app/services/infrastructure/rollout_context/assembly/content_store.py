"""封存请求的不可变内容 DAG；历史正文只从已冻结 SQLite/JSONL 读取。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import BinaryIO

from app.domain.itemized.epoch.prefix_epoch import (
    PendingPrefixEpochTransition,
    ProviderProfileItemFrame,
)
from app.domain.itemized.hashing import (
    canonical_json_bytes,
    canonical_json_bytes_and_hash,
    sha256_jcs,
)
from app.domain.itemized.serde.epoch import (
    consumed_transition_from_dict,
    provider_frame_from_dict,
    seal_binding_format_version,
)
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    read_local_scopes,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.catalog.item_reader import (
    RolloutCanonicalReadMixin,
)

_FIELDS = ("request_hash_preimage", "tool_snapshot", "tool_set_refs", "seal_binding")
_FORMAT = "assembly_content_v1"


def _canonical_item_locator(
    connection: sqlite3.Connection, item_id: str, owner: tuple[str, str],
) -> tuple[int, int, int]:
    locator = connection.execute(
        "SELECT i.item_sequence,i.jsonl_offset,i.jsonl_length,e.session_id,e.thread_id,"
        "i.execution_id,i.turn_scope,i.turn_id "
        "FROM item_catalog i LEFT JOIN executions e ON e.execution_id=i.execution_id WHERE i.item_id=?",
        (item_id,),
    ).fetchone()
    # 没有 execution 的环境事件仍须属于本地已验证范围。
    if locator is None or (locator[5] is not None and locator[3:5] != owner) or (
        locator[5] is None and locator[6:] != ("ambient", None)
    ):
        raise ValueError(f"source-mismatch: assembly canonical owner/locator 不一致: {item_id}")
    return locator[:3]


class _AssemblyContentStore(ExitStack):
    def __init__(self, connection: sqlite3.Connection, session: str, thread: str) -> None:
        super().__init__()
        require_historical_scope(connection, session, thread)
        self.connection = connection
        self.assembly_owner = (session, thread)
        self.nodes: dict[str, dict[str, object]] = {}
        self.leaf_values: dict[str, object] = {}
        self.canonical_payloads: dict[tuple[str, str, str], object] = {}
        self.sources: dict[str, dict[str, object]] = {}
        self._canonical_stream: BinaryIO | None = None
        # 与本次文件句柄同寿命；内容节点写入不修改 canonical item/commit。
        # 构造时已核验 assembly owner；仅在本次 store/load 内复用，下次操作重新检查。
        self._validated_commits: set[int] = set()
        self._validated_scopes: set[tuple[str, str]] = {self.assembly_owner}

    def _canonical_item_payload(
        self, canonical_item_id: str, historical_owner: tuple[str, str],
    ) -> object:
        canonical_identity = (*historical_owner, canonical_item_id)
        if canonical_identity in self.canonical_payloads:
            return self.canonical_payloads[canonical_identity]
        if historical_owner not in self._validated_scopes:
            require_historical_scope(self.connection, *historical_owner)
            self._validated_scopes.add(historical_owner)
        locator = _canonical_item_locator(self.connection, canonical_item_id, historical_owner)
        stream = self._canonical_stream
        if stream is None:
            # 单次内容构建/恢复共用一个句柄；ExitStack 保证成功或异常退出都关闭。
            # 每个 item 仍按原 locator、owner、正文与投影独立校验，不跨操作缓存文件。
            database_path = next(name for _, schema, name in self.connection.execute("PRAGMA database_list") if schema == "main")
            stream = self.enter_context(Path(database_path).with_name("rollout.jsonl").open("rb"))
            self._canonical_stream = stream
        item = RolloutCanonicalReadMixin._read_item_at(
            self.connection, stream, sequence=locator[0], offset=locator[1], length=locator[2],
            validated_commits=self._validated_commits,
            validated_scopes=self._validated_scopes,
        )
        self.canonical_payloads[canonical_identity] = item.payload
        return item.payload

    def capture_sources(self, snapshot: dict[str, object]) -> None:
        def visit(value: object, path: list[str | int], reference: dict[str, object]) -> None:
            if isinstance(value, str):
                if value not in self.sources and len(value.encode("utf-8")) >= 128:
                    self.sources[value] = {
                        **reference,
                        "path": path.copy(),
                        "value_hash": sha256_jcs(value),
                    }
            elif isinstance(value, dict):
                for key, child in value.items():
                    path.append(key)
                    visit(child, path, reference)
                    path.pop()
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    path.append(index)
                    visit(child, path, reference)
                    path.pop()

        for selection in snapshot["selection"]:
            ref = selection["ref"]
            if not selection["included"] or ref["ref_type"] != "canonical_item" or ref["content_length"] < 128:
                continue
            # 只核本次捕获的长正文来源；复用同次操作的授权，不扫描无关历史 binding。
            scope = (ref["session_id"], ref["thread_id"])
            if scope not in self._validated_scopes:
                self._validated_scopes.update(read_local_scopes(self.connection, historical_scope_key=scope))
            # 其它 Thread 的选择由 manifest 核验；这里只复用目标本地已捕获的正文。
            if scope not in self._validated_scopes:
                continue
            source = self.connection.execute(
                "SELECT i.content_hash,i.payload_length,i.source_revision,i.item_sequence,e.session_id,e.thread_id "
                "FROM item_catalog i LEFT JOIN executions e ON e.execution_id=i.execution_id WHERE i.item_id=?",
                (ref["ref_id"],),
            ).fetchone()
            if source is None or source[:4] != (ref["content_hash"], ref["content_length"], ref["source_revision"], ref["item_sequence"]):
                raise ValueError(f"source-mismatch: assembly canonical 版本不一致: {ref['ref_id']}")
            # fork 的本地 selection scope 与 immutable item 的历史 execution owner 分开。
            historical_owner = source[4:] if source[4] is not None else (ref["session_id"], ref["thread_id"])
            payload = self._canonical_item_payload(ref["ref_id"], historical_owner)
            visit(payload, [], {
                "item_id": ref["ref_id"],
                "session_id": historical_owner[0],
                "thread_id": historical_owner[1],
            })

    def _put(self, node: dict[str, object]) -> dict[str, str]:
        # 保存的正文与摘要共用一次 JCS 编码，避免对每个 DAG 节点重复遍历。
        encoded, key = canonical_json_bytes_and_hash(node)
        raw = encoded.decode("utf-8")
        if key not in self.nodes:
            self.connection.execute(
                "INSERT INTO assembly_content_nodes(session_id,thread_id,node_id,body_json) VALUES (?,?,?,?) "
                "ON CONFLICT(session_id,thread_id,node_id) DO NOTHING",
                (*self.assembly_owner, key, raw),
            )
            stored = self.connection.execute(
                "SELECT body_json FROM assembly_content_nodes WHERE session_id=? AND thread_id=? AND node_id=?",
                (*self.assembly_owner, key),
            ).fetchone()
            if stored is None or stored[0] != raw:
                raise ValueError(f"source-mismatch: assembly content 同版本异正文: {key}")
            self.nodes[key] = node
        return {"node": key}

    def encode(self, value: object) -> tuple[dict[str, object], int]:
        # 自底向上合计 JCS 长度，不为每层容器反复编码整棵子树。
        # 长度只用于 128 字节内联边界，超过后统一返回 129；节点格式与 hash 不变。
        if isinstance(value, str) and value in self.sources:
            # 捕获的字符串本身至少 128 个 UTF-8 字节，加 JSON 引号后必超内联边界。
            return self._put({"kind": "canonical", **self.sources[value]}), 129
        if isinstance(value, dict):
            entries = {key: self.encode(child) for key, child in value.items()}
            size = 2 + max(0, len(entries) - 1) + sum(
                len(canonical_json_bytes(key)) + 1 + length for key, (_, length) in entries.items()
            )
            reference = {"literal": value} if size <= 128 else self._put({
                "kind": "object", "entries": {key: child for key, (child, _) in entries.items()},
            })
        elif isinstance(value, list):
            children = [self.encode(child) for child in value]
            size = 2 + max(0, len(children) - 1) + sum(length for _, length in children)
            reference = {"literal": value}
            if size > 128:
                prefix = None
                for child, _ in children:
                    reference = self._put({"kind": "prefix", "parent": prefix, "value": child})
                    prefix = reference
        else:
            size = len(canonical_json_bytes(value))
            reference = {"literal": value} if size <= 128 else self._put({"kind": "value", "value": value})
        return reference, min(size, 129)

    def _node(self, key: str) -> dict[str, object]:
        if key not in self.nodes:
            row = self.connection.execute(
                "SELECT body_json FROM assembly_content_nodes WHERE session_id=? AND thread_id=? AND node_id=?",
                (*self.assembly_owner, key),
            ).fetchone()
            if row is None:
                raise ValueError(f"source-mismatch: assembly content 缺失: {self.assembly_owner}/{key}")
            node = json.loads(row[0])
            if not isinstance(node, dict):
                raise ValueError(f"source-mismatch: assembly content hash 不一致: {key}")
            # 冷读仍核对 hash 和规范字节；二者使用同次编码，不省略任何损坏检查。
            encoded, actual_key = canonical_json_bytes_and_hash(node)
            if actual_key != key or encoded.decode("utf-8") != row[0]:
                raise ValueError(f"source-mismatch: assembly content hash 不一致: {key}")
            self.nodes[key] = node
        return self.nodes[key]

    def decode(self, reference: dict[str, object]) -> object:
        if set(reference) == {"literal"}:
            return deepcopy(reference["literal"])
        if set(reference) != {"node"} or not isinstance(reference["node"], str):
            raise ValueError("source-mismatch: assembly content 引用非法")
        key = reference["node"]
        if key in self.leaf_values:
            return deepcopy(self.leaf_values[key])
        node = self._node(key)
        kind = node.get("kind")
        # 容器逐层创建独立对象，不再缓存后对整棵子树反复 deepcopy；
        # 已核验节点和叶值仍在本次读取内复用，复制量只随实际输出增长。
        if kind == "object" and set(node) == {"kind", "entries"} and isinstance(node["entries"], dict):
            return {name: self.decode(child) for name, child in node["entries"].items()}
        if kind == "prefix":
            return [self.decode(child) for child in self.array_references(reference)]
        if kind == "value" and set(node) == {"kind", "value"}:
            value = node["value"]
        elif kind == "canonical" and set(node) == {"kind", "item_id", "session_id", "thread_id", "path", "value_hash"}:
            historical_owner = (node["session_id"], node["thread_id"])
            value = self._canonical_item_payload(node["item_id"], historical_owner)
            value = _canonical_node_value(value, node["path"], node["value_hash"], key)
        else:
            raise ValueError(f"source-mismatch: assembly content kind 非法: {kind!r}")
        self.leaf_values[key] = value
        # JSON里的重复值是独立对象；节点共享不能让一次字段编辑改写另一字段。
        return deepcopy(value)

    def fields(self, reference: dict[str, object]) -> dict[str, dict[str, object]]:
        if set(reference) == {"literal"} and isinstance(reference["literal"], dict):
            return {name: {"literal": value} for name, value in reference["literal"].items()}
        if set(reference) == {"node"} and isinstance(reference["node"], str):
            node = self._node(reference["node"])
            if node.get("kind") == "object" and isinstance(node.get("entries"), dict):
                return node["entries"]
        raise ValueError("source-mismatch: assembly content 引用不是对象")

    def array_references(self, reference: dict[str, object]) -> Iterator[dict[str, object]]:
        if set(reference) == {"literal"} and isinstance(reference["literal"], list):
            yield from ({"literal": value} for value in reference["literal"])
            return
        ordered = []
        cursor = reference
        while cursor is not None:
            node = self._node(cursor["node"])
            if node.get("kind") != "prefix" or set(node) != {"kind", "parent", "value"}:
                raise ValueError("source-mismatch: assembly prefix 结构非法")
            ordered.append(node["value"])
            cursor = node["parent"]
        yield from reversed(ordered)


def store_snapshot(connection: sqlite3.Connection, snapshot: dict[str, object]) -> str:
    """仅在封存/显式迁移的原事务内发布节点及有序引用，不维护第二份完整请求。"""
    if not connection.in_transaction:
        raise RuntimeError("assembly content 写入必须位于封存事务内")
    with _AssemblyContentStore(connection, snapshot["session_id"], snapshot["thread_id"]) as store:
        store.capture_sources(snapshot)
        manifest = {**snapshot, "_storage_format": _FORMAT}
        for field in _FIELDS:
            manifest[field], _ = store.encode(snapshot[field])
        return canonical_json_bytes(manifest).decode("utf-8")


def read_snapshot_manifest(raw: str) -> dict[str, object]:
    """读取规范封存清单；内容 DAG 仅由实际消费正文的调用方展开。"""
    manifest = json.loads(raw)
    if canonical_json_bytes(manifest).decode("utf-8") != raw:
        raise ValueError("source-mismatch: assembly content manifest 非canonical JSON")
    if manifest.pop("_storage_format", None) != _FORMAT:
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    return manifest


def snapshot_node_references(
    connection: sqlite3.Connection, raw: str, *, owner: tuple[str, str],
) -> set[tuple[str, str, str]]:
    """只遍历冻结DAG；fork的header证据不承诺能展开未捕获的canonical正文。"""
    return _snapshot_node_references(connection, read_snapshot_manifest(raw), owner=owner)


def freeze_snapshot_nodes(
    connection: sqlite3.Connection, manifest: dict[str, object], *, owner: tuple[str, str], require_body: bool,
) -> None:
    _snapshot_node_references(connection, manifest, owner=owner, freeze=True, require_body=require_body)


def _snapshot_node_references(
    connection: sqlite3.Connection, manifest: dict[str, object], *, owner: tuple[str, str],
    freeze: bool = False, require_body: bool = False,
) -> set[tuple[str, str, str]]:
    if (manifest["session_id"], manifest["thread_id"]) != owner:
        raise ValueError("source-mismatch: assembly content manifest owner不一致")
    with _AssemblyContentStore(connection, manifest["session_id"], manifest["thread_id"]) as store:
        pending = [manifest[field] for field in _FIELDS]
        retained: set[tuple[str, str, str]] = set()
        while pending:
            reference = pending.pop()
            if not isinstance(reference, dict):
                raise TypeError("source-mismatch: assembly content 引用非法")
            if set(reference) == {"literal"}:
                continue
            if set(reference) != {"node"} or not isinstance(reference["node"], str):
                raise ValueError("source-mismatch: assembly content 引用非法")
            identity = (*store.assembly_owner, reference["node"])
            if freeze:
                if not connection.execute(
                    "INSERT OR IGNORE INTO temp.fork_selected_nodes(session_id,thread_id,node_id) VALUES (?,?,?)", identity,
                ).rowcount:
                    continue
            elif identity in retained:
                continue
            node = store._node(reference["node"])
            kind = node.get("kind")
            if kind == "object" and set(node) == {"kind", "entries"} and isinstance(node["entries"], dict):
                pending.extend(node["entries"].values())
            elif kind == "prefix" and set(node) == {"kind", "parent", "value"}:
                pending.append(node["value"])
                if node["parent"] is not None:
                    pending.append(node["parent"])
            elif kind == "canonical" and set(node) == {"kind", "item_id", "session_id", "thread_id", "path", "value_hash"}:
                historical_owner = (node["session_id"], node["thread_id"])
                require_historical_scope(connection, *historical_owner)
                if require_body:
                    _canonical_item_locator(connection, node["item_id"], historical_owner)
                    connection.execute(
                        "INSERT OR IGNORE INTO temp.fork_selected_items(item_id) VALUES (?)", (node["item_id"],),
                    )
                    connection.execute(
                        "UPDATE temp.fork_selected_nodes SET canonical_item_id=?,canonical_path=?,canonical_value_hash=? "
                        "WHERE session_id=? AND thread_id=? AND node_id=?",
                        (node["item_id"], json.dumps(node["path"]), node["value_hash"], *identity),
                    )
            elif kind != "value" or set(node) != {"kind", "value"}:
                raise ValueError(f"source-mismatch: assembly content kind 非法: {kind!r}")
            if not freeze:
                retained.add(identity)
        return retained


def _canonical_node_value(payload: object, path: list, expected_hash: str, node_id: str) -> object:
    for part in path:
        payload = payload[part]
    if sha256_jcs(payload) != expected_hash:
        raise ValueError(f"source-mismatch: assembly canonical 正文版本不一致: {node_id}")
    return payload


def verify_frozen_canonical_nodes(connection: sqlite3.Connection, stream: BinaryIO, *, spooled: bool) -> None:
    """捕获时从私有 spool 核对叶节点值。同一正文的多个引用共用一次解码。"""
    current_id, payload = None, None
    cursor = connection.execute(
        "SELECT node.node_id,node.canonical_item_id,node.canonical_path,node.canonical_value_hash,"
        + ("selected.spool_offset" if spooled else "item.jsonl_offset") + ",item.jsonl_length "
        "FROM temp.fork_selected_nodes node CROSS JOIN temp.fork_selected_items selected "
        "ON selected.item_id=node.canonical_item_id "
        "CROSS JOIN item_catalog item ON item.item_id=node.canonical_item_id "
        "WHERE node.canonical_item_id IS NOT NULL ORDER BY node.canonical_item_id",
    )
    for node_id, item_id, path, digest, offset, length in cursor:
        if item_id != current_id:
            stream.seek(offset)
            payload = json.loads(stream.read(length))["payload"]
            current_id = item_id
        _canonical_node_value(payload, json.loads(path), digest, node_id)


def read_snapshot_source_frames(
    connection: sqlite3.Connection, manifest: dict[str, object], *,
    matches_source: Callable[[str | None], bool],
) -> Iterator[ProviderProfileItemFrame]:
    """只展开有目标来源引用的 frame，普通对话正文留给统一 canonical 选择器。"""
    reference = manifest["seal_binding"]
    if reference == {"literal": None}:
        return
    with _AssemblyContentStore(connection, manifest["session_id"], manifest["thread_id"]) as store:
        binding = store.fields(reference)
        version = seal_binding_format_version(
            {"format_version": store.decode(binding["format_version"])} if "format_version" in binding else {},
        )
        state = store.fields(store.fields(binding["prefix"])["state"])
        for frame in store.array_references(state["frames"]):
            raw = store.fields(frame)
            refs = (store.array_references(raw["item_refs"]) if version >= 4 else (raw["item_ref"],))
            if any(matches_source(store.decode(store.fields(ref)["source_identity"])) for ref in refs):
                yield provider_frame_from_dict(store.decode(frame), version)


def read_snapshot_seal_lineage(
    connection: sqlite3.Connection, manifest: dict[str, object],
) -> tuple[str | None, PendingPrefixEpochTransition | None]:
    """只读取封存的 predecessor 和 transition，避免恢复共享历史 frames。"""
    reference = manifest["seal_binding"]
    if reference == {"literal": None}:
        return None, None
    with _AssemblyContentStore(connection, manifest["session_id"], manifest["thread_id"]) as store:
        fields = store.fields(reference)
        version = seal_binding_format_version(
            {"format_version": store.decode(fields["format_version"])} if "format_version" in fields else {},
        )
        previous = store.decode(fields["previous_assembly_id"])
        transition = store.decode(store.fields(fields["prefix"])["consumed_transition"])
    if previous is not None and (not isinstance(previous, str) or not previous or previous == manifest["assembly_id"]):
        raise ValueError("source-mismatch: fork seal predecessor 非法")
    return previous, consumed_transition_from_dict(transition, version)


def load_snapshot(connection: sqlite3.Connection, raw: str) -> dict[str, object]:
    """schema22仅接受引用manifest；重建依赖历史内容，不访问当前文件或配置。"""
    manifest = read_snapshot_manifest(raw)
    with _AssemblyContentStore(connection, manifest["session_id"], manifest["thread_id"]) as store:
        for field in _FIELDS:
            manifest[field] = store.decode(manifest[field])
        return manifest
