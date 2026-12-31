"""在独立进程中运行一个可被测试强制终止的 Provider 消费者。"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from threading import Event

from langchain_core.messages import AIMessageChunk, HumanMessage
from langgraph.checkpoint.base import empty_checkpoint

from app.agents.providers.wire_finalize import (
    chat_wire_params,
    chat_wire_profile,
    responses_wire_params,
    responses_wire_profile,
)
from app.agents.sealed_assembly_dispatch import sealed_assembly_dispatch_scope
from app.core.checkpoint_config import build_checkpoint_config
from app.core.execution_admission_context import execution_admission_scope
from app.core.identifier import create_uuid_hex
from app.core.model_delta_context import (
    reset_current_model_delta_sink,
    set_current_model_delta_sink,
)
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_thread_context import session_thread_owner_scope
from app.core.turn_execution_scope import (
    TurnExecutionScope,
    reset_current_turn_execution_scope,
    set_current_turn_execution_scope,
)
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionTerminalResult,
)
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.services.infrastructure.message_stream_store import MessageStreamStore
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceOwnerKey,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.orchestration.execution.model_call import ExecutionModelCallAdapter
from app.services.orchestration.message_stream.runtime import MessageStreamRuntime
from tests.support.model_stream.frozen_provider import create_frozen_provider_activation
from tests.support.model_stream.replay_provider import replay_provider
from tests.support.session_catalog_owner import fixture_catalog_scope


def _observe_phase(phase: str) -> None:
    """只记录启动阶段和时钟，便于定位尚未产生 delta 的独立 worker。"""
    print(
        f"model-stream-crash-worker phase={phase} monotonic={time.monotonic():.6f}",
        file=sys.stderr,
        flush=True,
    )


class _ReadyDeltaSink:
    """在真实思考片段进入活动投影后只向测试进程传递流身份。"""

    def __init__(self, runtime: MessageStreamRuntime, ready_path: Path) -> None:
        self._runtime = runtime
        self._ready_path = ready_path
        self._marked = False

    async def accept_message_chunk(
        self,
        chunk: AIMessageChunk,
        *,
        model_call_id: str | None = None,
    ) -> None:
        await self._runtime.accept_message_chunk(
            chunk,
            model_call_id=model_call_id,
        )
        if not self._marked:
            writer = self._runtime.writer
            assert writer is not None
            snapshot = await writer.snapshot()
            if not any(block.get("carrier_type") in {"reasoning", "reasoning_content", "thinking"}
                       and block.get("text") for block in snapshot["payload"]["blocks"]):
                return
            pending = self._ready_path.with_suffix(".tmp")
            pending.write_text(writer.turn_stream_id, encoding="utf-8")
            pending.replace(self._ready_path)
            self._marked = True
            _observe_phase("first_delta_visible")


async def _run_with_catalog_owner(args: argparse.Namespace) -> None:
    sessions_root = Path(args.sessions_root)
    resolver = get_session_path_resolver(sessions_root)
    if not isinstance(resolver, SessionCatalogPathResolver):
        raise TypeError(
            "崩溃 worker 要求 SQLite catalog resolver: "
            f"sessions_root={args.sessions_root}"
        )
    resolver.initialize()
    _observe_phase("catalog_ready")
    thread_id = resolver.main_thread_id(args.session_id)
    if args.recover:
        class RecoveryBarrierStore(MessageStreamStore):
            async def mirror_terminal_result(
                self, turn_stream_id: str, admission: ExecutionAdmission, terminal: ExecutionTerminalResult,
                *, display_gap: bool = False,
            ) -> None:
                assert admission.turn_id == args.turn_id and terminal.outcome == "execution_lost"
                _observe_phase("terminal_committed_before_display")
                marker = Path(args.ready_path)
                pending = marker.with_suffix(".tmp")
                pending.write_text(str(terminal.commit_id), encoding="utf-8")
                pending.replace(marker)
                await asyncio.Event().wait()

        with RolloutCheckpointSaver(sessions_root) as saver:
            await RecoveryBarrierStore(path_resolver=resolver).reconcile_thread(
                args.session_id, thread_id, terminal_status_writer=saver,
            )
        raise AssertionError("恢复未经过执行丢失镜像边界")
    store = MessageStreamStore(path_resolver=resolver)
    saver = RolloutCheckpointSaver(sessions_root)
    job_id = f"job_{args.turn_id}"
    ingress_id = create_uuid_hex()
    accepted = saver.accept_turn(
        args.session_id,
        thread_id=thread_id,
        accepted_ingress_id=ingress_id,
        acceptance_idempotency_key=f"{args.turn_id}:accept",
        job_id=job_id,
        admission_idempotency_key=f"{args.turn_id}:admission",
        payload="测试后端崩溃恢复",
        turn_id=args.turn_id,
        root_item_id=f"item-{ingress_id}",
    )
    admission = saver.execution_admission(
        args.session_id,
        thread_id=thread_id,
        execution_id=str(accepted["initial_execution_id"]),
    )
    _observe_phase("admission_ready")
    owner = MutationIntentOwner(args.session_id, thread_id)
    ingress_message = HumanMessage(content="测试后端崩溃恢复", id=ingress_id)
    ingress_message.response_metadata["turn_id"] = args.turn_id
    writer = await store.open(
        thread_id=thread_id,
        session_id=args.session_id,
        turn_id=str(accepted["turn_id"]),
        job_id=job_id,
    )
    runtime = MessageStreamRuntime(writer)
    _observe_phase("stream_opened")
    scope = TurnExecutionScope(writer.turn_stream_id)
    scope_token = set_current_turn_execution_scope(scope)
    sink_token = set_current_model_delta_sink(
        _ReadyDeltaSink(runtime, Path(args.ready_path))
    )
    model = None
    try:
        model = replay_provider(args.provider, args.endpoint)
        is_responses = args.provider == "responses"
        profile = responses_wire_profile(model) if is_responses else chat_wire_profile(model)
        wire_params = (
            responses_wire_params(model, kwargs={})
            if is_responses
            else chat_wire_params(model, stop=None, kwargs={}, stream=True)
        )
        tool_set = ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=())
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": [ingress_message]}
        checkpoint["channel_versions"] = {"messages": "1"}
        plan_key = f"{args.turn_id}:assembly"
        activation_factory = create_frozen_provider_activation()
        with (
            session_thread_owner_scope(owner, langgraph_thread_id=thread_id),
            execution_admission_scope(admission, langgraph_thread_id=thread_id),
        ):
            saver.put(
                build_checkpoint_config(thread_id),
                checkpoint,
                {"source": "loop", "step": 1, "parents": {}},
                {"messages": "1"},
            )
            manager = ContextSourceManager(
                owner=ContextSourceOwnerKey(args.session_id, thread_id), control_state_port=saver,
            )

            def prepare(key: str):
                return saver.prepare_context_for_provider(
                    args.session_id, thread_id, turn_id=args.turn_id, execution_id=admission.execution_id,
                    plan_creation_idempotency_key=key, seal_idempotency_key=f"{key}:seal",
                    request_messages=[ingress_message], context_source_manager=manager,
                    tool_set_supplier=lambda: tool_set, provider_version=profile.identity(),
                    wire_profile=profile, wire_params=wire_params,
                    target_format="responses" if is_responses else "chat_completions",
                    **activation_factory(saver, plan_creation_idempotency_key=key),
                )

            async with saver.execution_connections(args.session_id, thread_id):
                assert await saver.aget_tuple(build_checkpoint_config(thread_id)) is not None
                # 先让接收端真正接收一份前驱，再阻塞后继的登记与采用。
                first = await asyncio.to_thread(prepare, f"{plan_key}:first")
                step = ExecutionModelCallAdapter(
                    checkpointer=saver, session_id=args.session_id, thread_id=thread_id,
                    job_id=job_id, checkpoint_ns="",
                )
                first_call = first["dispatch_ref"].callback_model_call_id
                await step.register(first_call, 1, args.provider)
                muted = set_current_model_delta_sink(None)
                try:
                    with sealed_assembly_dispatch_scope(
                        first["dispatch_ref"], first["snapshot"], resource_refs=first["resource_refs"],
                        provider_params=first["provider_params"], wire_request=first["wire_request"],
                        delivery=first["delivery"],
                    ):
                        async for _chunk in model.astream(first["messages"], tools=first["tools"] or None):
                            pass
                finally:
                    reset_current_model_delta_sink(muted)
                await step.update_outcome(first_call, "completed")
                await saver.flush_writes()
                queue = saver.active_writes()
                assert queue is not None
                gate = Event()
                try:
                    position = await queue.submit(gate.wait, retained=())
                    prepared = await asyncio.to_thread(prepare, plan_key)
                    snapshot = prepared["snapshot"]
                    assert queue.position > position and queue.selection.previous == snapshot
                    registration_base = queue.position
                    model_call_id = snapshot.model_call_id
                    await step.register(model_call_id, 2, args.provider)
                    assert queue.position > registration_base
                    _observe_phase("assembly_and_model_call_queued")
                    await runtime.start_model(model_call_id, args.provider)
                    _observe_phase("model_started")

                    with sealed_assembly_dispatch_scope(
                        prepared["dispatch_ref"], snapshot,
                        resource_refs=prepared["resource_refs"],
                        provider_params=prepared["provider_params"],
                        wire_request=prepared["wire_request"],
                        delivery=prepared["delivery"],
                    ):
                        async for _chunk in model.astream(
                            prepared["messages"], tools=prepared["tools"] or None,
                        ):
                            pass
                finally:
                    gate.set()
    finally:
        reset_current_model_delta_sink(sink_token)
        reset_current_turn_execution_scope(scope_token)
        await scope.close()
        if model is not None:
            await model.aclose()


async def _run(args: argparse.Namespace) -> None:
    with fixture_catalog_scope():
        await _run_with_catalog_owner(args)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--provider", choices=("chat", "responses"), required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--sessions-root", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--turn-id", required=True)
    parser.add_argument("--ready-path", required=True)
    args = parser.parse_args()
    _observe_phase("main_entered")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
