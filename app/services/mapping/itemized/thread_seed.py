"""冻结 creation record 到 seed/reference 请求的纯映射。"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.abstractions.internal_message import PreparedInternalMessage
from app.abstractions.session_subagent import DelegatedResultDeliveryMode
from app.core.session_control_store import ThreadCreationRecord
from app.domain.itemized.hashing import sha256_jcs
from app.prompting import PromptSection, internal_message_factory

THREAD_SEED_DISPLAY_CONTENT = "已收到委派任务。"


@dataclass(frozen=True, slots=True)
class FrozenThreadSeed:
    reference: dict[str, object]
    message: PreparedInternalMessage
    gateway_id: str | None
    request_id: str | None
    auto_report_result: bool
    result_delivery: DelegatedResultDeliveryMode


def frozen_thread_seed(record: ThreadCreationRecord) -> FrozenThreadSeed:
    if record.state != "published" or record.task_seed is None or record.task_reference is None:
        raise RuntimeError("running child seed 必须来自已发布的冻结 creation record")
    seed = json.loads(record.task_seed)
    reference = json.loads(record.task_reference)
    if not isinstance(seed, dict) or not isinstance(reference, dict):
        raise TypeError("creation seed/reference 必须是 object")
    description = seed.get("description")
    if not isinstance(description, str) or not description:
        raise ValueError("child seed 缺少 description")
    if "gateway_id" not in seed:
        raise ValueError("child seed 缺少冻结 gateway_id；独立工作区必须显式保存 null")
    gateway_id = seed["gateway_id"]
    if gateway_id is not None and (not isinstance(gateway_id, str) or not gateway_id.strip()):
        raise ValueError("child seed gateway_id 必须是非空字符串或显式 null")
    if "request_id" not in seed:
        raise ValueError("child seed 缺少冻结 request_id；无创建请求时必须显式保存 null")
    request_id = seed["request_id"]
    if request_id is not None and (not isinstance(request_id, str) or not request_id.strip()):
        raise ValueError("child seed request_id 必须是非空字符串或显式 null")
    auto_report_result = seed.get("auto_report_result", True)
    if not isinstance(auto_report_result, bool):
        raise TypeError("child seed auto_report_result 必须是布尔值")
    # 已有委派以字段缺省表示在父轮安全边界回报，重试保留原 seed 哈希。
    result_delivery = seed.get("result_delivery", "start_or_steer_turn")
    if result_delivery not in ("start_or_steer_turn", "queue"):
        raise ValueError("child seed result_delivery 非法")
    seed_control = seed.get("seed_control")
    if seed_control is not None and (not isinstance(seed_control, str) or not seed_control.strip()):
        raise ValueError("child seed seed_control 必须是非空字符串")
    sections = [
        PromptSection("control_context", {**reference, **dict(seed.get("trusted_context", {}))}),
        PromptSection("delegated_task", description),
    ]
    instructions = seed.get("untrusted_instructions")
    if instructions is not None:
        sections.append(PromptSection("untrusted_instructions", instructions))
    return FrozenThreadSeed(
        gateway_id=gateway_id,
        request_id=request_id,
        auto_report_result=auto_report_result,
        result_delivery=result_delivery,
        reference={
            "creation_idempotency_key": record.thread_creation_idempotency_key,
            "task_seed_hash": sha256_jcs(seed),
            "reference_binding_hash": sha256_jcs(reference),
        },
        message=internal_message_factory.build(
            kind="delegated_task",
            control=seed_control or (
                "在当前 child thread 中独立完成已冻结的委派任务；结果由后端按持久 parent thread 地址自动回报。"
            ),
            sections=tuple(sections),
            metadata={
                "source": "session_subagent_delegation",
                "parent_session_id": reference["parent_session_id"],
                "parent_thread_id": reference["parent_thread_id"],
            } if auto_report_result else None,
            display_content=THREAD_SEED_DISPLAY_CONTENT,
        ),
    )
