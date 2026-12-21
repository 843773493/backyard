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
from backyard.gateway.v2 import channels_pb2
from google.protobuf import json_format
from google.protobuf.message import Message
from pydantic import JsonValue

from app.core.failures import report_failure
from app.gateway.channels.configuration import parse_channel_accounts
from app.gateway.runtime.service_plugins.runtime import (
    GatewayPluginRuntime,
    PluginRuntimeView,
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
    check_channel_credentials,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _ChannelInstance:
    registrations: dict[str, ChannelProviderRegistration]
    task: asyncio.Task[None]
    configuration_revision: str | None = None


def _credentials_payload(value: ChannelCredentials) -> dict[str, object]:
    return {key: secret.get_secret_value() for key, secret in value.items()}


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


def _without_account_entries(values: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """只移除账号事实叶；其余插件参数变化仍沿原实例替换。"""

    projected = dict(values)
    channels = values.get("channels")
    if not isinstance(channels, dict):
        return projected
    projected_channels = dict(channels)
    accounts = channels.get("accounts")
    if isinstance(accounts, dict):
        projected_accounts = {
            key: value for key, value in accounts.items() if key != "entries"
        }
        if projected_accounts:
            projected_channels["accounts"] = projected_accounts
        else:
            projected_channels.pop("accounts", None)
    if projected_channels:
        projected["channels"] = projected_channels
    else:
        projected.pop("channels", None)
    return projected


class ChannelPluginRuntimeBridge:
    """一个插件实例只持有一份事件观察；业务事实继续交 ChannelService。"""

    def __init__(
        self,
        *,
        runtime: GatewayPluginRuntime,
        network_proxy: Callable[[], ChannelNetworkProxy | None],
        on_event: Callable[[PluginRuntimeView, ChannelRuntimeEventDTO], Awaitable[None]],
        on_statuses: Callable[
            [PluginRuntimeView, str, tuple[ChannelAccountRuntimeStatus, ...]], Awaitable[None]
        ],
        on_runtime_change: Callable[[PluginRuntimeView, str | None], Awaitable[None]],
        preserve_for_handoff: Callable[[], bool],
    ) -> None:
        self.runtime = runtime
        self._network_proxy = network_proxy
        self._on_event = on_event
        self._on_statuses = on_statuses
        self._on_runtime_change = on_runtime_change
        self._preserve_for_handoff = preserve_for_handoff
        self._instances: dict[str, _ChannelInstance] = {}
        self._closed = False

    def registrations(self, instance: PluginRuntimeView) -> dict[str, ChannelProviderRegistration]:
        registered = self._instances.get(instance.instance_id) if instance.instance_id is not None else None
        return registered.registrations if registered is not None else {}

    def _registration(self, instance: PluginRuntimeView, provider_id: str) -> ChannelProviderRegistration:
        value = self.registrations(instance).get(provider_id)
        if value is None:
            raise LookupError("通道 provider 未在当前插件实例注册")
        return value

    def bindings(self) -> tuple[PluginRuntimeView, ...]:
        return self.runtime.gateway_binding_views()

    def handles_parameter_change(
        self, instance: PluginRuntimeView, previous: dict[str, JsonValue], candidate: dict[str, JsonValue],
    ) -> bool:
        if instance.declaration is None or not instance.declaration.contributes.channels:
            return False
        return (
            _without_account_entries(previous) == _without_account_entries(candidate)
            and previous != candidate
        )

    def needs_adoption_reconcile(self, instance: PluginRuntimeView) -> bool:
        registered = self._instances.get(instance.instance_id) if instance.instance_id is not None else None
        return registered is not None and registered.configuration_revision is None and instance.error is None

    @staticmethod
    def _target(slot: PluginRuntimeView, registration: ChannelProviderRegistration) -> ChannelRuntimeTarget:
        if slot.instance_id is None:
            raise LookupError("通道插件实例缺少 ready 回执")
        return ChannelRuntimeTarget(
            gateway_id=slot.gateway_id,
            package_id=slot.binding.package_id,
            package_version=slot.binding.package_version,
            plugin_id=slot.binding.plugin_id,
            instance_id=slot.instance_id,
            provider_id=registration.provider_id,
            service_id=registration.service_id,
            registration_id=registration.registration_id,
        )

    def registration(
        self, identity: ChannelProviderIdentity,
    ) -> tuple[ChannelRuntimeTarget, ChannelProviderRegistration]:
        slot = self.runtime.gateway_plugin_instance(identity.package_id, identity.plugin_id)
        if slot.binding.package_version != identity.package_version:
            raise LookupError("通道 provider 的原包版本已失效")
        registration = self._registration(slot, identity.provider_id)
        return self._target(slot, registration), registration

    def require_target(self, target: ChannelRuntimeTarget) -> PluginRuntimeView:
        slot = self.runtime.gateway_plugin_instance(target.package_id, target.plugin_id)
        actual = self._target(slot, self._registration(slot, target.provider_id))
        if actual != target:
            raise LookupError("原通道插件实例或 provider 登记已失效")
        return slot

    async def activate(self, slot: PluginRuntimeView) -> bool:
        if self._closed:
            raise RuntimeError("通道 runtime bridge 已关闭")
        if slot.declaration is None or not slot.declaration.contributes.channels:
            return False
        instance_id = slot.instance_id
        if instance_id is None:
            raise RuntimeError("通道注册需要已核实的插件 ready 实例")
        response = await self.runtime.request_channel_plugin(slot, "registrations")
        response.raise_for_status()
        actual = ChannelProviderRegistrationsDTO.model_validate(_normalize_protojson(
            response.json(),
            channels_pb2.ChannelProviderRegistrationsDTO(),
        ))
        expected = {item.id: item for item in slot.declaration.contributes.channels}
        registrations = {item.provider_id: item for item in actual.providers}
        if (actual.instance_id != slot.instance_id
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
                registration.credential_fields,
            ) != (
                declaration.service_id,
                declaration.registration_methods,
                declaration.capabilities,
                declaration.credential_fields,
            ):
                raise ValueError(f"插件通道注册与声明不一致: provider_id={provider_id}")
        if not slot.ready or instance_id in self._instances:
            raise RuntimeError("插件实例已失效或已经持有通道事件观察")
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(
            self._consume_events(slot, ready),
            name=f"plugin-channels:{instance_id}",
        )
        self._instances[instance_id] = _ChannelInstance(registrations, task)
        try:
            async with asyncio.timeout(10):
                await asyncio.shield(ready)
            await self._on_runtime_change(slot, None)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._instances.pop(instance_id, None)
            raise
        return True

    async def deactivate(self, slot: PluginRuntimeView) -> None:
        if slot.instance_id is None:
            return
        observation = self._instances.pop(slot.instance_id, None)
        if observation is None:
            return
        observation.task.cancel()
        await asyncio.gather(observation.task, return_exceptions=True)
        if not self._closed:
            await self._on_runtime_change(slot, "插件实例已停止")

    async def close(self) -> None:
        """只释放本 Gateway 的观察；插件实例仍由原 runtime 决定停止或接管。"""

        if self._closed:
            return
        self._closed = True
        observations = tuple(self._instances.values())
        self._instances.clear()
        for observation in observations:
            observation.task.cancel()
        await asyncio.gather(
            *(observation.task for observation in observations),
            return_exceptions=True,
        )

    async def _consume_events(self, slot: PluginRuntimeView, ready: asyncio.Future[None]) -> None:
        stream_id: str | None = None
        sequence = 0
        try:
            async with self.runtime.stream_channel_plugin(slot, "events") as response:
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
                        slot.instance_id,
                        registration.registration_id,
                    ):
                        raise ValueError("插件通道事件不属于当前实例注册")
                    if stream_id is None:
                        stream_id = event.stream_id
                    if event.stream_id != stream_id or event.sequence != sequence + 1:
                        raise ValueError("插件通道事件 stream_id 或 sequence 不连续")
                    sequence = event.sequence
                    await self._on_event(slot, event)
            if slot.ready:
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
                    slot.instance_id,
                )
                return
            report_failure(error, detail="插件通道事件观察失败", diagnostic_logger=logger)
            self._instances.pop(slot.instance_id, None)
            await self._on_runtime_change(slot, f"通道事件流失败: {error}")

    async def reconcile(
        self, slot: PluginRuntimeView, parameters: dict[str, JsonValue], configuration_revision: str,
    ) -> None:
        registered = self._instances.get(slot.instance_id) if slot.instance_id is not None else None
        if registered is None or not slot.ready:
            raise RuntimeError("通道账号协调需要当前插件实例的有效注册")
        accounts = parse_channel_accounts(
            parameters, package_id=slot.binding.package_id, plugin_id=slot.binding.plugin_id,
            provider_ids=set(registered.registrations),
        )
        for provider_id, registration in sorted(registered.registrations.items()):
            target = self._target(slot, registration)
            selected = [
                ChannelRuntimeAccountConfiguration.model_validate({
                    "account_id": account.account_id, "provider_id": account.provider_id,
                    "platform_identity": account.platform_identity, "tenant_id": account.tenant_id,
                    "display_name": account.display_name, "registration_method": account.registration_method,
                    "connect_enabled": account.connect_enabled, "parameters": account.parameters,
                    "credentials": account.credentials,
                })
                for account in accounts if account.provider_id == provider_id
            ]
            for account in selected:
                check_channel_credentials(registration.credential_fields, set(account.credentials))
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
            response = await self.runtime.request_channel_plugin(
                slot, "accounts/reconcile", payload=payload, request_id=uuid4().hex,
            )
            response.raise_for_status()
            result = ChannelAccountReconcileResult.model_validate(_normalize_protojson(
                response.json(),
                channels_pb2.ChannelAccountReconcileResult(),
            ))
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
            if not slot.ready or self._instances.get(target.instance_id) is not registered:
                raise RuntimeError("通道账号协调回执所属实例已失效")
            await self._on_statuses(slot, provider_id, tuple(result.accounts))
        registered.configuration_revision = configuration_revision

    async def registration_flow(
        self,
        *,
        target: ChannelRuntimeTarget,
        action: str,
        flow_id: str,
        registration_method: str | None = None,
        credentials: ChannelCredentials | None = None,
        network_proxy: ChannelNetworkProxy | None = None,
    ) -> ChannelRegistrationFlowCallResult:
        slot = self.require_target(target)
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
        response = await self.runtime.request_channel_plugin(
            slot, "registration-flows", payload=payload, request_id=uuid4().hex,
        )
        response.raise_for_status()
        result = ChannelRegistrationFlowCallResult.model_validate(_normalize_protojson(
            response.json(),
            channels_pb2.ChannelRegistrationFlowCallResult(),
        ))
        provider = result.flow.provider
        if (result.flow.flow_id, provider.package_id, provider.package_version, provider.plugin_id, provider.provider_id) != (
            flow_id, target.package_id, target.package_version, target.plugin_id, target.provider_id,
        ):
            raise ValueError("插件注册 flow 回执不属于原操作或 provider")
        if (result.material is not None) != (action == "confirm"):
            raise ValueError("只有 confirm 可以返回注册秘密材料")
        self.require_target(target)
        return result

    async def send_segment(
        self,
        *,
        target: ChannelRuntimeTarget,
        account_id: str,
        conversation: ChannelRuntimeConversation,
        source_message_id: str | None,
        segment: ChannelOutboundSegment,
        request_id: str,
    ) -> tuple[ChannelSendEventDTO, ChannelSendEventDTO | None]:
        slot = self.require_target(target)
        payload = {
            "target": target.model_dump(mode="json"),
            "account_id": account_id,
            "conversation": conversation.model_dump(mode="json"),
            **({"source_message_id": source_message_id} if source_message_id is not None else {}),
            "segment": segment.model_dump(mode="json"),
        }
        events: list[ChannelSendEventDTO] = []
        try:
            async with self.runtime.stream_channel_plugin(
                slot, "send", payload=payload, request_id=request_id,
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

