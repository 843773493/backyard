"""交叉验证本机 HTTP 实收与写入事务的次序，连续两次强退后只以实际回执恢复。"""

import asyncio
import json

import pytest

from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.integration.backend.sessions.itemized_dispatch_helpers import (
    native_http_server as native_http_server,  # noqa: PLC0414
)
from tests.integration.backend.sessions.rollout_context.test_execution_history_storage import (
    _fork,
)
from tests.integration.backend.sessions.rollout_context.test_tool_continuation_recovery import (
    _restart_during_recovery,
)
from tests.integration.backend.sessions.test_communication_observation_recovery import (
    _message,
    _tool_results,
)
from tests.integration.backend.sessions.test_persistent_tasks import _sql
from tests.support.api_helpers import create_session
from tests.support.communication import cases
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414
)
from tests.support.communication.workspace import prepare_communication_workspace
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.model_stream.live_requests import provider_inputs
from tests.support.sealed_request_audit import (
    assert_captured_inputs,
    sealed_request_inputs,
)


@pytest.fixture(autouse=True, params=["chat_completions", "responses"])
def tcp_provider(request, native_http_server, monkeypatch):
    state, endpoint = native_http_server
    protocol = request.param

    def prepare(context, model_port, gateway_port):
        workspace = prepare_communication_workspace(context, model_port, gateway_port)
        path = workspace / ".bkyd/workspace.jsonc"
        config = json.loads(path.read_bytes())
        options = config["profiles"]["provider.primary"]["settings"]["model_options"]
        options.update(endpoint=endpoint, api_key="${CONTINUATION_TEST_KEY}")
        options["api_mode"]["protocol"] = protocol
        if protocol == "responses":
            options["api_mode"]["supports_reasoning"] = {"reasoning_items": {"summary": True, "encrypted_content": False}}
        provider = config["settings"]["workspace"]["llm"]["providers"]["primary"]
        provider["models"]["default"]["model"] = "openai/gpt-4.1"
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        return workspace

    # 三次后端启动共用进程外阶段控制，均走实际 SDK 和 TCP，不安装回放传输。
    monkeypatch.setenv("CONTINUATION_TEST_KEY", state.api_key)
    monkeypatch.delenv("BACKYARD_TEST_MODEL_STREAM_CONFIG", raising=False)
    monkeypatch.setattr(ModelStreamReplay, "environment", property(lambda replay: replay.control.environment))
    monkeypatch.setattr(cases, "prepare_communication_workspace", prepare)
    return state, protocol


