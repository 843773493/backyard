"""通道有限注册 flow 的状态转换、轮询、取消与保存。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from backyard_plugin_sdk.failures import failure_message

from app.core.failures import report_failure
from app.gateway.channels.values import channel_failure, parse_channel_deadline
from app.schemas.gateway.channels import (
    ChannelRegistrationFlowDTO,
    ChannelRegistrationFlowRequest,
    ChannelRegistrationReceiptDTO,
    ChannelRuntimeTarget,
    check_channel_credentials,
)
from app.services.infrastructure.config.state import ConfigConflictError

logger = logging.getLogger(__name__)

_MAX_RECENT_FLOWS = 64
_TERMINAL_FLOW_STATES = frozenset({"saved", "expired", "rejected", "cancelled", "failed"})
_CANCEL_FLOW_STATES = frozenset({"expired", "rejected", "cancelled", "failed"})


@dataclass(slots=True)
class _FlowRecord:
    flow: ChannelRegistrationFlowDTO
    target: ChannelRuntimeTarget
    account_id: str | None
    poll_task: asyncio.Task[None] | None = None


class ChannelRegistrationMixin:
    """直接复用 ChannelService 现有 owner 状态，不建立第二份 flow 事实。"""

    def _flow_owner(self, flow_id: str) -> _FlowRecord:
        record = self._flows.get(flow_id)
        if record is None:
            raise LookupError("通道注册 flow 不存在或已被实例退出结清")
        return record

    @staticmethod
    def _validate_flow_transition(
        previous: ChannelRegistrationFlowDTO | None,
        candidate: ChannelRegistrationFlowDTO,
    ) -> None:
        parse_channel_deadline(candidate.next_poll_at)
        parse_channel_deadline(candidate.expires_at)
        if candidate.status == "waiting" and candidate.next_action != "poll":
            raise ValueError("等待中的注册 flow 必须声明 poll")
        if candidate.status == "save_ready" and candidate.next_action != "confirm":
            raise ValueError("可保存的注册 flow 必须声明 confirm")
        if candidate.status in _TERMINAL_FLOW_STATES and candidate.next_action != "done":
            raise ValueError("注册 flow 终态必须声明 done")
        if previous is not None and (
            previous.flow_id != candidate.flow_id
            or previous.provider.stable_key != candidate.provider.stable_key
            or previous.registration_method != candidate.registration_method
        ):
            raise ValueError("插件注册 flow 身份在操作中发生变化")

    def _prune_flows(self) -> None:
        if len(self._flows) <= _MAX_RECENT_FLOWS:
            return
        terminal = [
            flow_id for flow_id, record in self._flows.items()
            if record.flow.status in _TERMINAL_FLOW_STATES and record.poll_task is None
        ]
        for flow_id in terminal[:max(0, len(self._flows) - _MAX_RECENT_FLOWS)]:
            self._flows.pop(flow_id, None)

    async def _cancel_flow_candidate(
        self,
        flow: ChannelRegistrationFlowDTO,
        target: ChannelRuntimeTarget,
    ) -> ChannelRegistrationFlowDTO:
        result = await self._require_runtime().registration_flow(
            target=target,
            action="cancel",
            flow_id=flow.flow_id,
        )
        self._validate_flow_transition(flow, result.flow)
        if result.flow.status not in _CANCEL_FLOW_STATES:
            raise ValueError("插件取消注册 flow 没有返回合法取消终态")
        return result.flow

    async def _mark_flow_failed(
        self,
        flow_id: str,
        *,
        code: str,
        message: str,
    ) -> None:
        async with self._lock:
            current = self._flows.get(flow_id)
            if current is None or current.flow.status in _TERMINAL_FLOW_STATES:
                return
            current.flow = current.flow.model_copy(update={
                "status": "failed",
                "next_action": "done",
                "failure": channel_failure(code, message),
            })
            self._touch()

    async def _fail_flow_and_release_candidate(
        self,
        flow: ChannelRegistrationFlowDTO,
        target: ChannelRuntimeTarget,
        *,
        code: str,
        error: Exception,
    ) -> None:
        message = failure_message(error)
        try:
            await self._cancel_flow_candidate(flow, target)
        except LookupError:
            # 原实例已失效，候选由原插件关闭结清。
            pass
        except asyncio.CancelledError:
            raise
        except Exception as release_error:  # noqa: BLE001 — 失败终态也必须显示候选释放失败。
            report_failure(
                release_error,
                detail="通道注册候选释放失败",
                diagnostic_logger=logger,
            )
            message += f"；候选释放失败: {failure_message(release_error)}"
        await self._mark_flow_failed(flow.flow_id, code=code, message=message)

    def _schedule_poll(self, record: _FlowRecord) -> None:
        if record.flow.status != "waiting" or record.flow.next_action != "poll":
            return
        if record.poll_task is not None:
            raise RuntimeError("注册 flow 已经持有 poll task")
        task = asyncio.create_task(
            self._poll_flow(record.flow.flow_id),
            name=f"channel-registration:{record.flow.flow_id}",
        )
        record.poll_task = task

        def finished(done: asyncio.Task[None]) -> None:
            current = self._flows.get(record.flow.flow_id)
            if current is not None and current.poll_task is done:
                current.poll_task = None
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                report_failure(error, detail="通道注册轮询任务异常退出", diagnostic_logger=logger)

        task.add_done_callback(finished)

    async def _poll_flow(self, flow_id: str) -> None:
        while True:
            async with self._lock:
                record = self._flow_owner(flow_id)
                flow = record.flow
                target = record.target
                if flow.status != "waiting" or flow.next_action != "poll":
                    return
                next_poll = parse_channel_deadline(flow.next_poll_at)
                expires = parse_channel_deadline(flow.expires_at)
            now = datetime.now(UTC)
            if expires is not None and now >= expires:
                try:
                    await self._cancel_flow_candidate(flow, target)
                except asyncio.CancelledError:
                    raise
                except Exception as error:  # noqa: BLE001 — 本地到期必须显式释放插件候选。
                    report_failure(error, detail="通道过期注册候选释放失败", diagnostic_logger=logger)
                    await self._mark_flow_failed(
                        flow_id,
                        code="registration_expiration_failed",
                        message=failure_message(error),
                    )
                else:
                    async with self._lock:
                        current = self._flow_owner(flow_id)
                        if current.flow is not flow:
                            return
                        current.flow = current.flow.model_copy(update={
                            "status": "expired",
                            "next_action": "done",
                            "failure": channel_failure(
                                "registration_expired",
                                "通道注册操作已过期",
                            ),
                        })
                        self._touch()
                return
            delay = max(0.0, (next_poll - now).total_seconds()) if next_poll is not None else 0.25
            await asyncio.sleep(delay)
            try:
                result = await self._require_runtime().registration_flow(
                    target=target,
                    action="poll",
                    flow_id=flow_id,
                )
                self._validate_flow_transition(flow, result.flow)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 — 注册失败须进入公开 flow 终态。
                report_failure(error, detail="通道注册轮询失败", diagnostic_logger=logger)
                await self._fail_flow_and_release_candidate(
                    flow,
                    target,
                    code="registration_poll_failed",
                    error=error,
                )
                return
            async with self._lock:
                current = self._flow_owner(flow_id)
                if current.flow is not flow:
                    return
                current.flow = result.flow
                self._touch()
                if result.flow.status != "waiting":
                    return

    async def registration(
        self,
        request: ChannelRegistrationFlowRequest,
    ) -> ChannelRegistrationReceiptDTO:
        runtime = self._require_runtime()
        if request.action == "begin":
            assert request.provider is not None and request.registration_method is not None
            provider = next((item for item in self._providers() if item.identity == request.provider), None)
            if provider is None or provider.runtime_state != "ready":
                raise ConfigConflictError("通道 provider 已变化或尚未就绪")
            if request.registration_method not in provider.registration_methods:
                raise ValueError("通道 provider 不支持所选注册方式")
            if request.account_id is not None:
                account = self.configuration.account(request.account_id)
                if (
                    account.package_id,
                    account.plugin_id,
                    account.provider_id,
                ) != request.provider.stable_key:
                    raise ValueError("更换凭据账号不属于所选 provider")
            flow_id = "flow_" + uuid4().hex
            target, registration = runtime.registration(request.provider)
            if request.registration_method == "credentials":
                check_channel_credentials(registration.credential_fields, set(request.credentials or ()))
            result = await runtime.registration_flow(
                target=target,
                action="begin",
                flow_id=flow_id,
                registration_method=request.registration_method,
                credentials=request.credentials,
                network_proxy=self._network_proxy(),
            )
            try:
                self._validate_flow_transition(None, result.flow)
            except Exception:
                try:
                    await runtime.registration_flow(
                        target=target,
                        action="cancel",
                        flow_id=flow_id,
                    )
                except Exception as release_error:  # noqa: BLE001 — begin 回执无效也要尽力释放插件候选。
                    report_failure(
                        release_error,
                        detail="通道无效注册候选释放失败",
                        diagnostic_logger=logger,
                    )
                raise
            async with self._lock:
                runtime.require_target(target)
                record = _FlowRecord(flow=result.flow, target=target, account_id=request.account_id)
                self._flows[flow_id] = record
                self._prune_flows()
                self._schedule_poll(record)
                self._touch()
            return ChannelRegistrationReceiptDTO(flow_id=flow_id, snapshot=await self.snapshot())

        assert request.flow_id is not None
        if request.action == "poll":
            raise ValueError("页面不得主动轮询注册 flow；Gateway 已持有有限后台任务")
        expired = False
        async with self._lock:
            record = self._flow_owner(request.flow_id)
            flow = record.flow
            target = record.target
            account_id = record.account_id
            if flow.status in _TERMINAL_FLOW_STATES:
                raise ConfigConflictError("通道注册 flow 已结清")
            if request.action == "save" and (
                request.config is None
                or flow.status != "save_ready"
                or flow.next_action != "confirm"
            ):
                raise ConfigConflictError("通道注册尚未取得保存资格")
            if request.action not in {"cancel", "save"}:
                raise ValueError("未知通道注册操作")
            if (
                request.action == "save"
                and (expires := parse_channel_deadline(flow.expires_at)) is not None
                and datetime.now(UTC) >= expires
            ):
                record.flow = flow.model_copy(update={
                    "status": "expired",
                    "next_action": "done",
                    "failure": channel_failure(
                        "registration_expired",
                        "通道注册操作已过期",
                    ),
                })
                expired = True
                self._touch()
            poll_task = record.poll_task
            if poll_task is not None:
                poll_task.cancel()
                record.poll_task = None
        if poll_task is not None:
            await asyncio.gather(poll_task, return_exceptions=True)
        if expired:
            return ChannelRegistrationReceiptDTO(flow_id=flow.flow_id, snapshot=await self.snapshot())

        if request.action == "cancel":
            try:
                cancelled = await self._cancel_flow_candidate(flow, target)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                report_failure(error, detail="通道注册取消失败", diagnostic_logger=logger)
                await self._mark_flow_failed(
                    flow.flow_id,
                    code="registration_cancel_failed",
                    message=failure_message(error),
                )
                raise
            async with self._lock:
                current = self._flow_owner(flow.flow_id)
                if current.flow is flow:
                    current.flow = cancelled
                    self._touch()
            return ChannelRegistrationReceiptDTO(flow_id=flow.flow_id, snapshot=await self.snapshot())

        assert request.config is not None
        try:
            instance = runtime.require_target(target)
            registration = runtime.registrations(instance)[target.provider_id]
            result = await runtime.registration_flow(
                target=target,
                action="confirm",
                flow_id=flow.flow_id,
            )
            self._validate_flow_transition(flow, result.flow)
            if result.flow.status != "saved":
                raise ValueError("插件确认注册没有返回 saved 终态")
            if result.material is None:
                raise ValueError("插件确认注册没有返回保存材料")
            await self.configuration.save_registration(
                provider=flow.provider,
                material=result.material,
                credential_fields=registration.credential_fields,
                registration_method=flow.registration_method,
                mutation=request.config,
                expected_account_id=account_id,
                require_original=lambda: runtime.require_target(target),
            )
        except Exception as error:
            await self._fail_flow_and_release_candidate(
                flow,
                target,
                code="registration_save_failed",
                error=error,
            )
            raise
        async with self._lock:
            self._flow_owner(flow.flow_id).flow = result.flow
            self._touch()
        return ChannelRegistrationReceiptDTO(flow_id=flow.flow_id, snapshot=await self.snapshot())
