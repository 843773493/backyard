"""Gateway 只发布本机 Home 下的用户指令文件，不解释指令或选择远端来源。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.core.resource_uri import gateway_agent_spec_display_uri
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionView,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)


class GatewayInstructionFile:
    def __init__(self, home: Path, gateway_id: str) -> None:
        self._uri = gateway_agent_spec_display_uri(gateway_id)
        self._scope = LifetimeScope("gateway-user-instructions")
        watcher = WorkspaceFileWatchService(workspace_root=home)
        self._files = WorkspaceFileResourceRegistry(
            workspace_root=None, gateway_instruction_home=home, watch_service=watcher,
        )
        self._scope.register(watcher.shutdown, label="watcher")
        self._scope.register(self._files.stop, label="files")
        self._files.register_file(
            uri=self._uri,
            path=home / "AGENTS.md",
            source_id=f"gateway-agents-source:{gateway_id}",
            entry_identity=f"gateway-agents-entry:{gateway_id}",
            optional=True,
        )
        self._observers: set[Callable[[], None]] = set()
        self._view: InstructionView | None = None
        self._error: str | None = None

    @property
    def published_view(self) -> InstructionView | None:
        return self._view

    @property
    def error(self) -> str | None:
        return self._error

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._observers.add(callback)
        return lambda: self._observers.discard(callback)

    def _publish(self) -> None:
        snapshot = self._files.snapshot(self._uri)
        view = None
        if snapshot.available:
            view = InstructionView(content=snapshot.content if snapshot.exists else None)
        if (view, snapshot.error) == (self._view, self._error):
            return
        self._view, self._error = view, snapshot.error
        for callback in tuple(self._observers):
            callback()

    async def start(self) -> None:
        await self._files.start()
        subscription = self._files.subscribe_observation(label="gateway-user-instructions")

        def unsubscribe() -> None:
            self._files.unsubscribe_observation(subscription)

        async def observe() -> None:
            while True:
                await subscription.next()
                self._publish()

        self._scope.register(unsubscribe, label="subscription")
        self._scope.start_task(observe, label="publish")
        self._publish()

    async def close(self) -> None:
        await self._scope.close()
        self._observers.clear()
        self._view = self._error = None
