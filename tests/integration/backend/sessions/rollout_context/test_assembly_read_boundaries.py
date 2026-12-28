"""真实封存内容可重复恢复，后续操作仍报告实际消费数据的损坏。"""

import json
import sqlite3

import pytest

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.integration.backend.sessions.test_checkpoint_message_groups import _save
from tests.integration.backend.sessions.test_checkpoint_message_groups import (
    group_case as group_case,  # noqa: PLC0414 - 真实消息组按当前测试文件隔离工作区
)
from tests.support.sealed_request_audit import sealed_request_inputs


@pytest.fixture(params=["cold_read", "dispatch"])
def assembly_batch(tmp_path, group_case, frozen_provider_prepare, request):
    session, _, messages, _ = group_case
    # 一个工具消息的长 content parts 由真实 checkpoint 写入同一 item commit。
    messages[1].content.extend(
        {"type": "text", "text": f"assembly-boundary:{index}:" + "历史正文。" * 64}
        for index in range(32)
    )
    saver, config = _save(tmp_path, group_case)
    original = frozen_provider_prepare(saver, key="assembly-boundary-create")
    thread = config["configurable"]["thread_id"]
    storage = saver._storage.storage
    path = storage.index_path(session, thread_id=thread)
    # 普通采用只保留选集。通过实际选中的正文定位同一提交中的中间成员。
    selected = [entry.ref.ref_id for entry in original.selection if entry.included and entry.ref.ref_type == "canonical_item"]
    captured = [item.item_id for item in saver.read_canonical_items(session, thread, item_ids=selected)
                if b"assembly-boundary:" in canonical_json_bytes(item.payload)]
    assert len(captured) == 32
    member = captured[17]
    with sqlite3.connect(path) as connection:
        commit_id, = connection.execute(
            "SELECT commit_id FROM item_catalog WHERE item_id=?", (member,),
        ).fetchone()

    def read():
        if request.param == "cold_read":
            with RolloutCheckpointSaver(storage.sessions_dir) as cold:
                snapshot = cold.get_context_assembly(session, thread, assembly_id=original.assembly_id)
                assert snapshot.to_dict() == original.to_dict()
                return sealed_request_inputs(cold, session, thread, snapshot)
        return sealed_request_inputs(saver, session, thread, original)

    expected = read()
    assert "assembly-boundary:17:" in json.dumps(expected)
    return read, expected, path, commit_id, member, storage.jsonl_path(session, thread_id=thread)


@pytest.mark.parametrize("damage", ["commit_metadata", "item_locator", "item_projection"])
def test_assembly_content_rechecks_each_operation(assembly_batch, damage):
    read, expected, path, commit_id, member, jsonl = assembly_batch
    before = jsonl.read_bytes()
    for _ in range(2):
        assert read() == expected

    with sqlite3.connect(path) as connection:
        if damage == "commit_metadata":
            # 当前末尾提交未改；重新消费旧 commit 时仍须发现规范字节损坏。
            connection.execute("UPDATE storage_commits SET metadata_json=metadata_json||' ' WHERE commit_id=?", (commit_id,))
            error = "metadata_json 不是 RFC 8785 JCS object"
        elif damage == "item_locator":
            connection.execute("UPDATE item_catalog SET jsonl_length=jsonl_length+1 WHERE item_id=?", (member,))
            error = "JSONL|offset"
        else:
            connection.execute("UPDATE item_catalog SET tool_call_id='forged' WHERE item_id=?", (member,))
            error = "tool_call_id 不一致"
    with sqlite3.connect(path) as connection:
        damaged_catalog = tuple(connection.iterdump())
    with pytest.raises(RuntimeError, match=error):
        read()
    assert jsonl.read_bytes() == before
    with sqlite3.connect(path) as connection:
        assert tuple(connection.iterdump()) == damaged_catalog