@pytest.mark.parametrize("communication_case", [{
    "backend_asgi_app": "tests.integration.backend.sessions.rollout_context._queued_attempt_app:app",
}], indirect=True)
@pytest.mark.parametrize(("rounds", "phase"), [
    (1, "test.seal.before_transaction"),
    (1, "test.seal.before_commit"),
    (3, "test.seal.before_transaction"),
], ids=["received", "transaction", "waiting"])
async def test_received_attempt_lost_before_seal_commit(communication_case, tcp_provider, rounds, phase, fork_deadlines):
    case = communication_case
    state, protocol = tcp_provider
    session = await create_session(case.client, "整次尝试留在队列")
    control = case.replay.control
    state.output_tool_name = "read_file"
    state.tool_rounds = rounds

    def after_frame(ordinal, frame):
        if ordinal == rounds:
            state.output_tool_name = None

    state.after_frame = after_frame
    state.response_text = "未提交的答复"
    control.arm(session, phase)
    try:
        accepted = await _message(case, session, "只读取一次 README")
        thread = accepted["thread_id"]
        database = case.main_thread_node(session) / "rollout/index.sqlite"

        def sql(query):
            return _sql(case.workspace, session, thread, query)

        await asyncio.to_thread(control.acknowledged, session, phase, 40)
        barrier, = [event["details"] for event in control.events if event["phase"] == phase]
        received = 2 if rounds == 1 else 3
        async with asyncio.timeout(40):
            while True:
                frozen = [e for e in control.events if e["phase"] == "test.frozen.inputs"]
                registered = {e["operation_id"] for e in control.events if e["phase"] == "test.registration.accepted"}
                waiting = {e["operation_id"]: e["details"] for e in control.events if e["phase"] == "test.dispatch.waiting"}
                if (len(frozen) == rounds + 1 and len(state.requests) >= received and barrier["call"] in registered
                        and (rounds == 1 or frozen[-1]["operation_id"] in waiting)):
                    break
                await asyncio.sleep(0.02)
        if rounds == 3:
            # A 已提交，B 的采用受阻，C 实收后又完成一次工具。D 已准备但不得发出。
            wait = waiting[frozen[-1]["operation_id"]]
            assert wait["committed"] < wait["floor"] < wait["last"] <= wait["position"]
        first, lost = frozen[:2]
        assert len(state.requests) == received
        assert (lost["operation_id"], lost["details"]["assembly"]) == (barrier["call"], barrier["assembly"])
        for capture, event in zip(state.requests, frozen[:received], strict=True):
            assert sha256_jcs(provider_inputs(capture["body"])) == event["details"]["digest"]
        original = [(first["operation_id"], first["details"]["assembly"])]
        attempts = "SELECT model_call_id,assembly_id FROM model_calls ORDER BY rowid"
        assemblies = "SELECT model_call_id,assembly_id FROM context_assemblies ORDER BY rowid"
        assert sql(attempts) == sql(assemblies) == original
        sources = (
            "SELECT source_id,tracking_status,latest_visible_committed_revision "
            "FROM context_source_control_states ORDER BY source_id"
        )
        usage = """
            SELECT json_extract(projection_manifest_json, '$.projection_identity.model_call_id'),
                   json_extract(projection_manifest_json, '$.extensions."backyard.checkpoint.annotations".value.token_usage.total_tokens')
            FROM item_catalog WHERE semantic_kind IN ('tool_call','assistant_output') ORDER BY item_sequence
        """
        committed_sources = sql(sources)
        assert any(status == "tracked" and revision for _, status, revision in committed_sources)
        committed_usage = sql(usage)
        assert [call for call, _ in committed_usage] == [first["operation_id"]]
        if protocol == "responses":
            assert committed_usage[0][1] == 11
        tool = first["operation_id"] + ":tool-call:call-native"
        result, = _tool_results(database, tool)
        failure = await _restart_during_recovery(case, session, accepted)
    finally:
        control.release(session, phase)

    assert len(state.requests) == received
    assert failure["code"] == "execution_lost" and failure["resumable"] is False
    assert "进度可能未保存" in failure["message"] and "可能已产生费用" in failure["message"]
    assert "model_call_id" not in failure and "usage" not in failure
    assert sql(attempts) == sql(assemblies) == original
    assert sql("SELECT outcome FROM executions") == [("execution_lost",)]
    assert sql("SELECT status,final_item_id FROM turn_records") == [("unknown", None)]
    assert sql(sources) == committed_sources
    assert sql(usage) == committed_usage
    if rounds == 3:
        point = (await case.client.get(
            f"/api/v1/sessions/{session}/fork-source-point", params={"mode": "full_rollout_copy"},
        )).raise_for_status().json()["data"]
        child = await _fork(case.client, session, point, fork_deadlines, mode="full_rollout_copy", key="after-lost-tail")
        for query, expected in ((assemblies, original), (sources, committed_sources), (usage, committed_usage)):
            assert _sql(case.workspace, child["session"]["session_id"], child["thread_id"], query) == expected
        assert len(state.requests) == received
    state.response_text = "仅核对原结果"
    continued = await _message(case, session, "请继续，不要重读")
    await cases._completed(case.client, continued["job_id"])
    assert len(state.requests) == received + 1
    actual = json.dumps(state.requests[-1]["body"], ensure_ascii=False)
    assert actual.count("上一次执行异常中止") == 1
    assert actual.index("某些操作可能已经生效") < actual.index("请继续，不要重读")
    assert sql("SELECT execution_id FROM item_catalog WHERE item_id LIKE 'item-checkpoint:execution_lost:%'") == [
        (accepted["execution_id"],),
    ]
    assert sql(attempts) == sql(assemblies)
    prior, current = sql(attempts)
    assert prior == original[0] and current[0] not in {e["operation_id"] for e in frozen}
    assert [call for call, _ in sql(usage)] == [prior[0], current[0]]
    assert current[1] not in {e["details"]["assembly"] for e in frozen}
    assert _tool_results(database, tool) == [result]
    # 原工具执行事实与供后续请求采用的结果投影各一条，二者必须属于同一次模型调用。
    items = sql(
        "SELECT semantic_kind,json_extract(producer_ref_json,'$.producer_kind'),tool_call_id,"
        "json_extract(projection_manifest_json,'$.projection_identity.model_call_id') "
        "FROM item_catalog WHERE semantic_kind IN ('user_input','tool_call','tool_result')"
    )
    assert sorted(items) == [
        ("tool_call", "provider", "call-native", prior[0]),
        ("tool_result", "provider", "call-native", prior[0]),
        ("tool_result", "tool", tool, prior[0]),
        ("user_input", "user", None, None),
        ("user_input", "user", None, None),
    ]
    invoked = [tool, *(f'{frozen[i]["operation_id"]}:tool-call:call-native-{i + 1}' for i in range(1, rounds))]
    assert [event["operation_id"] for event in control.events if event["phase"] == "agent.tool.before_invoke"] == invoked
    path = "/v1/responses" if protocol == "responses" else "/v1/chat/completions"
    assert all(row["path"] == path and row["authorization"] == f"Bearer {state.api_key}" for row in state.requests)
    with RolloutCheckpointSaver(case.workspace / ".bkyd/sessions") as saver:
        snapshot = saver.get_context_assembly(session, thread, assembly_id=current[1])
        assert_captured_inputs(snapshot, sealed_request_inputs(saver, session, thread, snapshot), state.requests[-1]["body"])
    for ordinal, capture in enumerate(state.requests[1:], 1):
        body = capture["body"]
        if protocol == "responses":
            calls = [item["call_id"] for item in body["input"] if item.get("type") == "function_call"]
            replies = [(item["call_id"], item["output"]) for item in body["input"] if item.get("type") == "function_call_output"]
        else:
            calls = [call["id"] for item in body["messages"] for call in item.get("tool_calls") or ()]
            replies = [(item["tool_call_id"], item["content"]) for item in body["messages"] if item["role"] == "tool"]
        # 只有强退前的 C 能看到 B 的未提交结果。显式续聊只能继承 A。
        expected = ["call-native", "call-native-2"] if ordinal == 2 and rounds == 3 else ["call-native"]
        assert calls == [key for key, _ in replies] == expected
        assert all("# 统一测试工作区" in content for _, content in replies)
        text = json.dumps(body, ensure_ascii=False)
        assert text.count("只读取一次 README") == 1 and "未提交的答复" not in text
    case.record("queued-attempt", {"events": control.events, "durable": sql(attempts), "items": items})


