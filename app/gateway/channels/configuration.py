"""通道账号沿原插件参数、私有输入和 Gateway 来源 CAS 保存。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast
from uuid import uuid4

from pydantic import JsonValue, Secret

from app.core.config_sources import config_revision
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.config import GatewayConfig, GatewayConfigReloadService
from app.schemas.gateway.channels import (
    ChannelConfigMutation,
    ChannelCredentialField,
    ChannelProviderIdentity,
    ChannelRegistrationMaterial,
    check_channel_credentials,
)
from app.schemas.gateway.config import GatewayConfigSourceEditRequest
from app.services.infrastructure.config.plugin_private_inputs import (
    private_input_references,
    validate_private_input,
)
from app.services.infrastructure.config.source_document import set_source_value
from app.services.infrastructure.config.state import ConfigConflictError
from configs.inheritance.values import thaw
from configs.plugin_parameters import PluginPrivateInputReference, plugin_parameters

if TYPE_CHECKING:
    from app.gateway.runtime.service_plugins.runtime import (
        GatewayPluginRuntime,
        PluginRuntimeView,
    )


# 两个已发布贡献的原配置也是卸载后的归属证据。
_HISTORICAL_PROVIDERS = {
    ("backyard.gateway-channels", "channels"): frozenset({"channels.qq", "channels.feishu"}),
}


@dataclass(frozen=True, slots=True)
class ConfiguredChannelAccount:
    package_id: str
    plugin_id: str
    account_id: str
    provider_id: str
    platform_identity: str
    tenant_id: str | None
    display_name: str
    registration_method: Literal["qr", "credentials"]
    connect_enabled: bool
    parameters: dict[str, JsonValue]
    credentials: dict[str, JsonValue]
    revision: str

    @property
    def credentials_configured(self) -> bool:
        return bool(self.credentials)


def _account_entry(value: object, *, package_id: str, plugin_id: str, account_id: str) -> ConfiguredChannelAccount:
    if not isinstance(value, dict):
        raise TypeError(f"通道账号 entry 必须是对象: account_id={account_id}")
    required = {
        "provider_id", "platform_identity", "display_name", "registration_method",
        "connect_enabled", "parameters", "credentials",
    }
    if not required <= value.keys() or not value.keys() <= required | {"tenant_id"}:
        raise ValueError(f"通道账号字段不完整或包含未知字段: account_id={account_id}")
    provider_id = value["provider_id"]
    platform_identity = value["platform_identity"]
    tenant_id = value.get("tenant_id")
    display_name = value["display_name"]
    registration_method = value["registration_method"]
    connect_enabled = value["connect_enabled"]
    parameters = value["parameters"]
    credentials = value["credentials"]
    if (not isinstance(provider_id, str) or not provider_id
            or not isinstance(platform_identity, str) or not platform_identity
            or tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id)
            or not isinstance(display_name, str) or not display_name
            or registration_method not in {"qr", "credentials"}
            or not isinstance(connect_enabled, bool)
            or not isinstance(parameters, dict)
            or not isinstance(credentials, dict)
            or any(not isinstance(key, str) or not key for key in credentials)):
        raise ValueError(f"通道账号配置结构无效: account_id={account_id}")
    return ConfiguredChannelAccount(
        package_id=package_id,
        plugin_id=plugin_id,
        account_id=account_id,
        provider_id=provider_id,
        platform_identity=platform_identity,
        tenant_id=tenant_id,
        display_name=display_name,
        registration_method=cast(Literal["qr", "credentials"], registration_method),
        connect_enabled=connect_enabled,
        parameters=cast(dict[str, JsonValue], parameters),
        credentials=cast(dict[str, JsonValue], credentials),
        revision=config_revision(cast(dict[str, object], value)),
    )


def channel_account_entries(values: dict[str, JsonValue]) -> dict[str, JsonValue]:
    channels = values.get("channels", {})
    if not isinstance(channels, dict):
        raise TypeError("插件参数 channels 必须是对象")
    accounts = channels.get("accounts", {})
    if not isinstance(accounts, dict):
        raise TypeError("插件参数 channels.accounts 必须是对象")
    entries = accounts.get("entries", {})
    if not isinstance(entries, dict):
        raise TypeError("插件参数 channels.accounts.entries 必须是 account_id 对象")
    return cast(dict[str, JsonValue], entries)

def parse_channel_accounts(
    values: dict[str, JsonValue], *, package_id: str, plugin_id: str, provider_ids: set[str],
) -> tuple[ConfiguredChannelAccount, ...]:
    accounts = []
    identities = set()
    for account_id, value in channel_account_entries(values).items():
        account = _account_entry(value, package_id=package_id, plugin_id=plugin_id, account_id=account_id)
        if account.provider_id not in provider_ids:
            raise ValueError(f"账号引用未声明的通道 provider: account_id={account_id}")
        identity = account.provider_id, account.tenant_id, account.platform_identity
        if identity in identities:
            raise ValueError("同 provider 的稳定平台账号身份不得重复")
        identities.add(identity)
        accounts.append(account)
    return tuple(accounts)


class ChannelAccountConfigurationOwner:
    """不缓存账号；每次只读当前已解析配置图或本次来源文档。"""

    def __init__(self, *, reload: GatewayConfigReloadService, runtime: GatewayPluginRuntime) -> None:
        self.reload = reload
        self.runtime = runtime

    def _unbound_gateway_payload(self) -> dict[str, object]:
        config = self.reload.config
        if config.graph is None:
            return config.payload
        settings = cast(dict[str, object], thaw(config.graph.resolve_scope().settings))
        return {
            **cast(dict[str, object], settings["gateway"]),
            "network": settings["network"],
            "config_version": 6,
        }

    def _accounts_from(self, payload: dict[str, object]) -> tuple[ConfiguredChannelAccount, ...]:
        bound = {
            (view.binding.package_id, view.binding.plugin_id): {
                channel.id for channel in view.declaration.contributes.channels
            }
            for view in self.runtime.gateway_binding_views() if view.declaration is not None
        }
        result = []
        for package_id, plugins in plugin_parameters(payload).items():
            for plugin_id, values in plugins.items():
                if "channels" not in values:
                    continue
                key = package_id, plugin_id
                provider_ids = bound.get(key)
                if provider_ids is None:
                    provider_ids = self.runtime.packages.installed_channel_ids(package_id, plugin_id)
                provider_ids = provider_ids | _HISTORICAL_PROVIDERS.get(key, frozenset())
                if provider_ids:
                    result.extend(parse_channel_accounts(
                        values, package_id=package_id, plugin_id=plugin_id, provider_ids=provider_ids,
                    ))
        ids = [item.account_id for item in result]
        if len(ids) != len(set(ids)):
            raise ValueError("Gateway 通道 account_id 必须全局唯一")
        return tuple(result)

    def accounts(self) -> tuple[ConfiguredChannelAccount, ...]:
        return self._accounts_from(self._unbound_gateway_payload())

    def account(self, account_id: str) -> ConfiguredChannelAccount:
        matches = [item for item in self.accounts() if item.account_id == account_id]
        if len(matches) != 1:
            raise LookupError(f"通道账号不存在或身份不唯一: account_id={account_id}")
        return matches[0]

    def _document_entries(
        self, *, source_key: str, package_id: str, plugin_id: str,
    ) -> tuple[object, dict[str, JsonValue]]:
        document = self.reload.get_source_document(source_key=source_key)
        if not document.writable:
            raise ValueError("所选 Gateway 配置来源只读")
        values = plugin_parameters(document.source_effective).get(package_id, {}).get(plugin_id, {})
        return document, channel_account_entries(values)

    @staticmethod
    def _source_path(package_id: str, plugin_id: str, *tail: str) -> tuple[str, ...]:
        return (
            "settings", "gateway", "plugins", "configuration", "values",
            package_id, plugin_id, *tail,
        )

    async def _save(
        self,
        *,
        mutation: ChannelConfigMutation,
        document,
        jsonc: str,
        validate_candidate: Callable[[GatewayConfig], None] | None = None,
    ) -> None:
        if mutation.expected_configuration_revision != self.reload.config.revision:
            raise ConfigConflictError("Gateway 配置 revision 已变化，请重新读取通道快照")
        request = GatewayConfigSourceEditRequest(
            gateway_id=self.reload._gateway_id or "",
            source_key=mutation.source_key,
            jsonc=jsonc,
            base_file_digest=document.file_digest,
            base_layer_revision=document.layer_revision,
            base_layer_digest=document.layer_digest,
            expected_active_revision=document.active_revision,
            expected_active_digest=document.active_digest,
            idempotency_key=mutation.operation_id,
        )

        def validate(candidate: GatewayConfig) -> None:
            self.runtime.validate(candidate.payload)
            if validate_candidate is not None:
                validate_candidate(candidate)

        await self.reload.save_source_edit(
            source_key=mutation.source_key,
            request=request,
            validate_candidate=validate,
        )

    @staticmethod
    def _same_platform_identity(
        account: ConfiguredChannelAccount,
        provider: ChannelProviderIdentity,
        material: ChannelRegistrationMaterial,
    ) -> bool:
        candidate = material.account
        return (
            account.package_id,
            account.plugin_id,
            account.provider_id,
            account.platform_identity,
            account.tenant_id,
        ) == (
            provider.package_id,
            provider.plugin_id,
            provider.provider_id,
            candidate.platform_identity,
            candidate.tenant_id,
        )

    async def save_registration(
        self,
        *,
        provider: ChannelProviderIdentity,
        material: ChannelRegistrationMaterial,
        credential_fields: list[ChannelCredentialField],
        registration_method: Literal["qr", "credentials"],
        mutation: ChannelConfigMutation,
        expected_account_id: str | None,
        require_original: Callable[[], PluginRuntimeView],
    ) -> str:
        instance = require_original()
        if mutation.expected_configuration_revision != self.reload.config.revision:
            raise ConfigConflictError("Gateway 配置 revision 已变化，请重新读取通道快照")
        document, entries = self._document_entries(
            source_key=mutation.source_key,
            package_id=provider.package_id,
            plugin_id=provider.plugin_id,
        )
        source_accounts = [
            _account_entry(value, package_id=provider.package_id, plugin_id=provider.plugin_id, account_id=account_id)
            for account_id, value in entries.items()
        ]
        effective_accounts = list(self.accounts())
        same_identity = [
            account for account in effective_accounts
            if self._same_platform_identity(account, provider, material)
        ]
        if len(same_identity) > 1:
            raise ValueError("同 provider 的稳定平台身份在原配置中重复")
        if expected_account_id is not None:
            expected = next(
                (item for item in effective_accounts if item.account_id == expected_account_id),
                None,
            )
            if expected is None:
                raise LookupError("更换凭据的原账号已不存在")
            if not self._same_platform_identity(expected, provider, material):
                raise ValueError("更换凭据不能改变机器人稳定身份；请新增账号")
            account_id = expected.account_id
        elif same_identity:
            account_id = same_identity[0].account_id
        else:
            account_id = "account_" + uuid4().hex

        source_account = next(
            (item for item in source_accounts if item.account_id == account_id),
            None,
        )
        effective_account = next(
            (item for item in effective_accounts if item.account_id == account_id),
            None,
        )
        if effective_account is not None and source_account is None:
            raise ConfigConflictError(
                "账号由其他配置来源定义；请选择该来源编辑，避免生成无效覆盖"
            )

        check_channel_credentials(credential_fields, set(material.credentials))
        credentials: dict[str, JsonValue] = {}
        written_references: list[PluginPrivateInputReference] = []
        assert instance.declaration is not None
        values = plugin_parameters(document.source_effective).get(
            provider.package_id, {},
        ).get(provider.plugin_id, {})
        pointer_account = account_id.replace("~", "~0").replace("/", "~1")
        try:
            for field in credential_fields:
                if field.key not in material.credentials:
                    continue
                value = material.credentials[field.key].get_secret_value()
                if not field.secret:
                    credentials[field.key] = value
                    continue
                pointer = f"/channels/accounts/entries/{pointer_account}/credentials/{field.key}"
                validate_private_input(
                    instance.declaration.contributes.configuration, values, pointer, value,
                )

                def write_private_input(pointer: str, value: str) -> PluginPrivateInputReference:
                    created = self.runtime.private_inputs.write(
                        source_key=mutation.source_key, package_version=instance.binding.package_version,
                        package_id=provider.package_id,
                        plugin_id=provider.plugin_id,
                        parameter_pointer=pointer,
                        value=Secret[JsonValue](value),
                    )
                    written_references.append(created)
                    return created

                reference = await run_sync_shielded(write_private_input, pointer, value)
                credentials[field.key] = cast(JsonValue, reference.model_dump(mode="json"))

            entry: dict[str, JsonValue] = {
                "provider_id": provider.provider_id,
                "platform_identity": material.account.platform_identity,
                **({"tenant_id": material.account.tenant_id} if material.account.tenant_id is not None else {}),
                "display_name": material.account.display_name,
                "registration_method": registration_method,
                "connect_enabled": effective_account.connect_enabled
                if effective_account is not None else False,
                "parameters": cast(JsonValue, material.parameters),
                "credentials": credentials,
            }
            jsonc = set_source_value(
                document.jsonc,
                self._source_path(
                    provider.package_id,
                    provider.plugin_id,
                    "channels", "accounts", "entries", account_id,
                ),
                entry,
            )

            def validate_saved_account(candidate: GatewayConfig) -> None:
                require_original()
                candidate_accounts = self._accounts_from(candidate.payload)
                saved = next(
                    (item for item in candidate_accounts if item.account_id == account_id),
                    None,
                )
                if (saved is None
                        or saved.revision != config_revision(cast(dict[str, object], entry))
                        or not self._same_platform_identity(saved, provider, material)):
                    raise ConfigConflictError(
                        "账号保存不会成为当前有效配置，请选择实际生效来源重试"
                    )

            await self._save(
                mutation=mutation,
                document=document,
                jsonc=jsonc,
                validate_candidate=validate_saved_account,
            )
        except BaseException:
            if written_references:
                await run_sync_shielded(
                    self.runtime.private_inputs.remove_unreferenced,
                    candidates=tuple(written_references),
                    retained=private_input_references(self.reload.config.payload),
                )
            raise
        return account_id

    async def set_connect_enabled(
        self,
        *,
        account: ConfiguredChannelAccount,
        enabled: bool,
        mutation: ChannelConfigMutation,
    ) -> None:
        document, entries = self._document_entries(
            source_key=mutation.source_key,
            package_id=account.package_id,
            plugin_id=account.plugin_id,
        )
        current_raw = entries.get(account.account_id)
        current = _account_entry(
            current_raw,
            package_id=account.package_id,
            plugin_id=account.plugin_id,
            account_id=account.account_id,
        )
        if current.revision != account.revision:
            raise ConfigConflictError("账号配置在来源中已变化，请重新读取")
        jsonc = set_source_value(
            document.jsonc,
            self._source_path(
                account.package_id,
                account.plugin_id,
                "channels", "accounts", "entries", account.account_id, "connect_enabled",
            ),
            enabled,
        )

        def validate_connect_enabled(candidate: GatewayConfig) -> None:
            values = plugin_parameters(candidate.payload).get(account.package_id, {}).get(
                account.plugin_id, {},
            )
            raw = channel_account_entries(values).get(account.account_id)
            if raw is None or _account_entry(
                raw,
                package_id=account.package_id,
                plugin_id=account.plugin_id,
                account_id=account.account_id,
            ).connect_enabled is not enabled:
                raise ConfigConflictError(
                    "账号启停写入不会成为当前有效配置，请选择实际生效来源重试"
                )

        await self._save(
            mutation=mutation,
            document=document,
            jsonc=jsonc,
            validate_candidate=validate_connect_enabled,
        )

    async def delete(
        self,
        *,
        account: ConfiguredChannelAccount,
        mutation: ChannelConfigMutation,
    ) -> None:
        document, entries = self._document_entries(
            source_key=mutation.source_key,
            package_id=account.package_id,
            plugin_id=account.plugin_id,
        )
        current_raw = entries.get(account.account_id)
        current = _account_entry(
            current_raw,
            package_id=account.package_id,
            plugin_id=account.plugin_id,
            account_id=account.account_id,
        )
        if current.revision != account.revision:
            raise ConfigConflictError("账号配置在来源中已变化，请重新读取")
        remaining = {key: value for key, value in entries.items() if key != account.account_id}
        jsonc = set_source_value(
            document.jsonc,
            self._source_path(
                account.package_id,
                account.plugin_id,
                "channels", "accounts", "entries",
            ),
            remaining,
        )

        def validate_deleted(candidate: GatewayConfig) -> None:
            values = plugin_parameters(candidate.payload).get(account.package_id, {}).get(
                account.plugin_id, {},
            )
            if account.account_id in channel_account_entries(values):
                raise ConfigConflictError(
                    "账号删除不会成为当前有效配置，请选择实际定义来源重试"
                )

        await self._save(
            mutation=mutation,
            document=document,
            jsonc=jsonc,
            validate_candidate=validate_deleted,
        )


__all__ = ["ChannelAccountConfigurationOwner", "ConfiguredChannelAccount"]
