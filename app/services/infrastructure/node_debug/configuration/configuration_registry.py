from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

from app.core.identifier import create_prefixed_id
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDraftRequest,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationInput,
)
from app.services.infrastructure.events.event_channel_service import (
    EventChannelService,
    EventChannelSpec,
    channel_name,
)
from app.services.infrastructure.node_debug.configuration.configuration_factory import (
    NodeDebugConfigurationFactory,
)
from app.services.infrastructure.node_debug.session.session_store import (
    NodeDebugSessionStore,
)


class NodeDebugConfigurationNotFound(FileNotFoundError):
    """共享配置 ID 无对应记录。"""


class NodeDebugConfigurationRegistry:
    """一个工作区的持久化调试配置。运行和 Thread 状态由各自的 owner 管理。"""

    def __init__(
        self, *, store: NodeDebugSessionStore | None,
        configuration_factory: NodeDebugConfigurationFactory,
    ) -> None:
        self._store = store
        self._configuration_factory = configuration_factory
        self._configurations: dict[str, NodeDebugConfigurationDTO] = {}
        self._loaded = False
        self._events = EventChannelService().ensure_channel(EventChannelSpec(
            name=channel_name("resource.observe", "node-debug-configurations"),
            overflow_policy="gap", max_queue_size=1,
        ))

    def _load(self) -> None:
        if self._loaded:
            return
        configurations = self._store.list_configurations() if self._store is not None else []
        by_id: dict[str, NodeDebugConfigurationDTO] = {}
        names: set[str] = set()
        for configuration in configurations:
            normalized_name = configuration.name.casefold()
            if normalized_name in names:
                raise RuntimeError(f"工作区存在重复调试方案名称: {configuration.name}")
            names.add(normalized_name)
            by_id[configuration.configuration_id] = configuration
        self._configurations = by_id
        self._loaded = True

    def list(self, query: str = "", *, limit: int | None = None) -> list[NodeDebugConfigurationDTO]:
        self._load()
        needle = query.strip().casefold()
        matches = sorted(
            (item for item in self._configurations.values()
             if needle in item.name.casefold() or needle in (item.script_path or "").casefold()),
            key=lambda item: (item.updated_at, item.configuration_id),
            reverse=True,
        )
        return [item.model_copy(deep=True) for item in matches[:limit]]

    async def changes(self, configuration_id: str | None = None) -> AsyncIterator[None]:
        subscription = self._events.subscribe(label="debug-configuration")
        try:
            yield None
            while True:
                deliveries = (await subscription.next(), *subscription.pending())
                if configuration_id is None or any(
                    delivery.gap or delivery.event == configuration_id for delivery in deliveries
                ):
                    yield None
        finally:
            self._events.unsubscribe(subscription)

    def notify_runs_changed(self) -> None:
        self._events.publish("runs")

    def get(self, configuration_id: str) -> NodeDebugConfigurationDTO:
        item = self.find(configuration_id)
        if item is None:
            raise NodeDebugConfigurationNotFound(f"工作区调试方案不存在: configuration_id={configuration_id}")
        return item

    def find(self, configuration_id: str) -> NodeDebugConfigurationDTO | None:
        self._load()
        item = self._configurations.get(configuration_id)
        return item.model_copy(deep=True) if item is not None else None

    def put(self, configuration: NodeDebugConfigurationDTO) -> NodeDebugConfigurationDTO:
        self._load()
        if self._store is not None:
            self._store.write_configuration(configuration)
        self._configurations[configuration.configuration_id] = configuration.model_copy(deep=True)
        self._events.publish(configuration.configuration_id)
        return configuration

    def create(self, request: NodeDebugConfigurationDraftRequest) -> NodeDebugConfigurationDTO:
        self._assert_unique_name(request.name)
        return self.put(self._from_draft(request, configuration_id=create_prefixed_id("dbgcfg")))

    def update(
        self, configuration_id: str, request: NodeDebugConfigurationDraftRequest, *, expected_revision: int,
    ) -> NodeDebugConfigurationDTO:
        current = self.get(configuration_id)
        if current.revision != expected_revision:
            raise RuntimeError("调试方案已被修改；请重新加载后再编辑")
        self._assert_unique_name(request.name, exclude=configuration_id)
        replacement = self._from_draft(
            request, configuration_id=configuration_id, revision=current.revision,
            created_at=current.created_at,
        )
        if "breakpoints" not in request.model_fields_set:
            replacement = replacement.model_copy(update={"breakpoints": current.breakpoints})
        else:
            fields = {"path", "line", "column", "enabled", "condition", "hit_condition", "log_message"}
            existing = {
                tuple(point.model_dump(include=fields).items()): point for point in current.breakpoints
            }
            replacement = replacement.model_copy(update={"breakpoints": [
                existing.get(tuple(point.model_dump(include=fields).items()), point)
                for point in replacement.breakpoints
            ]})
        if replacement.model_copy(update={"updated_at": current.updated_at}) == current:
            return current
        return self.put(replacement.model_copy(update={"revision": current.revision + 1}))

    def _from_draft(
        self, request: NodeDebugConfigurationDraftRequest, *, configuration_id: str,
        revision: int = 1, created_at: datetime | None = None,
    ) -> NodeDebugConfigurationDTO:
        return self._configuration_factory.configuration_from_request(
            configuration_id=configuration_id, name=request.name, script_path=request.script_path,
            working_directory=request.working_directory, launch_profile_name=request.launch_profile_name,
            args=request.args, breakpoints=request.breakpoints, revision=revision, created_at=created_at,
        )

    def import_configuration(
        self, configuration: NodeDebugConfigurationInput | NodeDebugConfigurationDTO, *, name: str,
    ) -> NodeDebugConfigurationDTO:
        self._assert_unique_name(name)
        now = datetime.now(UTC)
        imported = self._configuration_factory.validate_configuration(configuration.model_copy(update={
            "configuration_id": create_prefixed_id("dbgcfg"),
            "name": name.strip(), "revision": 1, "created_at": now, "updated_at": now,
        }))
        return self.put(imported)

    def remove(self, configuration_id: str) -> NodeDebugConfigurationDTO:
        current = self.get(configuration_id)
        if self._store is not None:
            self._store.delete_configuration(configuration_id)
        del self._configurations[configuration_id]
        self._events.publish(configuration_id)
        return current

    def _assert_unique_name(self, name: str, *, exclude: str | None = None) -> None:
        self._load()
        normalized = name.strip().casefold()
        if not normalized:
            raise ValueError("调试方案名称不能为空")
        if any(item.configuration_id != exclude and item.name.casefold() == normalized
               for item in self._configurations.values()):
            raise ValueError(f"调试方案名称已存在: {name.strip()}")