@pytest.mark.parametrize("communication_case", [{
    "backend_asgi_app": "tests.integration.backend.sessions.rollout_context._queued_attempt_app:app",
}], indirect=True)
async def test_committed_selection_before_send_survives_without_fictitious_receipt(communication_case, tcp_provider):
    case = communication_case
    state, _ = tcp_provider
    session = await create_session(case.client, "先提交后派发")
    control = case.replay.control
    state.output_tool_name = "read_file"
    state.tool_rounds = 1
    phases = ("test.dispatch.before_send", "test.seal.after_commit")
    for phase in phases:
        control.arm(session, phase)
    try:
        accepted = await _message(case, session, "只读取一次 README")
        thread = accepted["thread_id"]
        for phase in phases:
            await asyncio.to_thread(control.acknowledged, session, phase, 40)
        sent, prepared = [e for e in control.events if e["phase"] == "test.frozen.inputs"]
        pending = {"call": prepared["operation_id"], "assembly": prepared["details"]["assembly"]}
        for phase in phases:
            assert [e["details"] for e in control.events if e["phase"] == phase] == [pending]
        assert len(state.requests) == 1
        assert sha256_jcs(provider_inputs(state.requests[0]["body"])) == sent["details"]["digest"]

        def sql(query):
            return _sql(case.workspace, session, thread, query)

        selections = ("SELECT assembly_id,plan_ordinal,ref_type,ref_id FROM context_assembly_selections "
                      "ORDER BY assembly_id,plan_ordinal")
        frozen = sql(selections)
        assert {row[0] for row in frozen} == {sent["details"]["assembly"], pending["assembly"]}
        # 当前停点在下一次登记之前，A 的结局要与 B 的登记一起提交。
        # 接收端已收到 A，恢复不能据此补写本地丢失的回执。
        receipts = "SELECT model_call_id,provider_received,outcome FROM model_calls ORDER BY rowid"
        assert sql(receipts) == [(sent["operation_id"], None, "unknown")]
        failure = await _restart_during_recovery(case, session, accepted)
    finally:
        for phase in phases:
            control.release(session, phase)
    assert failure["code"] == "execution_lost" and failure["resumable"] is False
    assert len(state.requests) == 1
    assert sql(receipts) == [(sent["operation_id"], None, "unknown")]
    assert sql(selections) == frozen
    with RolloutCheckpointSaver(case.workspace / ".bkyd/sessions") as saver:
        restored = saver.get_context_assembly(session, thread, assembly_id=pending["assembly"])
        assert restored.model_call_id == pending["call"]
        assert sha256_jcs(sealed_request_inputs(saver, session, thread, restored)) == prepared["details"]["digest"]
    case.record("committed-before-send", {"events": control.events, "receipts": sql(receipts), "selection": frozen})
