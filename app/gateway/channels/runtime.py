"""通道 provider 复用插件 listener 的注册、事件、协调与发送调用。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast
from uuid import uuid4

import httpx
from boxteam.gateway.v2 import channels_pb2
from google.protobuf import json_format
from google.protobuf.message import Message
from pydantic import JsonValue

from app.core.failures import report_failure
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginSlot,
)
from app.protocol.codecs.json import restore_message_integers
from app.schemas.gateway.channels import (
    ChannelAccountReconcileResult,
    ChannelAccountRuntimeStatus,
    ChannelCredentials,
    ChannelNetworkProxy,
    ChannelOutboundSegment,
    ChannelProviderIdentity,
    ChannelProviderRegistration,
    ChannelProviderRegistrationsDTO,
    ChannelRegistrationFlowCallResult,
    ChannelRuntimeAccountConfiguration,
    ChannelRuntimeConversation,
    ChannelRuntimeEventDTO,
    ChannelRuntimeTarget,
    ChannelSendEventDTO,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _EventObservation:
    task: asyncio.Task[None]
    ready: asyncio.Future[None]


def _credentials_payload(value: ChannelCredentials) -> dict[str, object]:
    result: dict[str, object] = {"app_id": value.app_id}
    if value.app_secret is not None:
        result["app_secret"] = value.app_secret.get_secret_value()
    return result


def _proxy_payload(value: ChannelNetworkProxy | None) -> dict[str, object] | None:
    if value is None or value.proxy_url is None:
        return None
    return {"proxy_url": value.proxy_url.get_secret_value()}


def _normalize_protojson(payload: object, message: Message) -> dict[str, object]:
    """把 SDK 的规范 ProtoJSON 还原为严格 DTO 所需的 Python 标量投影。"""

    if not isinstance(payload, dict):
        raise TypeError("插件通道 ProtoJSON 回执必须是对象")
    try:
        json_format.ParseDict(payload, message, ignore_unknown_fields=False)
        normalized = cast(
            dict[str, object],
            json_format.MessageToDict(
                message,
                preserving_proto_field_name=True,
                always_print_fields_with_no_presence=True,
            ),
        )
    except (json_format.ParseError, TypeError, ValueError):
        raise ValueError("插件通道 ProtoJSON 回执无效") from None
    restore_message_integers(normalized, message)
    return normalized


class ChannelPluginRuntimeBridge:
    """一个插件实例只持有一份事件观察；业务事实继续交 ChannelService。"""

    def __init__(
        self,
        *,
        runtime: GatewayPluginRuntime,
        network_proxy: Callable[[], ChannelNetworkProxy | None],
        on_event: Callable[[PluginSlot, ChannelRuntimeEventDTO], Awaitable[None]],
        on_statuses: Callable[
            [PluginSlot, str, tuple[ChannelAccountRuntimeStatus, ...]], Awaitable[None]
        ],
        on_runtime_change: Callable[[PluginSlot, str | None], Awaitable[None]],
        preserve_for_handoff: Callable[[], bool],
    ) -> None:
        self.runtime = runtime
        self._network_proxy = network_proxy
        self._on_event = on_event
        self._on_statuses = on_statuses
        self._on_runtime_change = on_runtime_change
        self._preserve_for_handoff = preserve_for_handoff
        self._observations: dict[int, _EventObservation] = {}
        self._closed = False

    @staticmethod
    def _registration(slot: PluginSlot, provider_id: str) -> ChannelProviderRegistration:
        value = slot.channel_registrations.get(provider_id)
        if value is None:
            raise LookupError("通道 provider 未在当前插件实例注册")
        if not isinstance(value, ChannelProviderRegistration):
            raise TypeError("通道 provider 注册投影类型无效")
        return value

    def current_slot(self, identity: ChannelProviderIdentity) -> PluginSlot:
        matches = [
            slot for slot in self.runtime.slots.values()
            if slot.binding.workspace_id is None
            and (slot.binding.package_id, slot.binding.plugin_id) == (
                identity.package_id, identity.plugin_id,
            )
            and slot.declaration is not None
            and any(item.id == identity.provider_id for item in slot.declaration.contributes.channels)
        ]
        if len(matches) != 1:
            raise LookupError("当前通道 provider 不能唯一解析到插件绑定")
        slot = matches[0]
        if slot.state != "ready" or slot.receipt is None or slot.stopped.is_set():
            raise LookupError(f"通道插件实例尚未就绪: state={slot.state}, error={slot.error}")
        self._registration(slot, identity.provider_id)
        return slot

    def target(self, slot: PluginSlot, provider_id: str) -> ChannelRuntimeTarget:
        if slot.receipt is None:
            raise LookupError("通道插件实例缺少 ready 回执")
        registration = self._registration(slot, provider_id)
        return ChannelRuntimeTarget(
            gateway_id=slot.gateway_id,
            package_id=slot.binding.package_id,
            package_version=slot.binding.package_version,
            plugin_id=slot.binding.plugin_id,
            instance_id=slot.receipt.instance_id,
            provider_id=provider_id,
            service_id=registration.service_id,
            registration_id=registration.registration_id,
        )

    def registration(
        self, identity: ChannelProviderIdentity,
    ) -> tuple[PluginSlot, ChannelProviderRegistration]:
        slot = self.current_slot(identity)
        return slot, self._registration(slot, identity.provider_id)

    async def activate(self, slot: PluginSlot, parameters: dict[str, JsonValue] | None) -> None:
        if self._closed:
            raise RuntimeError("通道 runtime bridge 已关闭")
        if slot.declaration is None or not slot.declaration.contributes.channels:
            return
        if slot.receipt is None or slot.base_url is None or slot.token is None:
            raise RuntimeError("通道注册需要已核实的插件 ready 实例")
        response = await self.runtime.client.get(
            slot.base_url + "/internal/plugin/channels",
            headers={"X-Local-Token": slot.token},
        )
        response.raise_for_status()
        actual = ChannelProviderRegistrationsDTO.model_validate(_normalize_protojson(
            response.json(),
            channels_pb2.ChannelProviderRegistrationsDTO(),
        ))
        expected = {item.id: item for item in slot.declaration.contributes.channels}
        registrations = {item.provider_id: item for item in actual.providers}
        if (actual.instance_id != slot.receipt.instance_id
                or len(registrations) != len(actual.providers)
                or set(registrations) != set(expected)
                or len({item.registration_id for item in actual.providers}) != len(actual.providers)):
            raise ValueError("插件通道实际注册与精确实例或 provider 清单不一致")
        for provider_id, declaration in expected.items():
            registration = registrations[provider_id]
            if (
                registration.service_id,
                registration.registration_methods,
                registration.capabilities,
            ) != (
                declaration.service_id,
                declaration.registration_methods,
                declaration.capabilities,
            ):
                raise ValueError(f"插件通道注册与声明不一致: provider_id={provider_id}")
        slot.channel_registrations = cast(dict[str, object], registrations)

        if id(slot) in self._observations:
            raise RuntimeError("插件实例已经持有通道事件观察")
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(
            self._consume_events(slot, ready),
            name=f"plugin-channels:{slot.receipt.instance_id}",
        )
        self._observations[id(slot)] = _EventObservation(task=task, ready=ready)
        try:
            async with asyncio.timeout(10):
                await asyncio.shield(ready)
            await self._on_runtime_change(slot, None)
            if parameters is not None:
                await self.reconcile(slot, parameters, slot.revision)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._observations.pop(id(slot), None)
            slot.channel_registrations = {}
            raise

    async def deactivate(self, slot: PluginSlot) -> None:
        observation = self._observations.pop(id(slot), None)
        if observation is not None:
            observation.task.cancel()
            await asyncio.gather(observation.task, return_exceptions=True)
        slot.channel_registrations = {}
        slot.channel_configuration_revision = None
        if not self._closed:
            await self._on_runtime_change(slot, "插件实例已停止")

    async def close(self) -> None:
        """只释放本 Gateway 的观察；插件实例仍由原 runtime 决定停止或接管。"""

        if self._closed:
            return
        self._closed = True
        observations = tuple(self._observations.values())
        self._observations.clear()
        for observation in observations:
            observation.task.cancel()
        await asyncio.gather(
            *(observation.task for observation in observations),
            return_exceptions=True,
        )

    async def _consume_events(self, slot: PluginSlot, ready: asyncio.Future[None]) -> None:
        if slot.base_url is None or slot.token is None or slot.receipt is None:
            raise RuntimeError("通道事件观察缺少插件实例路由")
        stream_id: str | None = None
        sequence = 0
        try:
            async with self.runtime.client.stream(
                "GET",
                slot.base_url + "/internal/plugin/channels/events",
                headers={"X-Local-Token": slot.token},
                timeout=None,
            ) as response:
                response.raise_for_status()
                if response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson":
                    raise ValueError("插件通道事件流必须返回 application/x-ndjson")
                ready.set_result(None)
                async for line in response.aiter_lines():
                    if not line:
                        continue
                    event = ChannelRuntimeEventDTO.model_validate(_normalize_protojson(
                        json.loads(line),
                        channels_pb2.ChannelRuntimeEventDTO(),
                    ))
                    registration = self._registration(slot, event.provider_id)
                    if (
                        event.instance_id,
                        event.registration_id,
                    ) != (
                        slot.receipt.instance_id,
                        registration.registration_id,
                    ):
                        raise ValueError("插件通道事件不属于当前实例注册")
                    if stream_id is None:
                        stream_id = event.stream_id
                    if event.stream_id != stream_id or event.sequence != sequence + 1:
                        raise ValueError("插件通道事件 stream_id 或 sequence 不连续")
                    sequence = event.sequence
                    await self._on_event(slot, event)
            if not slot.stopped.is_set():
                raise RuntimeError("插件通道事件流在实例仍就绪时结束")
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as error:  # noqa: BLE001 — 流失败必须转成 provider 可见状态，不能静默退出。
            if not ready.done():
                ready.set_exception(error)
                return
            if self._closed or self._preserve_for_handoff():
                logger.info(
                    "Gateway 换代释放插件通道事件观察: instance_id=%s",
                    slot.receipt.instance_id,
                )
                return
            report_failure(error, detail="插件通道事件观察失败", diagnostic_logger=logger)
            slot.channel_registrations = {}
            slot.channel_configuration_revision = None
            await self._on_runtime_change(slot, f"通道事件流失败: {error}")
        finally:
            observation = self._observations.get(id(slot))
            if observation is not None and observation.task is asyncio.current_task():
                self._observations.pop(id(slot), None)

    @staticmethod
    def _accounts(parameters: dict[str, JsonValue]) -> dict[str, ChannelRuntimeAccountConfiguration]:
        channels = parameters.get("channels", {})
        if not isinstance(channels, dict):
            raise TypeError("插件参数 channels 必须是对象")
        accounts = channels.get("accounts", {})
        if not isinstance(accounts, dict):
            raise TypeError("插件参数 channels.accounts 必须是对象")
        entries = accounts.get("entries", {})
        if not isinstance(entries, dict):
            raise TypeError("插件参数 channels.accounts.entries 必须是 account_id 对象")
        result: dict[str, ChannelRuntimeAccountConfiguration] = {}
        stable_identities: set[tuple[str, str, str]] = set()
        for account_id, raw in entries.items():
            if not isinstance(account_id, str) or not account_id or not isinstance(raw, dict):
                raise TypeError("通道账号 entry 必须由非空 account_id 映射到对象")
            credentials = raw.get("credentials")
            if not isinstance(credentials, dict):
                raise TypeError("通道账号缺少 credentials 对象")
            parameters_value = raw.get("parameters", {})
            if not isinstance(parameters_value, dict):
                raise TypeError("通道账号 parameters 必须是对象")
            value = ChannelRuntimeAccountConfiguration.model_validate({
                "account_id": account_id,
                "provider_id": raw.get("provider_id"),
                "platform_identity": raw.get("platform_identity"),
                "tenant_id": raw.get("tenant_id"),
                "display_name": raw.get("display_name"),
                "registration_method": raw.get("registration_method"),
                "connect_enabled": raw.get("connect_enabled"),
                "parameters": parameters_value,
                "credentials": credentials,
            })
            stable = value.provider_id, value.tenant_id or "", value.platform_identity
            if stable in stable_identities:
                raise ValueError("同 provider 的稳定平台账号身份不得重复")
            stable_identities.add(stable)
            result[account_id] = value
        return result

    async def reconcile(
        self, slot: PluginSlot, parameters: dict[str, JsonValue], configuration_revision: str,
    ) -> None:
        accounts = self._accounts(parameters)
        declared = set(slot.channel_registrations)
        unknown = sorted({value.provider_id for value in accounts.values()} - declared)
        if unknown:
            raise ValueError("账号引用未注册的 provider: " + ", ".join(unknown))
        for provider_id in sorted(declared):
            target = self.target(slot, provider_id)
            selected = [
                value for value in accounts.values() if value.provider_id == provider_id
            ]
            proxy = self._network_proxy()
            payload: dict[str, object] = {
                "target": target.model_dump(mode="json"),
                "configuration_revision": configuration_revision,
                "accounts": [
                    {
                        **value.model_dump(mode="json", exclude={"credentials"}),
                        "credentials": _credentials_payload(value.credentials),
                    }
                    for value in selected
                ],
            }
            if (proxy_payload := _proxy_payload(proxy)) is not None:
                payload["network_proxy"] = proxy_payload
            assert slot.base_url is not None and slot.token is not None
            response = await self.runtime.client.post(
                slot.base_url + "/internal/plugin/channels/accounts/reconcile",
                headers={"X-Local-Token": slot.token, "X-Request-ID": uuid4().hex},
                json=payload,
                timeout=None,
            )
            response.raise_for_status()
            result = ChannelAccountReconcileResult.model_validate(_normalize_protojson(
                response.json(),
                channels_pb2.ChannelAccountReconcileResult(),
            ))
            registration = self._registration(slot, provider_id)
            expected_ids = sorted(value.account_id for value in selected)
            actual_ids = sorted(value.account_id for value in result.accounts)
            if (
                result.instance_id,
                result.registration_id,
                result.provider_id,
                result.configuration_revision,
                actual_ids,
            ) != (
                target.instance_id,
                registration.registration_id,
                provider_id,
                configuration_revision,
                expected_ids,
            ) or len(actual_ids) != len(set(actual_ids)):
                raise ValueError("插件通道账号协调回执与完整期望集合不一致")
            await self._on_statuses(slot, provider_id, tuple(result.accounts))
        slot.channel_configuration_revision = configuration_revision

    async def registration_flow(
        self,
        *,
        identity: ChannelProviderIdentity,
        action: str,
        flow_id: str,
        registration_method: str | None = None,
        credentials: ChannelCredentials | None = None,
        network_proxy: ChannelNetworkProxy | None = None,
    ) -> ChannelRegistrationFlowCallResult:
        slot = self.current_slot(identity)
        target = self.target(slot, identity.provider_id)
        payload: dict[str, object] = {
            "target": target.model_dump(mode="json"),
            "action": action,
            "flow_id": flow_id,
        }
        if registration_method is not None:
            payload["registration_method"] = registration_method
        if credentials is not None:
            payload["credentials"] = _credentials_payload(credentials)
        if (proxy := _proxy_payload(network_proxy)) is not None:
            payload["network_proxy"] = proxy
        assert slot.base_url is not None and slot.token is not None
        response = await self.runtime.client.post(
            slot.base_url + "/internal/plugin/channels/registration-flows",
            headers={"X-Local-Token": slot.token, "X-Request-ID": uuid4().hex},
            json=payload,
            timeout=None,
        )
        response.raise_for_status()
        result = ChannelRegistrationFlowCallResult.model_validate(_normalize_protojson(
            response.json(),
            channels_pb2.ChannelRegistrationFlowCallResult(),
        ))
        if result.flow.flow_id != flow_id or result.flow.provider.stable_key != identity.stable_key:
            raise ValueError("插件注册 flow 回执不属于原操作或 provider")
        if (result.material is not None) != (action == "confirm"):
            raise ValueError("只有 confirm 可以返回注册秘密材料")
        return result

    async def send_segment(
        self,
        *,
        identity: ChannelProviderIdentity,
        account_id: str,
        conversation: ChannelRuntimeConversation,
        source_message_id: str | None,
        segment: ChannelOutboundSegment,
        request_id: str,
    ) -> tuple[ChannelSendEventDTO, ChannelSendEventDTO | None]:
        slot = self.current_slot(identity)
        target = self.target(slot, identity.provider_id)
        payload = {
            "target": target.model_dump(mode="json"),
            "account_id": account_id,
            "conversation": conversation.model_dump(mode="json"),
            **({"source_message_id": source_message_id} if source_message_id is not None else {}),
            "segment": segment.model_dump(mode="json"),
        }
        assert slot.base_url is not None and slot.token is not None
        events: list[ChannelSendEventDTO] = []
        try:
            async with self.runtime.client.stream(
                "POST",
                slot.base_url + "/internal/plugin/channels/send",
                headers={"X-Local-Token": slot.token, "X-Request-ID": request_id},
                json=payload,
                timeout=None,
            ) as response:
                response.raise_for_status()
                if response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson":
                    raise ValueError("插件通道发送必须返回 application/x-ndjson")
                async for line in response.aiter_lines():
                    if line:
                        events.append(ChannelSendEventDTO.model_validate(_normalize_protojson(
                            json.loads(line),
                            channels_pb2.ChannelSendEventDTO(),
                        )))
        except (httpx.HTTPError, ValueError):
            if not events:
                raise
        if not events or events[0].kind != "started" or events[0].sequence != 1:
            raise ValueError("插件通道发送缺少唯一 started 回执")
        expected = (
            target.instance_id,
            target.registration_id,
            target.provider_id,
            segment.delivery_id,
            request_id,
        )
        for event in events:
            if (
                event.instance_id,
                event.registration_id,
                event.provider_id,
                event.delivery_id,
                event.request_id,
            ) != expected:
                raise ValueError("插件通道发送回执不属于原实例或 delivery")
        terminal = events[1] if len(events) == 2 else None
        if len(events) > 2 or terminal is not None and (
            terminal.sequence != 2 or terminal.kind not in {"sent", "failed"}
        ):
            raise ValueError("插件通道发送终态数量或 sequence 无效")
        return events[0], terminal

