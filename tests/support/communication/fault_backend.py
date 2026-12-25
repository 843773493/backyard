"""进程外 harness 的通信 admission 屏障；不替换任何生产返回值或持久 owner。"""

from __future__ import annotations

import asyncio
import json
import os
import traceback
from dataclasses import asdict
from pathlib import Path

from app.domain.itemized.execution_queue import ComposerQueueReceipt
from app.main import app
from app.services.business.communication.ledger import CommunicationLedgerService
from app.services.infrastructure.gateway_communication_client import (
    GatewayCommunicationClient,
)
from app.services.mapping.itemized import carrier_dedup
from app.services.orchestration import runtime_source_dispatcher
from app.services.orchestration.communication.inbox_admission_worker import (
    InboxAdmissionTarget,
)
from app.services.orchestration.communication.service import SessionCommunicationService

_bind = SessionCommunicationService._bind
_outgoing = CommunicationLedgerService.admit_outgoing_send
_operation = GatewayCommunicationClient.operation
_observe_source = runtime_source_dispatcher.observe_phase


async def _pause(stage: str, value: object) -> None:
    directory = Path(os.environ["BACKYARD_TEST_COMMUNICATION_BARRIER_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ("barrier-" + stage + ".json")).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    await asyncio.Event().wait()


async def _before_source(self: SessionCommunicationService, target: InboxAdmissionTarget) -> ComposerQueueReceipt:
    directory = Path(os.environ["BACKYARD_TEST_COMMUNICATION_BARRIER_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "before-source.json").write_text(json.dumps(asdict(target.inbox), ensure_ascii=False, indent=2) + "\n")
    # 此处位于原 inbox claim 与 Thread 输入受理之间；父进程读取后硬杀。
    await asyncio.Event().wait()
    return await _bind(self, target)


async def _after_outbox(self: CommunicationLedgerService, **kwargs):
    result = await _outgoing(self, **kwargs)
    outbox = self._store.get_communication_outbox(kwargs["request"].send_operation_id)
    await _pause("after_outbox", asdict(outbox))
    return result


async def _after_receipt(self: GatewayCommunicationClient, **kwargs):
    result = await _operation(self, **kwargs)
    if kwargs["operation"] in {"send", "reply"}:
        # 真实 target 已提交 acceptance、原 HTTP response 已回源，但 source 尚未写 receipt。
        await _pause("after_receipt", {"communication_id": result["communication_id"], "receipt": result})
    return result


async def _before_ack(self: SessionCommunicationService, target: InboxAdmissionTarget) -> ComposerQueueReceipt:
    receipt = await _bind(self, target)
    inbox = target.inbox
    current = self._saver.composer_queue_receipt(inbox.session_id, inbox.target_thread_id, receipt.operation_id)
    assert current is not None
    await _pause("before_ack", {"communication_id": inbox.communication_id, "input": asdict(current)})
    return receipt


async def _after_input(operation_id: str, phase: str, **kwargs):
    if phase == "communication.inbox.input_received":
        await _pause("after_input", {"communication_id": operation_id})
    await _observe_source(operation_id, phase, **kwargs)


if os.environ.get("BACKYARD_TEST_COMMUNICATION_BARRIER_DIR"):
    stage = os.environ.get("BACKYARD_TEST_COMMUNICATION_BARRIER_STAGE", "before_source")
    if stage == "before_source":
        SessionCommunicationService._bind = _before_source
    elif stage == "after_outbox":
        CommunicationLedgerService.admit_outgoing_send = _after_outbox
    elif stage == "after_receipt":
        GatewayCommunicationClient.operation = _after_receipt
        # 同进程承载 source/target；目标停在 acceptance，避免混入运行中 Job 的崩溃窗口。
        SessionCommunicationService._bind = _before_source
    elif stage == "before_ack":
        SessionCommunicationService._bind = _before_ack
    elif stage == "after_input":
        runtime_source_dispatcher.observe_phase = _after_input
    else:
        raise ValueError(f"未知通信崩溃屏障: {stage}")

_dedup = carrier_dedup.superseded_tool_group_item_ids


def _trace_dedup(items):
    directory = Path(os.environ["BACKYARD_TEST_COMMUNICATION_TRACE_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "carrier-observations.jsonl").open("a") as stream:
        stream.write(json.dumps({"callers": traceback.format_stack(limit=12), "items": [item.to_dict() for item in items]}, ensure_ascii=False) + "\n")
    try:
        return _dedup(items)
    except ValueError:
        (directory / "carrier-failure.json").write_text(json.dumps({
            "traceback": traceback.format_exc(), "callers": traceback.format_stack(limit=15),
            "items": [item.to_dict() for item in items],
        }, ensure_ascii=False, indent=2) + "\n")
        raise


if os.environ.get("BACKYARD_TEST_COMMUNICATION_TRACE_DIR"):
    carrier_dedup.superseded_tool_group_item_ids = _trace_dedup

__all__ = ["app"]
