from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Generator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from langchain_core.messages import HumanMessage

from app.agents.graph_binding import DEEP_AGENT_GRAPH_BINDING
from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_creation_service, get_session_path_resolver
from app.core.session_control_store import ThreadGraphBindingRecord
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import read_workspace_id
from app.domain.itemized.enums import (
    CanonicalItemStatus,
    PayloadKind,
    SemanticKind,
)
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.itemized.records import CanonicalItemRecord
from app.prompting.factory import PromptSection, internal_message_factory
from app.services.business.runtime_reminder import submit_runtime_reminder
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 正式 Workbench 产物
)
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.custom_tool_test_workspace import (
    custom_tool_workspace_template_copy_paths,
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.model_stream.config import ModelStreamReplay, model_stream_replay
from tests.support.model_stream.frozen_provider import (
    create_frozen_provider_activation,
    create_frozen_provider_prepare,
    frozen_provider_wire,
)
from tests.support.paths import chromium_temporary_environment, output_root_for_test
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.processes.workspace import (
    close_backend_process,
    start_backend_process,
)
from tests.support.rollout.web_boundary_seeding import (
    boundary_item,
    tool_call_payload,
    tool_result_payload,
)
from tests.support.session_catalog_owner import fixture_catalog_scope
from tests.support.workspaces import prepare_test_workspace

STATIC_LONG_SESSION_ID = "ses_019be55bdf8d715d8efbb8419fbc7cd7"
INTERNAL_SESSION_ID = "ses_019be55bdf8d715d8efbb8419fbc7cd8"
LONG_TURN_SESSION_ID = "ses_019be55bdf8d715d8efbb8419fbc7cd9"
LONG_SESSION_TOOL_CALL_ID = "call_chat_reasoning_tool"
LONG_SESSION_TOOL_NAME = "invoke_extension_tool"
LONG_SESSION_FINAL_TEXT = "工具调用完成"
LONG_SESSION_LARGE_JSON_LENGTH = 65536
LARGE_ARGUMENT_TURNS = frozenset({121, 128})


def _call_arguments(turn_number: int) -> dict[str, object]:
    """invoke_extension_tool 调用参数；被断言的轮次序列化后恰好 65536 字符。"""
    marker = f"turn-{turn_number:04d}"
    line = f"LARGE_CALL {marker}|record=000000|status=ok|source=canonical_fixture"

    def arguments_for(query_context: str) -> dict[str, object]:
        return {
            "tool_name": "large_test_output",
            "arguments": {
                "lines": 768,
                "marker": marker,
                "output_bytes": 65536,
                "query_context": query_context,
            },
        }

    if turn_number not in LARGE_ARGUMENT_TURNS:
        return arguments_for(f"LARGE_CALL {marker}_BEGIN\nLARGE_CALL {marker}_END\n")

    def serialized_length(query_context: str) -> int:
        return len(json.dumps(arguments_for(query_context), ensure_ascii=False))

    # 每个中间行在 JSON 字符串里贡献 len(line) 个字符和 1 个转义换行
    # （换行符序列化为 2 个字符）；剩余字符用 END 行补空格凑满精确长度。
    base_context = (
        "\n".join([f"LARGE_CALL {marker}_BEGIN", f"LARGE_CALL {marker}_END"]) + "\n"
    )
    base_length = serialized_length(base_context)
    line_length = len(line) + 2
    remaining = LONG_SESSION_LARGE_JSON_LENGTH - base_length
    line_count = remaining // line_length
    filler_length = remaining - line_count * line_length
    parts = [f"LARGE_CALL {marker}_BEGIN"]
    parts.extend([line] * line_count)
    parts.append(f"LARGE_CALL {marker}_END" + " " * filler_length)
    arguments = arguments_for("\n".join(parts) + "\n")
    actual_length = len(json.dumps(arguments, ensure_ascii=False))
    if actual_length != LONG_SESSION_LARGE_JSON_LENGTH:
        raise RuntimeError(
            "大参数 JSON 长度校准失败: "
            f"expected={LONG_SESSION_LARGE_JSON_LENGTH}, actual={actual_length}"
        )
    return arguments


def _tool_result_content(turn_number: int) -> str:
    marker = f"turn-{turn_number:04d}"
    if turn_number not in LARGE_ARGUMENT_TURNS:
        return f"LARGE_RESULT {marker}_BEGIN\nLARGE_RESULT {marker}_END\n"
    line = f"LARGE_RESULT {marker}|record=000000|status=ok|source=canonical_fixture"
    begin = f"LARGE_RESULT {marker}_BEGIN"
    end = f"LARGE_RESULT {marker}_END"
    # 总长 = 首尾行 + 尾部换行 + 每条中间行自身长度与分隔换行。
    remaining = LONG_SESSION_LARGE_JSON_LENGTH - len(begin) - len(end) - 2
    lines: list[str] = []
    while remaining >= len(line) + 1:
        lines.append(line)
        remaining -= len(line) + 1
    if remaining > 0:
        # 剩余预算由一个 0 填充行吸收：行体占 remaining-1 字符加 1 换行。
        lines.append(f"{marker}"[: remaining - 1].ljust(remaining - 1, "0"))
    content = "\n".join([begin, *lines, end]) + "\n"
    if len(content) != LONG_SESSION_LARGE_JSON_LENGTH:
        raise RuntimeError(
            "大结果长度校准失败: "
            f"expected={LONG_SESSION_LARGE_JSON_LENGTH}, actual={len(content)}"
        )
    return content


def _reasoning_items(turn_id: str, *, has_result: bool) -> tuple[CanonicalItemRecord, ...]:
    """按模板 v1 文案生成推理与摘要 item；block_id 保证逻辑 key 唯一。"""
    blocks: list[tuple[str, str, object]] = [
        ("a", PayloadKind.TEXT, "先读取 "),
        ("a-summary", PayloadKind.SUMMARY, None),
        ("b", PayloadKind.TEXT, "README，再根据工具结果作答。"),
        ("b-summary", PayloadKind.SUMMARY, None),
    ]
    if has_result:
        blocks.extend(
            [
                ("c", PayloadKind.TEXT, "已读取 README，"),
                ("c-summary", PayloadKind.SUMMARY, None),
                ("d", PayloadKind.TEXT, "整理最终答复。"),
                ("d-summary", PayloadKind.SUMMARY, None),
            ]
        )
    items: list[CanonicalItemRecord] = []
    for block_index, (suffix, payload_kind, text) in enumerate(blocks):
        item_id = f"item-rollout-reasoning-{suffix}-{turn_id}"
        if payload_kind is PayloadKind.SUMMARY:
            payload: object = {
                "summary_id": item_id,
                "view_revision": "0",
                "content": [
                    {
                        "id": f"reasoning-item:{suffix}-{turn_id}",
                        "type": "reasoning",
                        "summary": [
                            {"type": "summary_text", "text": "summary-large"}
                        ],
                    }
                ],
            }
        else:
            payload = text
        items.append(
            boundary_item(
                item_id=item_id,
                semantic_kind=SemanticKind.REASONING,
                payload_kind=payload_kind,
                status=CanonicalItemStatus.COMPLETED,
                payload=payload,
                turn_id=turn_id,
                projection_identity=ItemProjectionIdentity(
                    model_call_id=f"model-call-{turn_id}",
                    block_id=f"reasoning-{suffix}-{turn_id}", block_index=block_index,
                ),
            )
        )
    return tuple(items)


async def seed_long_rollout_history(workspace_root: Path) -> str:
    """只为展示准备128轮；本测试不据此证明执行、fork或恢复。"""
    sessions_dir = workspace_root / ".bkyd/sessions"
    manifest = json.loads((workspace_root / "rollout-fixture.json").read_text())
    session = next(item for item in manifest["sessions"] if item["session_id"] == STATIC_LONG_SESSION_ID)
    assert session["turn_count"] == 128
    seed_catalog_session_bundle(sessions_dir, STATIC_LONG_SESSION_ID, title=session["title"],
                                current_model_plan_id="default")
    saver = RolloutCheckpointSaver(sessions_dir)
    owner = saver.forks.source.resolve_main_thread_owner(STATIC_LONG_SESSION_ID)
    pending = []
    for index in range(1, 129):
        turn_id = f"job-{index:04d}"
        has_result = index % 8 == 0
        model_call_id = f"model-call-{turn_id}"
        call = tool_call_payload(LONG_SESSION_TOOL_CALL_ID, LONG_SESSION_TOOL_NAME, _call_arguments(index), model_call_id=model_call_id)
        reasoning = _reasoning_items(turn_id, has_result=has_result)
        items = [*reasoning[:4], boundary_item(
            item_id=f"item-rollout-call-{turn_id}", semantic_kind=SemanticKind.TOOL_CALL,
            payload_kind=PayloadKind.TOOL_CALL, status=CanonicalItemStatus.COMPLETED,
            payload=call, turn_id=turn_id, projection_identity=ItemProjectionIdentity(
                model_call_id=model_call_id, block_id=call["tool_call_id"], block_index=0),
        )]
        # 有调用但无结果的展示轮次属于interrupted，不能伪装成零输出completed_empty。
        final_id = None
        if has_result:
            final_id = f"item-rollout-final-{turn_id}"
            items.extend((boundary_item(
                item_id=f"item-rollout-result-{turn_id}", semantic_kind=SemanticKind.TOOL_RESULT,
                payload_kind=PayloadKind.TOOL_RESULT, status=CanonicalItemStatus.COMPLETED,
                payload=tool_result_payload(LONG_SESSION_TOOL_CALL_ID, LONG_SESSION_TOOL_NAME, _tool_result_content(index), model_call_id=model_call_id),
                turn_id=turn_id, wire_role="tool"), *reasoning[4:], boundary_item(
                    item_id=final_id, semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
                    payload_kind=PayloadKind.TEXT, status=CanonicalItemStatus.COMPLETED,
                    payload=LONG_SESSION_FINAL_TEXT, turn_id=turn_id),
            ))
        # 展示夹具通过owner写入acceptance；不启动Agent或执行工具。
        accepted = saver.accept_turn(
            STATIC_LONG_SESSION_ID, thread_id=owner.thread_id,
            accepted_ingress_id=f"ingress-{turn_id}", acceptance_idempotency_key=f"acceptance-{turn_id}",
            job_id=f"job-{turn_id}", admission_idempotency_key=f"execution-admission-{turn_id}",
            payload=f"继续处理第 {index} 轮的大工具历史查询，保留可复查的工具证据。",
            payload_kind=PayloadKind.TEXT, turn_id=turn_id,
            root_item_id=f"item-boundary-user-{turn_id}", initial_execution_id=f"execution-{turn_id}",
        )
        pending.append((turn_id, str(accepted["initial_execution_id"]), tuple(items), has_result, final_id))
    # 先准备历史模型记录，再安装显示输出；未闭合调用不会被当成后继模型的可执行前缀。
    prepare = create_frozen_provider_prepare(frozen_provider_wire, create_frozen_provider_activation())
    assemblies = {}
    for turn_id, execution_id, *_ in pending:
        admission = saver.execution_admission(STATIC_LONG_SESSION_ID, thread_id=owner.thread_id, execution_id=execution_id)
        with (session_thread_owner_scope(owner, langgraph_thread_id=owner.thread_id),
              execution_admission_scope(admission, langgraph_thread_id=owner.thread_id)):
            if turn_id == "job-0001":
                submit_runtime_reminder(
                    checkpointer=saver, session_id=STATIC_LONG_SESSION_ID, thread_id=owner.thread_id,
                    reminder="大来源冻结正文|" * 16384, response_metadata={"source": "interrupt"},
                    checkpoint_source="interrupt", event_identity="progressive-large-context",
                    execution_id=execution_id,
                )
            assemblies[turn_id] = prepare(saver, key=f"progressive-display:{turn_id}").assembly_id
    for turn_id, execution_id, items, has_result, final_id in pending:
        # 样本先构造推理再插入工具；构造时刻不代表逻辑顺序，统一使用真实提交时刻。
        output_created_at = datetime.now(UTC).isoformat()
        items = tuple(replace(item, created_at=output_created_at) for item in items)
        saver.converge_execution(
            STATIC_LONG_SESSION_ID, thread_id=owner.thread_id, turn_id=turn_id,
            execution_id=execution_id, items=items, assembly_id=assemblies[turn_id],
            outcome="completed" if has_result else "interrupted",
            turn_status="completed" if has_result else "interrupted", final_item_id=final_id,
        )

    # 长历史含刻意未闭合的中断工具，只用于展示；fork 使用完整闭合的单轮来源。
    # fork 经正式接口重建绑定，不能使用播种器默认的单元测试 graph selector。
    creation = get_session_creation_service(sessions_dir)
    record = await creation.prepare(
        idempotency_key="progressive-history-fork-source", title="独立会话分屏来源", parent_node_id=None,
        graph_binding=ThreadGraphBindingRecord(*DEEP_AGENT_GRAPH_BINDING.selector_fields()),
        session_metadata={"kind": "normal", "delegation": None, "current_agent_id": "default",
                          "current_model_plan_id": "default", "context_source_session_id": None},
    )
    await creation.publish_prepared(record)
    fork_source_id = record.session_id
    fork_owner = saver.forks.source.resolve_main_thread_owner(fork_source_id)
    turn_id, _, items, _, final_id = pending[-1]
    accepted = saver.accept_turn(
        fork_source_id, thread_id=fork_owner.thread_id,
        accepted_ingress_id="fork-source-ingress", acceptance_idempotency_key="fork-source-acceptance",
        job_id="fork-source-job", admission_idempotency_key="fork-source-admission",
        payload="完整闭合的工具调用与长结果，用于独立会话展示。", payload_kind=PayloadKind.TEXT,
        turn_id=turn_id, root_item_id="fork-source-user", initial_execution_id="fork-source-execution",
    )
    execution_id = str(accepted["initial_execution_id"])
    admission = saver.execution_admission(fork_source_id, thread_id=fork_owner.thread_id, execution_id=execution_id)
    with (session_thread_owner_scope(fork_owner, langgraph_thread_id=fork_owner.thread_id),
          execution_admission_scope(admission, langgraph_thread_id=fork_owner.thread_id)):
        assembly = prepare(saver, key="fork-source-display")
    # 可 fork 的正文绑定到上述真实登记的 ModelCall，不能复用纯展示样本的假调用 ID。
    fork_call = tool_call_payload(
        LONG_SESSION_TOOL_CALL_ID, LONG_SESSION_TOOL_NAME, _call_arguments(128),
        model_call_id=assembly.model_call_id,
    )
    fork_result = tool_result_payload(
        LONG_SESSION_TOOL_CALL_ID, LONG_SESSION_TOOL_NAME, _tool_result_content(128),
        model_call_id=assembly.model_call_id,
    )
    fork_items = tuple(CanonicalItemRecord.create(
        item_sequence=item.item_sequence, item_id=item.item_id,
        semantic_kind=item.semantic_kind, payload_kind=item.payload_kind, status=item.status,
        turn_id=item.turn_id, turn_scope=item.turn_scope,
        message_group_id=item.message_group_id, wire_role=item.wire_role,
        producer_ref={"producer_kind":"provider", "producer_id":assembly.model_call_id, "invocation_id":execution_id},
        projection_identity=replace(
            item.projection_identity, model_call_id=assembly.model_call_id,
            block_id=str(fork_call["tool_call_id"]) if item.semantic_kind == SemanticKind.TOOL_CALL else item.projection_identity.block_id,
        ),
        payload=fork_call if item.semantic_kind == SemanticKind.TOOL_CALL
            else fork_result if item.semantic_kind == SemanticKind.TOOL_RESULT else item.payload,
    ) for item in items)
    saver.converge_execution(
        fork_source_id, thread_id=fork_owner.thread_id, turn_id=turn_id,
        execution_id=execution_id, items=fork_items,
        assembly_id=assembly.assembly_id, outcome="completed", turn_status="completed", final_item_id=final_id,
    )

    # 无 Turn 的独立执行仍由正式 admission / convergence 写入，只用于页面读取验收。
    seed_catalog_session_bundle(sessions_dir, INTERNAL_SESSION_ID, title="无 Turn 的内部执行")
    internal_owner = saver.forks.source.resolve_main_thread_owner(INTERNAL_SESSION_ID)
    execution_id = "internal-browser-execution"
    prepared = internal_message_factory.build(kind="generated_session_result", control="读取独立执行结果。",
        sections=(PromptSection("control_context", {"source":"browser-history-fixture"}),
                  PromptSection("generated_session_result", "内部执行展示输入")), display_content="内部执行展示输入")
    admission = saver.admit_internal_execution(INTERNAL_SESSION_ID,thread_id=internal_owner.thread_id,job_id="internal-browser-job",
        intent=InternalExecutionIntent(message_id="internal-browser-message",execution_id=execution_id,admission_idempotency_key="internal-browser-admission"),
        message=HumanMessage(id="internal-browser-message",content=prepared.content,
            response_metadata={"message_id":"internal-browser-message","created_at":datetime.now(UTC).isoformat(),"message_metadata":prepared.metadata}))
    items = tuple(CanonicalItemRecord.create(item_sequence=1,item_id=f"internal-browser-{index}",semantic_kind=SemanticKind.REASONING,
        payload_kind=PayloadKind.TEXT,status=CanonicalItemStatus.COMPLETED,payload=f"内部执行思考正文 {index}",
        producer_ref={"producer_kind":"runtime","producer_id":"browser-fixture","invocation_id":execution_id},
        projection_identity=ItemProjectionIdentity(projection_message_id=f"internal-browser-message-{index}",model_call_id="internal-browser-model",block_id=f"internal-browser-block-{index}",block_index=index))
        for index in range(10_000))
    saver.converge_execution(INTERNAL_SESSION_ID,thread_id=internal_owner.thread_id,turn_id=None,execution_id=execution_id,
        outcome="completed",turn_status=None,items=items)
    # 复现正式 canonical sink：终态提交和可见历史发布是两个 owner 操作。
    with (session_thread_owner_scope(internal_owner, langgraph_thread_id=internal_owner.thread_id),
          execution_admission_scope(admission, langgraph_thread_id=internal_owner.thread_id)):
        saver.append_items(INTERNAL_SESSION_ID, items, thread_id=internal_owner.thread_id)

    # 普通 Turn 的摘要、用户气泡、最终答复与过程分页来自不同的历史投影。
    seed_catalog_session_bundle(sessions_dir, LONG_TURN_SESSION_ID, title="单轮跨页过程")
    long_turn = "long-process-turn"
    long_owner = saver.forks.source.resolve_main_thread_owner(LONG_TURN_SESSION_ID)
    accepted = saver.accept_turn(
        LONG_TURN_SESSION_ID, thread_id=long_owner.thread_id, turn_id=long_turn,
        accepted_ingress_id="long-process-ingress", acceptance_idempotency_key="long-process-acceptance",
        job_id="long-process-job", admission_idempotency_key="long-process-admission",
        payload="单轮跨页用户消息", payload_kind=PayloadKind.TEXT,
        root_item_id="long-process-user", initial_execution_id="long-process-execution",
    )
    execution_id = str(accepted["initial_execution_id"])
    admission = saver.execution_admission(LONG_TURN_SESSION_ID, thread_id=long_owner.thread_id, execution_id=execution_id)
    with (session_thread_owner_scope(long_owner, langgraph_thread_id=long_owner.thread_id),
          execution_admission_scope(admission, langgraph_thread_id=long_owner.thread_id)):
        assembly = prepare(saver, key="long-process-turn-display")
    reasoning_items = tuple(boundary_item(
        item_id=f"long-process-{index}", semantic_kind=SemanticKind.REASONING, payload_kind=PayloadKind.TEXT,
        status=CanonicalItemStatus.COMPLETED, payload=f"单轮思考正文 {index}", turn_id=long_turn,
        projection_identity=ItemProjectionIdentity(model_call_id=assembly.model_call_id,
            block_id=f"long-process-block-{index}", block_index=index),
    ) for index in range(350))
    final = boundary_item(item_id="long-process-final", semantic_kind=SemanticKind.ASSISTANT_OUTPUT,
        payload_kind=PayloadKind.TEXT, status=CanonicalItemStatus.COMPLETED, payload="单轮跨页最终答复", turn_id=long_turn)
    saver.converge_execution(
        LONG_TURN_SESSION_ID, thread_id=long_owner.thread_id, turn_id=long_turn, execution_id=execution_id,
        items=(*reasoning_items, final), assembly_id=assembly.assembly_id, outcome="completed", turn_status="completed",
        final_item_id=final.item_id,
    )
    return fork_source_id


@pytest.fixture(scope="module")
def seeded_history_workspace(request: pytest.FixtureRequest) -> tuple[str, str]:
    project_root = Path.cwd().resolve()
    output_root = output_root_for_test(
        Path(request.node.fspath),
        test_layer="integration",
        project_root=project_root,
    )
    reset_gateway_persistent_state(workspace_root=output_root / "workspace")
    template = project_root / "tests/fixtures/workspaces/custom_tool_test_workspace"
    workspace_root = prepare_test_workspace(
        workspace_root=output_root / "workspace",
        template_root=template,
        template_items=custom_tool_workspace_template_copy_paths(template),
        shared_skill_root=project_root / "resources" / "skills",
    )
    # 为长历史浏览器场景在副本上生成逐轮工具调用数据。
    with fixture_catalog_scope():
        fork_source_id = asyncio.run(seed_long_rollout_history(workspace_root))
    return str(workspace_root), fork_source_id


@pytest.fixture(scope="module")
def integration_workspace_root_path(seeded_history_workspace: tuple[str, str]) -> str:
    return seeded_history_workspace[0]


@pytest.fixture(scope="module")
def history_backyard_home(request: pytest.FixtureRequest, prepared_developer_tools_package: Path) -> Path:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    seed_developer_tools_package(prepared_developer_tools_package, home)
    return home


@pytest.fixture(scope="module")
def browser_backend(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_workspace_config_path: str,
    history_backyard_home: Path,
) -> Generator[tuple[str, Path, ModelStreamReplay], None, None]:
    port_block = integration_ports_for_file(Path(request.node.fspath))
    workspace_root = Path(integration_workspace_root_path).resolve()
    assert Path(integration_workspace_config_path).is_file()
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with model_stream_replay(
        context.run_root / "artifacts", runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="read-only-128-turn-progressive-history",
    ) as replay:
        backend = start_backend_process(
            workspace_root=str(workspace_root),
            port=port_block.port(0),
            log_name="rollout-history-browser-backend",
            asgi_app="tests.support.e2e_control.backend_app:app",
            backyard_home=history_backyard_home,
            env_overrides={
                **replay.environment,
                "BACKYARD_GATEWAY_URL": f"http://127.0.0.1:{port_block.port(20)}",
            },
        )
        try:
            yield f"http://127.0.0.1:{backend.port}", workspace_root, replay
        finally:
            close_backend_process(backend)
        assert list(replay.artifacts.glob("*.json")) == [], "只读长历史不得分配模型调用"
        assert not any(event["phase"] == "agent.graph.compiled" for event in replay.control.events), "只读长历史不得物化graph"


@pytest.fixture
async def browser_backend_client(
    browser_backend: tuple[str, Path, ModelStreamReplay],
) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=browser_backend[0],
        headers={"X-Local-Token": "local-dev-token", "X-Backyard-Workspace-Id": read_workspace_id(browser_backend[1])},
        timeout=60,
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["progressive-history", "long-process-window"])
async def test_rollout_history_around_loading_real_web_chain(
    request: pytest.FixtureRequest,
    browser_backend: tuple[str, Path, ModelStreamReplay],
    browser_backend_client: httpx.AsyncClient,
    integration_workspace_root_path: str,
    web_workbench_assets: Path,
    history_backyard_home: Path,
    prepared_developer_tools_package: Path,
    scenario: str,
    seeded_history_workspace: tuple[str, str],
) -> None:
    project_root = Path.cwd().resolve()
    chromium_path = (
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
        or shutil.which("google-chrome")
    )
    if chromium_path is None:
        pytest.fail("Rollout 历史浏览器集成需要 Chromium")

    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    session_id = STATIC_LONG_SESSION_ID
    _, fork_source_id = seeded_history_workspace
    sessions_dir = Path(integration_workspace_root_path) / ".bkyd" / "sessions"
    resolver = get_session_path_resolver(sessions_dir)
    static_rollout_root = (
        resolver.resolve_thread_node(session_id, resolver.main_thread_id(session_id))
        / "rollout"
    )
    rollout_path = static_rollout_root / "rollout.jsonl"
    assert rollout_path.is_file()
    assert not list(static_rollout_root.glob("segment-*.jsonl"))
    item_records = [
        json.loads(line)
        for line in rollout_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    tool_call_records = [
        record
        for record in item_records
        if record.get("record_type") == "item"
        and record.get("semantic_kind") == "tool_call"
    ]
    tool_result_records = [
        record
        for record in item_records
        if record.get("record_type") == "item"
        and record.get("semantic_kind") == "tool_result"
    ]
    final_text_records = [
        record
        for record in item_records
        if record.get("record_type") == "item"
        and record.get("semantic_kind") == "assistant_output"
        and record.get("payload_kind") == "text"
        and record.get("status") == "completed"
    ]
    assert len(tool_call_records) == 128
    assert len(tool_result_records) == 16
    assert len(final_text_records) == 16
    for record in tool_call_records:
        assert "payload_ref" not in record
        payload = record["payload"]
        call = payload
        assert call["name"] == LONG_SESSION_TOOL_NAME
        assert call["tool_call_id"] == f"model-call-{record['turn_id']}:tool-call:{LONG_SESSION_TOOL_CALL_ID}"
        arguments = call["args"]
        arguments_json = json.dumps(arguments, ensure_ascii=False)
        marker = arguments["arguments"]["marker"]
        assert marker == f"turn-{int(record['turn_id'].removeprefix('job-')):04d}"
        assert arguments["arguments"]["query_context"].startswith(
            f"LARGE_CALL {marker}_BEGIN"
        )
        # 大参数只放在被断言精确长度的轮次；其余轮次保持结构一致的短参数。
        if int(record["turn_id"].removeprefix("job-")) in LARGE_ARGUMENT_TURNS:
            assert len(arguments_json) == LONG_SESSION_LARGE_JSON_LENGTH
        else:
            assert len(arguments_json) < LONG_SESSION_LARGE_JSON_LENGTH
    for record in tool_result_records:
        marker = f"turn-{int(record['turn_id'].removeprefix('job-')):04d}"
        content = record["payload"]["content"]
        assert content.startswith(f"LARGE_RESULT {marker}_BEGIN")
        if int(record["turn_id"].removeprefix("job-")) in LARGE_ARGUMENT_TURNS:
            assert len(content) == LONG_SESSION_LARGE_JSON_LENGTH
    for record in final_text_records:
        assert record["payload"] == LONG_SESSION_FINAL_TEXT
    session_response = await browser_backend_client.get(
        f"/api/v1/sessions/{session_id}"
    )
    assert session_response.status_code == 200, session_response.text
    port_block = integration_ports_for_file(Path(request.node.fspath))
    gateway = start_gateway_process(
        workspace_root=Path(browser_backend[1]),
        default_backend_url=browser_backend[0],
        port=port_block.port(20),
        artifacts_dir=context.artifacts_dir / "gateway",
        backyard_home=history_backyard_home,
        extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)},
    )
    artifacts = context.artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    sources = (
        "app/services/infrastructure/rollout_context/storage/catalog/turn_projection_reads.py",
        "app/services/infrastructure/rollout_context/storage/migrations/history/turn_activity_coordinates.sql",
        "app/services/infrastructure/rollout_context/storage/migrations/history/activity_coordinates.sql",
        "src/clients/web/src/components/chat/useTranscriptNavigation.ts",
        "src/clients/web/src/components/chat/useTranscriptVirtualScroller.ts",
        "src/clients/web/src/components/chat/turn/TurnActivitySummary.tsx",
        "src/clients/web/src/components/panels/ChatPanel.tsx",
        "tests/integration/clients/web/rollout_history_progressive_loading.mjs",
        "tests/integration/clients/web/rollout_process_window.mjs",
    )
    (artifacts / "scenario-source.json").write_text(json.dumps({
        "model_mode":"canonical_history_fixture_without_model_requests",
        "asset_source":"tests/fixtures/workspaces/default_test_workspace + _seed_long_session canonical writer",
        "turns":128,
        "internal_execution_items": 10_000,
        "sources":{name:hashlib.sha256((project_root / name).read_bytes()).hexdigest() for name in sources},
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result_path = artifacts / "rollout-history-progressive-result.json"
    screenshot_path = artifacts / "rollout-history-progressive-failure.png"
    result_path.unlink(missing_ok=True)
    screenshot_path.unlink(missing_ok=True)
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS,
            timeout=60,
        ) as client:
            workspaces = await client.get("/api/gateway/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            owner = workspaces.json()["data"]["active_workspace"]
            workspace_id = owner["workspace_id"]
            gateway_id = owner["gateway_id"]
            assert workspace_id == read_workspace_id(browser_backend[1])
            if scenario == "progressive-history":
                # Fork 来源同时枚举终端和浏览器资源，复用完整的真实插件装具。
                await enable_developer_tools_plugins(
                    client, gateway_id=gateway_id, workspace_id=workspace_id,
                    package_version=prepared_developer_tools_package.name, plugin_ids=("terminal", "browser"),
                )
                source_point = await client.get(
                    f"/api/v1/sessions/{fork_source_id}/fork-source-point",
                    headers={"X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Workspace-Id": workspace_id},
                )
                assert source_point.status_code == 200, source_point.text
            internal_page = await client.post(
                f"/api/v1/sessions/{INTERNAL_SESSION_ID}/threads/{resolver.main_thread_id(INTERNAL_SESSION_ID)}/history",
                headers={"X-Backyard-Target-Gateway-Id": gateway_id, "X-Backyard-Workspace-Id": workspace_id},
                json={"direction": "tail"},
            )
            assert internal_page.status_code == 200, internal_page.text
            internal_parts = internal_page.json()["data"]["internal_executions"][0]["response_items"]
            reasoning = [part for part in internal_parts if part["kind"] == "reasoning"]
            assert len(reasoning) == 256
            assert reasoning[0]["source"]["activity_group_item_id"] == "internal-browser-0"
            assert all(part["source"]["item_id"] != "internal-browser-0" for part in reasoning)

        environment = os.environ.copy()
        environment.update(
            {
                "BACKYARD_BROWSER_BASE_URL": f"http://127.0.0.1:{gateway.port}",
                "BACKYARD_BROWSER_WORKSPACE_ID": workspace_id,
                "BACKYARD_BROWSER_SESSION_ID": session_id,
                "BACKYARD_BROWSER_INTERNAL_OWNER": json.dumps({"sessionId":INTERNAL_SESSION_ID,"threadId":resolver.main_thread_id(INTERNAL_SESSION_ID)}),
                "BACKYARD_BROWSER_LONG_TURN_OWNER": json.dumps({
                    "sessionId": LONG_TURN_SESSION_ID, "threadId": resolver.main_thread_id(LONG_TURN_SESSION_ID),
                }),
                "BACKYARD_BROWSER_FORK_OWNER": json.dumps({"sessionId":fork_source_id,"threadId":resolver.main_thread_id(fork_source_id)}),
                "BACKYARD_BROWSER_OWNER": json.dumps({
                    "workspaceId": workspace_id, "gatewayId": gateway_id,
                    "sessionId": session_id, "threadId": resolver.main_thread_id(session_id),
                }),
                "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
                "BACKYARD_BROWSER_SCREENSHOT_PATH": str(screenshot_path),
                "BACKYARD_BROWSER_CDP_PORT": str(integration_ports_for_file(context.test_file).port("contrast-cdp")),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium_path,
            }
        )
        with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary_environment:
            environment.update(temporary_environment)
            browser_result = await asyncio.to_thread(
                subprocess.run,
                [
                    "bun",
                    "tests/integration/clients/web/" + (
                        "rollout_process_window.mjs" if scenario == "long-process-window"
                        else "rollout_history_progressive_loading.mjs"
                    ),
                ],
                cwd=project_root,
                env=environment,
                capture_output=True,
                text=True,
                timeout=240,
                check=False,
            )
        (artifacts / "browser.stdout.log").write_text(browser_result.stdout)
        (artifacts / "browser.stderr.log").write_text(browser_result.stderr)
        (artifacts / "browser-process.json").write_text(json.dumps({"exit_code": browser_result.returncode}) + "\n")
        assert browser_result.returncode == 0, (
            "rollout 历史浏览器集成失败:\n"
            f"stdout:\n{browser_result.stdout}\n"
            f"stderr:\n{browser_result.stderr}\n"
            f"结果: {result_path}\n截图: {screenshot_path}"
        )
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if scenario == "long-process-window":
            assert result["stage"] == "long-process-complete"
            assert result["pageErrors"] == []
            return
        assert result["defaultProjectionSafe"] is True
        assert result["detailProjectionSafe"] is True
        assert result["canonicalMixedMessageRestored"] is True
        assert result["responseCopyInContextMenu"] is True
        assert result["boundarySummaryWithoutToolbar"] is True
        assert result["toolDetailsLoaded"] is True
        assert result["largeToolSummarySafe"] is True
        assert result["largeToolDetailsBounded"] is True
        assert result["aroundOrdinals"] == list(range(61, 68))
        assert result["aroundCursorsPresent"] is True
        assert result["aroundBidirectionalSafe"] is True
        assert result["beforeOrdinals"][:3] == [
            [121, 122, 123],
            [118, 119, 120],
            [115, 116, 117],
        ]
        assert len(result["beforeOrdinals"]) == 20
        assert result["latestWindowRestored"] is True
        assert result["outlinePreviewCancelled"] is True
        assert len(result["appendPages"]) == 20
        assert [sample["ordinals"] for sample in result["appendPages"]] == [
            list(range(first, first + 3)) for first in range(36, 94, 3)
        ]
        assert all(sample["layout"]["restored"] and sample["renderAndAnchorMs"] <= 200
                   for sample in result["appendPages"])
        assert len(result["historyRequestSamplesMs"]) == 20
        # SQLite reader 本身远低于该值；这里约束完整浏览器/Gateway 链路，
        # 不把前端渲染预算误当成数据库耗时。
        assert result["historyRequestP95Ms"] < 200
        # 首次真实浏览器 prepend 包含 Virtuoso 首次布局和 Gateway 冷路径；
        # 热路径 API p95 仍由上面的 200ms 断言约束。
        assert result["browserPrependMs"] < 500
        assert result["readingRestored"] is True
        assert result["collapsedReadingRestored"] is True
        assert result["crossPageGroupIdentity"] is True
        assert len(result["independentSessions"]) == 6
        assert result["childAndInternal"] is True
        assert result["explicitLocationCancellation"] is True
        assert result["extremeLayout"]["width"] <= 320
        assert len(result["cachedDisclosures"]) == 20
        assert len(result["networkDisclosures"]) == 20
        assert result["disclosurePerformance"]["cached"]["maxMs"] <= 200
        assert result["disclosurePerformance"]["network"]["p95Ms"] <= 500
        assert result["disclosurePerformance"]["network"]["maxMs"] <= 1500
        assert result["firstReadMs"] <= 3000
        assert result["noPageErrors"] is True
    finally:
        close_gateway_process(gateway)
