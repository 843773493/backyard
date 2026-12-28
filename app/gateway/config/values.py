from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from app.core.config_sources import ConfigSource
from app.core.path_utils import get_user_config_root
from app.gateway.runtime.consumer_protocol import GatewayRuntimeConsumerApplyResult
from app.schemas.canonical_params import CanonicalGatewayId
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from app.services.infrastructure.resource_platform.sources.skill_source_config import (
    SkillSourceConfig,
)
from configs.inheritance import ConfigGraph


class GatewayUserDataSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: CanonicalGatewayId | None = None
    connection_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]+$")


class _UserDataCategory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    enabled: bool = True


class GatewayUserDataConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    shared_source: GatewayUserDataSource = GatewayUserDataSource()
    memory: _UserDataCategory = _UserDataCategory()
    skills: _UserDataCategory = _UserDataCategory()
    instructions: _UserDataCategory = _UserDataCategory()


@dataclass(frozen=True, slots=True)
class ConfiguredRemoteGateway:
    host: str
    username: str
    private_key_path: str | None = None
    kind: Literal["remote_gateway"] = "remote_gateway"
    connection_id: str = ""
    name: str | None = None
    port: int = 22
    ssh_config_host: str | None = None
    remote_pair_command: str | None = None
    remote_gateway_port: int = 8014
    activate: bool = False
    enabled: bool = True
REQUIRED_GATEWAY_CONSUMER_HEALTH_IDS = frozenset(
    {
        "session-catalog",
        "health-controller",
        "registry-batch",
        "ssh-tunnel-proxy",
        "workspace-process",
        "remote-projection",
    }
)
@dataclass(frozen=True, slots=True)
class GatewayConfig:
    workspaces: tuple[ConfiguredRemoteGateway, ...] = ()
    session_catalog_refresh_interval_seconds: float = 30
    session_catalog_max_concurrency: int = 8
    session_catalog_request_timeout_seconds: float = 30
    gateway_process_health_request_timeout_seconds: float = 2
    gateway_process_health_poll_interval_seconds: float = 0.5
    gateway_process_connection_drain_timeout_seconds: float = 2
    local_skill_updates: SourceUpdatePolicy = field(default_factory=SourceUpdatePolicy)
    skill_sources: tuple[SkillSourceConfig, ...] = ()
    revision: str = ""
    schema_path: Path | None = None
    source_paths: tuple[Path, ...] = ()
    source_details: tuple[ConfigSource, ...] = ()
    payload: dict[str, object] = field(default_factory=dict)
    graph: ConfigGraph | None = field(default=None, repr=False, compare=False)
    inline_path: Path | None = None
    entry_path: Path | None = None
    user_data: GatewayUserDataConfig = field(default_factory=GatewayUserDataConfig)
GatewayConfigRuntimeApplier = Callable[
    [GatewayConfig, GatewayConfig, str, Callable[[], None]],
    Awaitable[GatewayRuntimeConsumerApplyResult],
]
def _workspace_from_validated_config(raw: dict[str, object]) -> ConfiguredRemoteGateway:
    return ConfiguredRemoteGateway(
        name=cast(str | None, raw.get("name")),
        host=cast(str, raw["host"]),
        port=cast(int, raw.get("port", 22)),
        ssh_config_host=cast(str | None, raw.get("ssh_config_host")),
        remote_pair_command=cast(str | None, raw.get("remote_pair_command")),
        username=cast(str, raw["username"]),
        private_key_path=cast(str | None, raw.get("private_key_path")),
        connection_id=cast(str, raw["connection_id"]),
        remote_gateway_port=cast(int, raw.get("remote_gateway_port", 8014)),
        activate=cast(bool, raw.get("activate", False)),
        enabled=cast(bool, raw.get("enabled", True)),
    )
def _nested_config_value(raw: dict[str, object], *keys: str) -> object | None:
    current: object = raw
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current
def _positive_number_config(
    raw: dict[str, object],
    *keys: str,
    default: float,
) -> float:
    value = _nested_config_value(raw, *keys)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return default
    return float(value)
def _positive_integer_config(
    raw: dict[str, object],
    *keys: str,
    default: int,
) -> int:
    value = _nested_config_value(raw, *keys)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return default
    return value
def resolve_gateway_path(value: str, *, config_root: Path | None = None) -> Path:
    raw_path = Path(value).expanduser()
    if raw_path.is_absolute():
        return raw_path.resolve()
    return ((config_root or get_user_config_root()) / raw_path).resolve()
