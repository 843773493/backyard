"""LangGraph 控制槽更新、普通写入冲突和冷读取合同。"""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import WRITES_IDX_MAP, Checkpoint
from langgraph.checkpoint.serde.types import ERROR
from langgraph.types import Interrupt

from app.core.checkpoint_config import build_checkpoint_config
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.integration.backend.sessions.rollout_context.test_rollout_checkpoint_saver import (
    SESSION_ID,
    _accept_user_execution,
    _checkpoint,
    _execution_scope,
)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_control_slots_survive_interrupt_resume_and_cold_read(
    tmp_path: Path, session_bundle_factory, asynchronous: bool,
) -> None:
    sessions = tmp_path / "sessions"
    session_bundle_factory(sessions, SESSION_ID)
    saver = RolloutCheckpointSaver(sessions)
    thread = saver.forks.source.resolve_main_thread_owner(SESSION_ID).thread_id
    user = HumanMessage(content="审批控制槽", id="control-input")
    admission = _accept_user_execution(saver, SESSION_ID, thread, user, turn_id="control-turn")
    with _execution_scope(admission):
        config = saver.put(cast(RunnableConfig, build_checkpoint_config(thread)),
                           cast(Checkpoint, _checkpoint("control-cp", [user], counter=0)),
                           {"source": "loop", "step": 0, "parents": {}}, {"messages": "control-cp", "counter": "control-cp"})

        async def write(values):
            if asynchronous:
                await saver.aput_writes(config, values, "approval-task", "approval-node")
            else:
                saver.put_writes(config, values, "approval-task", "approval-node")

        await write([("__interrupt__", (Interrupt(value={"question": "确认?"}, id="approval-id"),))])
        await write([("__resume__", [{"decisions": [{"type": "approve"}]}])])
        replacement = [("__resume__", [{"decisions": [{"type": "reject"}]}]), ("counter", 1)]
        await write(replacement)
        await write(replacement)
        # 新槽与后续冲突槽必须同批回滚，冷读中也不能带出第一项。
        with pytest.raises(RuntimeError, match="pending_writes 重试内容不一致"):
            await write([("other", 1), ("counter", 2)])
        with saver._storage.storage.read_connection(SESSION_ID, thread) as connection:
            rows = dict(connection.execute("SELECT channel,write_index FROM pending_writes WHERE checkpoint_id='control-cp'"))
        assert rows == {"__interrupt__": WRITES_IDX_MAP["__interrupt__"], "__resume__": WRITES_IDX_MAP["__resume__"], "counter": 1}
        original = saver.get_tuple(config)
        assert original is not None
        with RolloutCheckpointSaver(sessions) as cold:
            restored = await cold.aget_tuple(config) if asynchronous else cold.get_tuple(config)
            assert restored is not None and restored.pending_writes == original.pending_writes
            assert restored.pending_writes is not None
            values = {channel: value for _, channel, value in restored.pending_writes}
            assert values["counter"] == 1
            assert values["__resume__"] == [{"decisions": [{"type": "reject"}]}]
            assert values["__interrupt__"] == [Interrupt(value={"question": "确认?"}, id="approval-id")]


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_task_error_slot_keeps_failure_facts_across_replacement_and_cold_read(
    tmp_path: Path, session_bundle_factory, asynchronous: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    sessions = tmp_path / "sessions"
    session_bundle_factory(sessions, SESSION_ID)
    locations = ("/private/pending-error.sqlite", r"C:\private\pending-error.sqlite", r"\\target\private\pending-error.sqlite")
    error = OSError(5, "真实任务失败: " + " | ".join(locations), locations[0])
    with RolloutCheckpointSaver(sessions) as saver:
        thread = saver.forks.source.resolve_main_thread_owner(SESSION_ID).thread_id
        user = HumanMessage(content="任务失败控制槽", id="error-input")
        admission = _accept_user_execution(saver, SESSION_ID, thread, user, turn_id="error-turn")
        with _execution_scope(admission):
            config = saver.put(cast(RunnableConfig, build_checkpoint_config(thread)),
                               cast(Checkpoint, _checkpoint("error-cp", [user], counter=0)),
                               {"source": "loop", "step": 0, "parents": {}}, {"messages": "error-cp", "counter": "error-cp"})
            before = saver.read_canonical_items(SESSION_ID, thread)
            writes = [(ERROR, error), ("counter", 1)]
            if asynchronous:
                await saver.aput_writes(config, writes, "failed-task", "failed-node")
            else:
                saver.put_writes(config, writes, "failed-task", "failed-node")
            original = saver.get_tuple(config)
            assert original is not None and original.pending_writes is not None
            values = {channel: value for _, channel, value in original.pending_writes}
            assert values["counter"] == 1
            assert values[ERROR] == (
                "执行节点失败: task_id=failed-task, task_path=failed-node: "
                f"stage=checkpoint-task, error=OSError, errno=5, reason={error}"
            )
            replacement = RuntimeError("后续失败: " + " | ".join(locations))
            if asynchronous:
                await saver.aput_writes(config, [(ERROR, replacement)], "failed-task", "failed-node")
            else:
                saver.put_writes(config, [(ERROR, replacement)], "failed-task", "failed-node")
            assert saver.read_canonical_items(SESSION_ID, thread) == before
            with RolloutCheckpointSaver(sessions) as cold:
                restored = await cold.aget_tuple(config) if asynchronous else cold.get_tuple(config)
                assert restored is not None and restored.pending_writes is not None
                values = {channel: value for _, channel, value in restored.pending_writes}
                assert values == {"counter": 1, ERROR: (
                    "执行节点失败: task_id=failed-task, task_path=failed-node: "
                    f"stage=checkpoint-task, error=RuntimeError, reason={replacement}"
                )}
                with cold._storage.storage.read_connection(SESSION_ID, thread) as connection:
                    rows = connection.execute("SELECT task_id,task_path,channel,write_index,value_blob FROM pending_writes WHERE checkpoint_id='error-cp' ORDER BY write_index").fetchall()
                assert [(row[0], row[1], row[2], row[3]) for row in rows] == [
                    ("failed-task", "failed-node", ERROR, WRITES_IDX_MAP[ERROR]),
                    ("failed-task", "failed-node", "counter", 1),
                ]
                # 诊断路径是可持久化原因，不能把它误作资源定位字段而删掉。
                assert all(location in values[ERROR] for location in locations)
                assert b"pending-error.sqlite" in rows[0][4]
    assert any(record.name == "app.core.failures" and "OSError" in record.message
               and "failed-task" in record.message for record in caplog.records)
    assert str(error) in caplog.text
