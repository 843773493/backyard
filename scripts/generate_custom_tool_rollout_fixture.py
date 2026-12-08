"""生成 custom_tool_test_workspace 使用的静态 rollout 历史 fixture。"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import uuid4

PROJECT_ROOT = Path.cwd().resolve()
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import CheckpointTuple, RunnableConfig, empty_checkpoint

from app.container import WorkspaceContainerRegistry
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import catalog_provider_scope, get_session_path_resolver
from app.core.resource_uri import thread_resource_uri
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_thread_context import session_thread_owner_scope
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.rollout_context.checkpoint.codec.message_channel import (
    checkpoint_messages,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.summary_compiler import (
    compaction_history_items,
)
from tests.harness.performance.record import stage
from tests.support.catalog_session_bundle import seed_catalog_session_bundle
from tests.support.model_stream.compaction_model import replay_compaction_model
from tests.support.model_stream.frozen_provider import (
    create_frozen_provider_activation,
    create_frozen_provider_prepare,
    frozen_provider_wire,
)
from tests.support.rollout.compaction_application import (
    generate_and_adopt_compaction_candidate,
)
from tests.support.rollout.fixture_output import commit_fixture_output

FIXTURE_VERSION: Final = 3
STATIC_LONG_SESSION_ID: Final = "ses_019c642bc2ec78718d0a296b3319d6df"
REAL_MODEL_SESSION_ID: Final = "ses_019c27f816b17ee394a67f9312bb669e"
LARGE_LONG_SESSION_ID: Final = "ses_019be55bdf8d715d8efbb8419fbc7cd7"
COMPACTION_SESSION_ID: Final = "ses_019c3afc2c2674a58a36a8a7b1ad0f8b"
TOOL_SESSION_ID: Final = "ses_019c46b09524769f8e70304bc6f23f31"
FORK_SESSION_ID: Final = "ses_019c29b9cf2e7c08858d95552eeb02e8"
MOCK_SESSION_IDS: Final = (
    STATIC_LONG_SESSION_ID,
    LARGE_LONG_SESSION_ID,
    COMPACTION_SESSION_ID,
    TOOL_SESSION_ID,
    FORK_SESSION_ID,
)
FIXTURE_SESSION_IDS: Final = (*MOCK_SESSION_IDS, REAL_MODEL_SESSION_ID)
BASE_TIME: Final = datetime(2026, 8, 1, tzinfo=UTC)
# 刻意生成超过 64 KiB 的单条 JSONL record，验证大 canonical message 仍以内联
# 形式保存；详情接口仍按当前 64 KiB 单项预算返回有界结果并标记 detail_truncated。
LARGE_TOOL_PAYLOAD_BYTES: Final = 64 * 1024

MANUAL_PROMPTS: Final = (
    "先帮我梳理这个工作区里自定义工具的调用入口，暂时不要修改文件。",
    "我想确认大输出工具的结果会不会把聊天历史撑得很大，请给出一个小规模验证方案。",
    "请检查浏览器控制工具的说明，告诉我怎样区分页面资源和普通文件。",
    "把最近一次工具调用的结果整理成适合团队评审的短摘要。",
    "我需要一个最小的 TypeScript 改动方案，先说明风险，再决定是否执行。",
    "请搜索工作区中和 session history 相关的配置，列出值得保留的字段。",
    "这个测试偶尔会慢，先帮我区分是 Gateway、SQLite 还是浏览器渲染造成的。",
    "请设计一个能覆盖 tool_call、tool_result 和最终响应的回归用例。",
    "我刚刚改了工具参数，帮我核对调用参数和返回值是否仍然配对。",
    "把这轮排查结论写成三条可以直接贴到 issue 里的 bullet。",
    "检查一下是否存在旧 checkpoint 目录，说明它和 rollout 的区别。",
    "最后请给我一个不依赖真实模型、但能验证前端历史投影的测试入口。",
)

TOPICS: Final = (
    "会话历史加载",
    "自定义工具说明",
    "SQLite 索引",
    "浏览器资源管理",
    "TypeScript 状态更新",
    "Gateway 路由",
    "测试隔离工作区",
    "上下文压缩",
)


def _checkpoint(
    checkpoint_id: str,
    messages: list[BaseMessage],
    *,
    channel_version: str,
) -> dict[str, object]:
    checkpoint = empty_checkpoint()
    checkpoint["id"] = checkpoint_id
    channel_values: dict[str, object] = {"messages": messages}
    checkpoint["channel_values"] = channel_values
    checkpoint["channel_versions"] = {"messages": channel_version}
    checkpoint["updated_channels"] = ["messages"]
    return checkpoint


def _stamp(turn_index: int) -> str:
    return (BASE_TIME + timedelta(minutes=turn_index)).isoformat()


def _metadata(
    turn_id: str,
    stamp: str,
    *,
    phase: str | None = None,
    provider_id: str | None = None,
) -> dict[str, object]:
    result: dict[str, object] = {
        "created_at": stamp,
        "updated_at": stamp,
        "message_metadata": {"turn_id": turn_id},
    }
    if phase is not None:
        result["phase"] = phase
    if provider_id is not None:
        result["provider_id"] = provider_id
    return result


def _large_payload(marker: str, size: int = LARGE_TOOL_PAYLOAD_BYTES) -> str:
    header = f"{marker}_BEGIN\n"
    footer = f"\n{marker}_END"
    if size <= len(header) + len(footer):
        raise ValueError("大工具 fixture payload 尺寸过小")
    line = f"{marker}|record=000000|status=ok|source=custom_tool_test_workspace\n"
    body_size = size - len(header) - len(footer)
    body = (line * ((body_size // len(line)) + 1))[:body_size]
    return f"{header}{body}{footer}"


def _large_tool_arguments(turn_index: int) -> dict[str, object]:
    marker = f"LARGE_CALL turn-{turn_index:04d}"
    return {
        "tool_name": "large_test_output",
        "arguments": {
            "lines": 768,
            "marker": f"turn-{turn_index:04d}",
            "output_bytes": LARGE_TOOL_PAYLOAD_BYTES,
            "query_context": _large_payload(marker),
        },
    }


def _large_tool_result(turn_index: int) -> str:
    return _large_payload(f"LARGE_RESULT turn-{turn_index:04d}")


def _tool_specs(
    turn_index: int,
    *,
    include_large_payload: bool,
) -> list[tuple[str, dict[str, object], str]]:
    fixture_path = f"fixture/{turn_index:04d}.json"
    mode = turn_index % 11
    if mode == 0:
        if not include_large_payload:
            return [
                (
                    "read_fixture",
                    {"path": fixture_path},
                    f"fixture result {turn_index}",
                )
            ]
        return [
            (
                "invoke_extension_tool",
                _large_tool_arguments(turn_index),
                _large_tool_result(turn_index),
            )
        ]
    if mode == 1:
        return [
            (
                "read_file",
                {"path": fixture_path, "line_start": 1, "line_end": 24},
                f"读取 {fixture_path}：包含 fixture turn {turn_index} 的示例内容。",
            ),
            (
                "search_workspace",
                {"query": "session history", "path": "src"},
                "在 src 中找到 3 处历史加载相关引用。",
            ),
        ]
    if mode == 2:
        return [
            (
                "apply_patch",
                {
                    "path": "src/history.ts",
                    "patch": "保留游标并在响应后恢复滚动锚点",
                },
                "补丁预览通过，尚未写入工作区。",
            )
        ]
    if mode == 3:
        return [
            (
                "invoke_extension_tool",
                {
                    "tool_name": "test_tool_2",
                    "arguments": {"value": f"history-check-{turn_index:04d}"},
                },
                "test_tool_2 返回结构化校验结果：ok=true。",
            )
        ]
    if mode == 4:
        return [
            (
                "run_tests",
                {"command": "bun test src/clients/web/src", "scope": "history"},
                "测试计划已生成：前端状态测试 271 项，其中历史分页相关 9 项。",
            )
        ]
    return [
        (
            "read_fixture",
            {"path": fixture_path},
            json.dumps(
                {"turn": turn_index, "result": f"fixture result {turn_index}"},
                ensure_ascii=False,
            ),
        )
    ]


def _turn_messages(
    turn_index: int,
    *,
    long_fixture: bool = False,
    provider_id: str | None = None,
    include_tool_calls: bool = True,
    include_large_payload: bool = False,
) -> list[BaseMessage]:
    # job-* 是 fixture 的稳定 Turn ID；真实 Job 身份由 accept_turn 单独提交。
    turn_id = f"job-{turn_index:04d}"
    stamp = _stamp(turn_index)
    topic = TOPICS[(turn_index - 1) % len(TOPICS)]
    user_text = (
        MANUAL_PROMPTS[turn_index - 1]
        if long_fixture and turn_index <= len(MANUAL_PROMPTS)
        else f"继续处理第 {turn_index} 轮的{topic}问题，并保留可复查的工具证据。"
    )
    messages: list[BaseMessage] = [
        HumanMessage(
            id=f"user-{turn_index:04d}",
            content=user_text,
            response_metadata=_metadata(turn_id, stamp, provider_id=provider_id),
        )
    ]
    if turn_index % 17 == 0:
        messages.append(
            AIMessage(
                id=f"internal-progress-{turn_index:04d}",
                content=f"内部进度：第 {turn_index} 轮已完成上下文路由和索引检查。",
                response_metadata={
                    **_metadata(
                        turn_id,
                        stamp,
                        phase="internal",
                        provider_id=provider_id,
                    ),
                    "internal": True,
                    "message_metadata": {
                        "turn_id": turn_id,
                        "internal": True,
                    },
                },
            )
        )
    tool_specs = (
        _tool_specs(turn_index, include_large_payload=include_large_payload)
        if include_tool_calls
        else []
    )
    if tool_specs:
        tool_calls = [
            {
                "name": tool_name,
                "args": args,
                "id": f"call-{turn_index:04d}-{call_index:02d}",
            }
            for call_index, (tool_name, args, _result) in enumerate(tool_specs, start=1)
        ]
        messages.append(
            AIMessage(
                id=f"assistant-tool-{turn_index:04d}",
                content=[
                    {
                        "type": "text",
                        "text": f"我先检查第 {turn_index} 轮的 {topic}，再给出结论。",
                    }
                ],
                tool_calls=tool_calls,
                response_metadata=_metadata(
                    turn_id,
                    stamp,
                    phase="tool_call",
                    provider_id=provider_id,
                ),
            )
        )
        for call_index, (tool_name, args, tool_result) in enumerate(
            tool_specs, start=1
        ):
            messages.append(
                ToolMessage(
                    id=f"tool-result-{turn_index:04d}-{call_index:02d}",
                    content=tool_result,
                    name=tool_name,
                    tool_call_id=f"call-{turn_index:04d}-{call_index:02d}",
                    response_metadata=_metadata(
                        turn_id,
                        stamp,
                        phase="tool_result",
                        provider_id=provider_id,
                    ),
                )
            )

    final_text = f"模型最终响应 {turn_index}：已完成{topic}的检查，保留了用户目标、工具证据和可执行的下一步。"
    if long_fixture and turn_index == 128:
        final_text = "模型最终响应 128"
    final_blocks: list[dict[str, object]] = []
    if turn_index % 2 == 0:
        final_blocks.append(
            {
                "type": "reasoning",
                "reasoning": f"普通模型思考摘要 {turn_index}",
            }
        )
    if turn_index % 3 == 0:
        final_blocks.append(
            {
                "type": "reasoning",
                "summary": [
                    {
                        "type": "summary_text",
                        "text": f"Provider 摘要 {turn_index}",
                    }
                ],
            }
        )
    if provider_id is not None and turn_index % 8 == 0:
        final_blocks.append(
            {
                "type": "reasoning_content",
                "reasoning_content": f"Provider 原始思考内容 {turn_index}",
            }
        )
    if provider_id is not None and turn_index % 10 == 0:
        final_blocks.append(
            {
                "type": "redacted_thinking",
                "data": f"encrypted-redacted-thinking-{turn_index:04d}",
            }
        )
    if turn_index % 4 == 0:
        encrypted_block = final_blocks[0] if final_blocks else {"type": "reasoning"}
        encrypted_block.setdefault("extras", {})
        extras = encrypted_block["extras"]
        if isinstance(extras, dict):
            extras["response_item"] = {
                "type": "reasoning",
                "encrypted_content": f"encrypted-reasoning-{turn_index:04d}",
            }
        if not final_blocks:
            final_blocks.append(encrypted_block)
    if long_fixture and turn_index == 128:
        final_blocks = [
            {
                "type": "reasoning",
                "reasoning": "普通模型思考摘要 128",
                "extras": {
                    "response_item": {
                        "type": "reasoning",
                        "encrypted_content": "encrypted-reasoning-0128",
                    }
                },
            },
            {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "Provider 摘要 128"}],
            },
        ]
    final_content: object = (
        [*final_blocks, {"type": "text", "text": final_text}]
        if final_blocks
        else final_text
    )
    messages.append(
        AIMessage(
            id=f"assistant-final-{turn_index:04d}",
            content=final_content,
            response_metadata=_metadata(
                turn_id,
                stamp,
                phase="final_answer",
                provider_id=provider_id,
            ),
        )
    )
    return messages


def _catalog_resolver(sessions_dir: Path) -> SessionCatalogPathResolver:
    """取得 fixture 专用的 SQLite catalog resolver。"""
    resolved_sessions = sessions_dir.expanduser().resolve()
    resolver = get_session_path_resolver(resolved_sessions)
    if not isinstance(resolver, SessionCatalogPathResolver):
        raise TypeError(
            "fixture 生成要求 SQLite catalog resolver: "
            f"sessions_root={resolved_sessions}"
        )
    return resolver


async def _compact_fixture(
    saver: RolloutCheckpointSaver, *, admission: ExecutionAdmission,
    config: RunnableConfig, candidate_id: str, artifacts_dir: Path,
    predecessor_candidate_id: str | None,
) -> CheckpointTuple:
    session_id, thread_id = admission.session_id, admission.thread_id
    with saver._context_reader.open_snapshot(session_id, thread_id, "") as snapshot:
        source_items = saver._storage.checkpoints.committed_context_items(
            snapshot, predecessor=None, include_pending_notices=False,
        )
    item_ids = tuple(item.item_id for item in compaction_history_items(source_items))
    async with replay_compaction_model(artifacts_dir / candidate_id) as model:
        _frozen, _result, adopted = await generate_and_adopt_compaction_candidate(
            saver, session_id=session_id, thread_id=thread_id,
            checkpoint_config=config, admission=admission, model=model,
            candidate_id=candidate_id, task_id=candidate_id, item_ids=item_ids,
            predecessor_candidate_id=predecessor_candidate_id,
        )
    return adopted


def _create_session(
    *,
    sessions_dir: Path,
    artifacts_dir: Path,
    session_id: str,
    title: str,
    turn_count: int,
    long_fixture: bool = False,
    compaction_points: tuple[int, ...] = (),
    fork_source: tuple[str, str] | None = None,
    checkpoint_each_turn: bool = False,
    real_provider_fixture: bool = False,
    sparse_tool_fixture: bool = False,
    large_tool_payloads: bool = False,
    checkpoint_prefix: str = "checkpoint",
) -> None:
    fixture_kind = "fork" if fork_source is not None else "normal"
    with stage("generator.session_bootstrap",
        session_id=session_id,
        fixture_kind=fixture_kind,
        turn_count=turn_count,
    ):
        bundle = seed_catalog_session_bundle(
            sessions_dir, session_id, title=title,
            current_agent_id="default", current_model_plan_id="default",
            session_kind="context_fork" if fork_source else "normal",
            context_source_session_id=fork_source[0] if fork_source else None,
            updated_at=datetime.fromisoformat(_stamp(0)),
        )
    thread_id = bundle.main_thread_id
    owner = MutationIntentOwner(session_id, thread_id)
    with session_thread_owner_scope(owner, langgraph_thread_id=thread_id):
        saver = RolloutCheckpointSaver(sessions_dir)
        prepare_execution = create_frozen_provider_prepare(
            frozen_provider_wire,
            create_frozen_provider_activation(),

        )
        if fork_source is not None:
            source_session_id, source_checkpoint_id = fork_source
            source_thread_id = saver._storage.storage.main_thread_id(source_session_id)
            source_owner = MutationIntentOwner(source_session_id, source_thread_id)
            with saver._storage.storage.read_connection(source_session_id, source_thread_id, "") as connection:
                source_view_id = connection.execute(
                    "SELECT view_id FROM checkpoints WHERE checkpoint_id=?", (source_checkpoint_id,),
                ).fetchone()[0]
                source_revision = connection.execute(
                    "SELECT history_view_revision FROM database_meta WHERE singleton_id=1",
                ).fetchone()[0]
                anchor_item_id = connection.execute(
                    "SELECT final_item_id FROM turn_records WHERE turn_id=?", (f"job-{turn_count:04d}",),
                ).fetchone()[0]
            with stage("generator.fork_total",
                session_id=session_id,
                fixture_kind="fork",
                turn_count=turn_count,
            ):
                with stage("generator.fork_preflight",
                    session_id=session_id,
                    fixture_kind="fork",
                    turn_count=turn_count,
                ):
                    point = asyncio.run(saver.forks.source.preflight_fork(
                        source_session_id=source_session_id, source_owner=source_owner,
                        mode="view_prefix_fork", source_view_id=source_view_id,
                        source_view_revision=source_revision, anchor_item_id=anchor_item_id,
                    ))
                # 分支示例必须经过同一冻结复制入口，不能用伪造 origin 冒充历史复制。
                with stage("generator.fork_copy",
                    session_id=session_id,
                    fixture_kind="fork",
                    turn_count=turn_count,
                ):
                    asyncio.run(saver.forks.afork(
                        source_session_id=source_session_id, target_session_id=session_id,
                        source_uri=thread_resource_uri(_catalog_resolver(sessions_dir).catalog_store.get_node(source_session_id).workspace_id,
                                                       source_session_id, source_thread_id),
                        source_owner=source_owner, target_owner=owner, mode="view_prefix_fork",
                        source_preflight=point, source_view_id=point.source_view_id,
                        source_view_revision=point.source_view_revision, anchor_item_id=point.anchor_item_id,
                    ))
            return
        config = build_checkpoint_config(thread_id)
        messages_version = None
        messages: list[BaseMessage] = []
        checkpoint_segment_start_turn = 1
        predecessor_candidate_id = None
        segment_has_internal_message = False
        segment_has_large_tool_payload = False
        checkpoint_ends = set(
            range(1, turn_count + 1)
            if checkpoint_each_turn
            else (*compaction_points, turn_count)
        )
        if any(end < 1 or end > turn_count for end in checkpoint_ends):
            raise ValueError(f"fixture checkpoint 边界非法: {sorted(checkpoint_ends)}")
        compaction_boundaries = set(compaction_points) | {turn_count}
        for turn_index in range(1, turn_count + 1):
            segment_has_internal_message |= turn_index % 17 == 0
            segment_has_large_tool_payload |= (
                large_tool_payloads and turn_index % 11 == 0
            )
            with stage("generator.normal_turn",
                session_id=session_id,
                fixture_kind="normal",
                turn_index=turn_index,
                turn_count=turn_count,
            ):
                provider_id = (
                    "handwritten_chat" if turn_index % 2 else "handwritten_responses"
                ) if real_provider_fixture else None
                latest_turn_messages = _turn_messages(
                    turn_index,
                    long_fixture=long_fixture,
                    provider_id=provider_id,
                    include_tool_calls=not sparse_tool_fixture or turn_index % 8 == 0,
                    include_large_payload=large_tool_payloads,
                )
                messages.extend(latest_turn_messages)
                turn_id = f"job-{turn_index:04d}"
                with stage("generator.accept_turn",
                    session_id=session_id,
                    turn_id=turn_id,
                    turn_index=turn_index,
                ):
                    accepted = saver.accept_turn(
                        session_id,
                        thread_id=thread_id,
                        accepted_ingress_id=f"ingress-{turn_index:04d}",
                        acceptance_idempotency_key=f"acceptance-{turn_index:04d}",
                        job_id=f"fixture-job-{turn_index:04d}",
                        admission_idempotency_key=f"admission-{turn_index:04d}",
                        payload=latest_turn_messages[0].content,
                        turn_id=turn_id,
                        root_item_id=f"item-user-{turn_index:04d}",
                        initial_execution_id=f"execution-{turn_index:04d}",
                    )
                with stage("generator.execution_admission",
                    session_id=session_id,
                    turn_id=turn_id,
                    turn_index=turn_index,
                ):
                    admission = saver.execution_admission(
                        session_id,
                        thread_id=thread_id,
                        execution_id=str(accepted["initial_execution_id"]),
                    )
                boundary = turn_index in checkpoint_ends
                compact = (
                    boundary
                    and checkpoint_segment_start_turn > 1
                    and turn_index in compaction_boundaries
                )
                checkpoint_id = (
                    f"{checkpoint_prefix}-{turn_index:04d}" if boundary
                    else f"{checkpoint_prefix}-ingress-{turn_index:04d}"
                )
                with execution_admission_scope(admission, langgraph_thread_id=thread_id):
                    with stage("generator.prepare_execution",
                        session_id=session_id,
                        turn_id=turn_id,
                        turn_index=turn_index,
                        execution_id=admission.execution_id,
                        plan_key=f"fixture-create:{turn_id}",
                    ):
                        prepare_execution(saver, key=f"fixture-create:{turn_id}")
                    with stage("generator.terminal_convergence",
                        session_id=session_id,
                        turn_id=turn_id,
                        turn_index=turn_index,
                    ):
                        # 本轮独立进度先于工具组提交；最终输出与终态只提交一次。
                        codec = LangChainMessageCodec()
                        for progress in latest_turn_messages[1:-1]:
                            if isinstance(progress, AIMessage) and not progress.tool_calls:
                                saver.append_items(
                                    session_id,
                                    codec.items_for_message(
                                        progress, item_sequence=1, message_id=progress.id,
                                        turn_id=turn_id, execution_id=admission.execution_id,
                                        timestamp=datetime.now(UTC).isoformat(),
                                    ),
                                    thread_id=thread_id,
                                )
                        commit_fixture_output(saver, messages=latest_turn_messages)
                    with stage("generator.saver_put",
                        session_id=session_id,
                        turn_id=turn_id,
                        turn_index=turn_index,
                    ):
                        messages_version = saver.get_next_version(messages_version, None)
                        checkpoint = _checkpoint(checkpoint_id, messages, channel_version=messages_version)
                        config = saver.put(
                            config,
                            checkpoint,
                            {
                                "source": "custom-tool-rollout-fixture",
                                "checkpoint_end_turn": turn_index,
                                "semantic_boundary": "initial",
                                "contains_internal_messages": segment_has_internal_message,
                                "contains_large_tool_payload": segment_has_large_tool_payload,
                                **({"provider_id": provider_id} if real_provider_fixture else {}),
                            },
                            checkpoint["channel_versions"],
                        )
                    if compact:
                        candidate_id = f"fixture-{session_id}-{turn_index:04d}"
                        with stage("generator.compaction", session_id=session_id, turn_index=turn_index):
                            adopted = asyncio.run(_compact_fixture(
                                saver, admission=admission, config=config, candidate_id=candidate_id,
                                artifacts_dir=artifacts_dir, predecessor_candidate_id=predecessor_candidate_id,
                            ))
                        config = adopted.config
                        messages_version = adopted.checkpoint["channel_versions"]["messages"]
                        # 后续 checkpoint 只接续已采用 selection，不把旧内存历史写回。
                        messages = checkpoint_messages(saver, adopted)
                        predecessor_candidate_id = candidate_id
                if turn_index in checkpoint_ends:
                    checkpoint_segment_start_turn = turn_index + 1
                    segment_has_internal_message = False
                    segment_has_large_tool_payload = False


def _write_fixture(
    workspace_root: Path,
    *,
    clean: bool,
    artifacts_dir: Path,
) -> None:
    if clean:
        for relative_path in (
            ".boxteam/checkpoints",
            ".boxteam/logs",
            ".boxteam/migrations",
            ".boxteam/state",
            ".boxteam/terminal-manager",
        ):
            target = workspace_root / relative_path
            if target.exists():
                shutil.rmtree(target)
    sessions_dir = workspace_root / ".boxteam" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    fixture_dir = workspace_root / "fixture"
    fixture_dir.mkdir(parents=True, exist_ok=True)
    for turn_index in range(1, 129):
        (fixture_dir / f"{turn_index:04d}.json").write_text(
            json.dumps(
                {
                    "fixture_turn": turn_index,
                    "topic": TOPICS[(turn_index - 1) % len(TOPICS)],
                    "purpose": "供历史工具调用回放读取的确定性工作区样本",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    resolver = _catalog_resolver(sessions_dir)
    if clean:
        # 只删除本生成器拥有的 canonical Session；边界会话由独立播种器管理。
        for session_id in FIXTURE_SESSION_IDS:
            try:
                resolver.catalog_store.get_node(session_id)
            except KeyError:
                continue
            asyncio.run(resolver.delete_subtree(idempotency_key=f"fixture-clean-{uuid4().hex}", root_node_id=session_id))
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=STATIC_LONG_SESSION_ID,
        title="自定义工具工作区：128 Turn 历史压测",
        turn_count=128,
        long_fixture=True,
        compaction_points=(64,),
        sparse_tool_fixture=True,

    )
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=REAL_MODEL_SESSION_ID,
        title="Provider reasoning carrier 128 Turn 压测",
        turn_count=128,
        long_fixture=True,
        compaction_points=(32, 64, 96),
        checkpoint_each_turn=True,
        real_provider_fixture=True,
        sparse_tool_fixture=True,
        large_tool_payloads=True,
        checkpoint_prefix="real-checkpoint",

    )
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=LARGE_LONG_SESSION_ID,
        title="大型工具调用：128 Turn 历史投影压测",
        turn_count=128,
        long_fixture=True,
        sparse_tool_fixture=True,

    )
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=COMPACTION_SESSION_ID,
        title="上下文压缩与摘要示例",
        turn_count=24,
        compaction_points=(8, 16),

    )
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=TOOL_SESSION_ID,
        title="多工具调用和大输出示例",
        turn_count=12,
        compaction_points=(6,),

    )
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=FORK_SESSION_ID,
        title="独立历史分支示例",
        turn_count=7,
        fork_source=(STATIC_LONG_SESSION_ID, "checkpoint-0064"),

    )
    migrations_dir = workspace_root / ".boxteam" / "migrations"
    if migrations_dir.exists():
        shutil.rmtree(migrations_dir)
    fixture_sessions: list[dict[str, object]] = [
        {
            "session_id": STATIC_LONG_SESSION_ID,
            "turn_count": 128,
            "title": "自定义工具工作区：128 Turn 历史压测（mock）",
            "kind": "deterministic_mock",
        },
        {
            "session_id": REAL_MODEL_SESSION_ID,
            "turn_count": 128,
            "title": "Provider reasoning carrier 128 Turn 压测",
            "kind": "canonical_provider_history",
        },
        {
            "session_id": LARGE_LONG_SESSION_ID,
            "turn_count": 128,
            "title": "大型工具调用：128 Turn 历史投影压测",
            "kind": "deterministic_mock",
        },
        {
            "session_id": COMPACTION_SESSION_ID,
            "turn_count": 24,
            "title": "上下文压缩与摘要示例",
            "kind": "deterministic_mock",
        },
        {
            "session_id": TOOL_SESSION_ID,
            "turn_count": 12,
            "title": "多工具调用和大输出示例",
            "kind": "deterministic_mock",
        },
        {
            "session_id": FORK_SESSION_ID,
            "turn_count": 7,
            "title": "独立历史分支示例",
            "kind": "deterministic_mock",
        },
    ]
    (workspace_root / "rollout-fixture.json").write_text(
        json.dumps(
            {
                "fixture_version": FIXTURE_VERSION,
                "description": "custom_tool_test_workspace 的 canonical rollout 历史 fixture",
                "history_semantics": [
                    "user_message",
                    "internal_message",
                    "reasoning",
                    "summary",
                    "encrypted_content",
                    "tool_call",
                    "tool_result",
                    "final_response",
                    "compaction_boundary",
                    "fork_origin",
                ],
                "large_tool_payload": {
                    "tool_name": "large_test_output",
                    "argument_bytes": LARGE_TOOL_PAYLOAD_BYTES,
                    "result_bytes": LARGE_TOOL_PAYLOAD_BYTES,
                    "stored_as": "inline JSONL record",
                    "detail_behavior": "bounded detail with detail_truncated",
                },
                "sessions": fixture_sessions,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _write_static_long_session(workspace_root: Path, *, artifacts_dir: Path) -> None:
    """只重建确定性 mock 长会话，不触碰真实模型会话。"""
    sessions_dir = workspace_root / ".boxteam" / "sessions"
    resolver = _catalog_resolver(sessions_dir)
    try:
        resolver.catalog_store.get_node(STATIC_LONG_SESSION_ID)
    except KeyError:
        pass
    else:
        asyncio.run(resolver.delete_subtree(idempotency_key=f"fixture-clean-{uuid4().hex}", root_node_id=STATIC_LONG_SESSION_ID))
    _create_session(
        sessions_dir=sessions_dir,
        artifacts_dir=artifacts_dir,
        session_id=STATIC_LONG_SESSION_ID,
        title="自定义工具工作区：128 Turn 历史压测（mock）",
        turn_count=128,
        long_fixture=True,
        compaction_points=(32, 64, 96),
    )


def generate_custom_tool_rollout_fixture(
    workspace_root: Path,
    *, artifacts_dir: Path,
) -> None:
    """在明确传入的工作区中重建 canonical 静态 Session 与 rollout。"""

    # TODO：完整427 Turn装具实测565.90秒；按原stage证据优化长历史prepare与SQLite增长，
    # 不缩减历史规模、不跳过真实候选采用，也不为测试引入另一套持久化写入链。
    registry = WorkspaceContainerRegistry(
        mounted_workspaces=MountedWorkspaceRegistry([
            MountedWorkspace(load_or_create_workspace_id(workspace_root), workspace_root)
        ]),
        project_root=Path.cwd(),
    )
    with (
        registry,
        catalog_provider_scope(registry),
        stage("generator.total",
            total_turns=427,
            normal_turns=420,
            fork_turns=7,
        ),
    ):
        _write_fixture(workspace_root, clean=True, artifacts_dir=artifacts_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts-dir", type=Path, required=True, help="模型回放及生成证据的输出目录")
    parser.add_argument(
        "--workspace",
        type=Path,
        required=True,
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="删除该资产目录中明确列出的旧运行时数据后重新生成 fixture",
    )
    parser.add_argument(
        "--only-large-session",
        action="store_true",
        help="只补生成独立的大型工具 128 Turn 会话，不覆盖现有资产",
    )
    parser.add_argument(
        "--only-static-long-session",
        action="store_true",
        help="只重建确定性 mock 128 Turn 会话，不触碰真实模型会话",
    )
    args = parser.parse_args()
    workspace_root = args.workspace.resolve()
    if not workspace_root.is_dir():
        raise FileNotFoundError(f"fixture 工作区不存在: {workspace_root}")
    registry = WorkspaceContainerRegistry(
        mounted_workspaces=MountedWorkspaceRegistry([
            MountedWorkspace(load_or_create_workspace_id(workspace_root), workspace_root)
        ]),
        project_root=Path.cwd(),
    )
    with registry, catalog_provider_scope(registry):
        if args.only_static_long_session:
            _write_static_long_session(workspace_root, artifacts_dir=args.artifacts_dir.resolve())
        elif args.only_large_session:
            sessions_dir = workspace_root / ".boxteam" / "sessions"
            resolver = _catalog_resolver(sessions_dir)
            try:
                resolver.catalog_store.get_node(LARGE_LONG_SESSION_ID)
            except KeyError:
                pass
            else:
                asyncio.run(resolver.delete_subtree(idempotency_key=f"fixture-clean-{uuid4().hex}", root_node_id=LARGE_LONG_SESSION_ID))
            _create_session(
                sessions_dir=sessions_dir,
                artifacts_dir=args.artifacts_dir.resolve(),
                session_id=LARGE_LONG_SESSION_ID,
                title="大型工具调用：128 Turn 历史投影压测",
                turn_count=128,
                long_fixture=True,
                compaction_points=(32, 64, 96),
            )
            manifest_path = workspace_root / "rollout-fixture.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            sessions = manifest.get("sessions")
            if isinstance(sessions, list) and not any(
                isinstance(item, dict) and item.get("session_id") == LARGE_LONG_SESSION_ID
                for item in sessions
            ):
                sessions.append(
                    {
                        "session_id": LARGE_LONG_SESSION_ID,
                        "turn_count": 128,
                        "title": "大型工具调用：128 Turn 历史投影压测",
                    }
                )
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
        else:
            _write_fixture(workspace_root, clean=args.clean, artifacts_dir=args.artifacts_dir.resolve())


if __name__ == "__main__":
    main()
