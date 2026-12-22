from __future__ import annotations

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.abstractions.browser_resources import BrowserPluginDisabled
from app.abstractions.terminal.resources import TerminalPluginDisabled
from app.core.exceptions import NotFoundError
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.background_work import (
    ACTIVE_BACKGROUND_TASK_STATUSES,
    BackgroundTaskHandle,
    BackgroundTaskSummary,
)
from app.domain.session_stop import ResourceStopAction
from app.schemas.internal_v2.session_resource import (
    SessionResourceAction,
    SessionResourceControlResultDTO,
    SessionResourceDTO,
    SessionResourceKind,
)
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.business.workspace_resources.owner import ResourceConflict
from app.services.business.workspace_resources.records import ThreadRef
from app.services.mapping import session_resource_mapper

_ACTIVE_TERMINAL_STATUSES = frozenset({"created", "running"})
_CURRENT_BROWSER_STATUSES = frozenset({"created", "running", "frozen", "discarded"})


class BackgroundTaskResourceProvider:
    kind: SessionResourceKind = "background_task"

    def __init__(self, *, task_registry: BackgroundTaskRegistryProtocol) -> None:
        self._task_registry = task_registry

    def changes(self, session_id: str):
        return self._task_registry.changes(session_id)

    async def list_resources(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> list[SessionResourceDTO]:
        summaries = await run_sync_shielded(self._task_registry.list_summaries, session_id, include_history=include_history)
        return [self._to_resource(summary) for summary in summaries]

    async def get_resource(self, session_id: str, resource_id: str) -> SessionResourceDTO:
        handle = await run_sync_shielded(self._task_registry.get_handle, session_id, resource_id)
        if handle is None:
            raise NotFoundError(f"后台任务不存在: session_id={session_id}, task_id={resource_id}")
        return self._to_resource(handle)

    async def control(
        self,
        *,
        session_id: str,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO:
        if action in {"cancel", "reconcile"}:
            existing_handle = self._task_registry.get_handle(session_id, resource_id)
            if existing_handle is None:
                raise ValueError(
                    f"后台任务不存在: session_id={session_id}, task_id={resource_id}"
                )
            handle = await (
                self._task_registry.reconcile(session_id, resource_id) if action == "reconcile"
                else self._task_registry.cancel(session_id, resource_id)
            )
            return SessionResourceControlResultDTO(
                session_id=session_id,
                resource_id=resource_id,
                kind=self.kind,
                action=action,
                status=handle.status,
                resource=self._to_resource(handle),
            )
        if action == "delete":
            handle = await self._task_registry.delete(session_id, resource_id)
            return SessionResourceControlResultDTO(
                session_id=session_id,
                resource_id=resource_id,
                kind=self.kind,
                action=action,
                status="deleted",
                resource=self._to_resource(handle),
            )
        raise ValueError(f"background_task 资源不支持操作: {action}")

    async def cleanup_session(
        self, session_id: str, *, action: ResourceStopAction,
        thread_id: str | None = None,
    ) -> int:
        if action not in {"stop", "delete"}:
            raise ValueError(f"后台任务不支持清理动作: {action}")
        return await self._task_registry.cleanup_session(session_id, action=action, thread_id=thread_id)

    def _to_resource(self, handle: BackgroundTaskHandle | BackgroundTaskSummary) -> SessionResourceDTO:
        actions: list[SessionResourceAction]
        if handle.status == "reconcile_required":
            actions = ["reconcile"]
        elif handle.status == "deleted":
            actions = []
        elif handle.status in ACTIVE_BACKGROUND_TASK_STATUSES:
            actions = ["cancel", "delete"]
        else:
            actions = ["delete"]
        return session_resource_mapper.background_task_to_session_resource(
            handle,
            available_actions=actions,
        )


class TerminalResourceProvider:
    kind: SessionResourceKind = "terminal"

    def __init__(self, *, terminal_owner: TerminalResourceOwner) -> None:
        self._owner = terminal_owner

    async def get_resource(self, session_id: str, resource_id: str) -> SessionResourceDTO:
        resource = await self._owner.get_resource(resource_id)
        if not any(ref["session_id"] == session_id for ref in resource["thread_associations"]):
            raise NotFoundError(f"Terminal 不属于当前 Session: {resource_id}")
        return self._to_resource(resource, session_id)

    def changes(self, session_id: str):
        return self._owner.changes()

    async def list_resources(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> list[SessionResourceDTO]:
        try:
            terminal_resources = await self._owner.list_resources(session_id=session_id, resource_ids=resource_ids)
        except TerminalPluginDisabled:
            if self._owner.has_session_records(session_id):
                raise
            return []
        return [
            self._to_resource(terminal_resource_data, session_id)
            for terminal_resource_data in terminal_resources
            if any(
                association["session_id"] == session_id
                for association in terminal_resource_data["thread_associations"]
            )
            and (
                include_history
                or terminal_resource_data["status"] in _ACTIVE_TERMINAL_STATUSES
            )
        ]

    async def control(
        self,
        *,
        session_id: str,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO:
        terminal_resource_data = await self._owner.get_resource(resource_id)
        if not any(
            association["session_id"] == session_id
            for association in terminal_resource_data["thread_associations"]
        ):
            raise ValueError(f"Terminal 不属于当前 Session 的 Thread 关联: {resource_id}")
        if action == "cancel":
            updated_terminal_resource = await self._owner.command(
                resource_id,
                action="stop",
                expected_revision=terminal_resource_data["owner_revision"],
                holder_id=f"request:{operation_id}", operation_id=operation_id,
            )
        elif action == "delete":
            raise ResourceConflict("Terminal 仍有 Thread 关联；请在工作区 Terminal 面板解除关联后删除")
        else:
            raise ValueError(f"Terminal 不支持操作: {action}")
        session_resource = self._to_resource(updated_terminal_resource, session_id)
        return SessionResourceControlResultDTO(
            session_id=session_id,
            resource_id=resource_id,
            kind=self.kind,
            action=action,
            status=session_resource.status,
            resource=session_resource,
        )

    async def cleanup_session(
        self, session_id: str, *, action: ResourceStopAction,
        thread_id: str | None = None,
    ) -> int:
        if action == "keep":
            raise ValueError("keep 不应派发到资源清理 owner")
        return await self._owner.cleanup_session(session_id, action=action, thread_id=thread_id)

    def _to_resource(
        self,
        terminal_resource_data: dict[str, object],
        session_id: str,
    ) -> SessionResourceDTO:
        return session_resource_mapper.terminal_to_session_resource(
            {**terminal_resource_data, "session_id": session_id},
            available_actions=(
                ["cancel"]
                if terminal_resource_data["status"] == "running"
                and terminal_resource_data["reconciliation_status"] == "verified"
                else []
            ),
        )


class BrowserResourceProvider:
    kind: SessionResourceKind = "browser"

    def __init__(self, *, browser_owner: BrowserResourceOwner) -> None:
        self._owner = browser_owner

    async def get_resource(self, session_id: str, resource_id: str) -> SessionResourceDTO:
        resource = await self._owner.get_resource(resource_id)
        if not any(ref["session_id"] == session_id for ref in resource["thread_associations"]):
            raise NotFoundError(f"Browser 不属于当前 Session: {resource_id}")
        return self._to_resource(resource, session_id)

    def changes(self, session_id: str):
        return self._owner.changes()

    async def list_resources(
        self,
        session_id: str,
        *,
        include_history: bool = True,
        resource_ids: frozenset[str] | None = None,
    ) -> list[SessionResourceDTO]:
        try:
            browser_resources = await self._owner.list_resources(session_id=session_id, resource_ids=resource_ids)
        except BrowserPluginDisabled:
            if self._owner.has_session_records(session_id):
                raise
            return []
        return [
            self._to_resource(browser_resource_data, session_id)
            for browser_resource_data in browser_resources
            if any(
                association["session_id"] == session_id
                for association in browser_resource_data["thread_associations"]
            )
            and (
                include_history
                or browser_resource_data["status"] in _CURRENT_BROWSER_STATUSES
            )
        ]

    async def control(
        self,
        *,
        session_id: str,
        resource_id: str,
        action: SessionResourceAction,
        operation_id: str,
    ) -> SessionResourceControlResultDTO:
        browser_resource_data = await self._owner.get_resource(resource_id)
        session_thread_association = next(
            (
                association
                for association in browser_resource_data["thread_associations"]
                if association["session_id"] == session_id
            ),
            None,
        )
        if session_thread_association is None:
            raise ValueError(f"Browser 不属于当前 Session 的 Thread 关联: {resource_id}")
        if action == "cancel":
            updated_browser_resource = await self._owner.command(
                resource_id,
                action="stop",
                expected_revision=browser_resource_data["owner_revision"],
                holder_id=f"request:{operation_id}", operation_id=operation_id,
            )
        elif action == "resume":
            receipt = await self._owner.perform(
                resource_id,
                action="wake",
                payload={},
                expected_revision=browser_resource_data["owner_revision"],
                thread=ThreadRef(**session_thread_association),
                holder_id=f"request:{operation_id}",
                operation_id=operation_id,
            )
            updated_browser_resource = receipt["browser"]
        elif action == "delete":
            raise ResourceConflict("Browser 仍有 Thread 关联；请在工作区 Browser 面板解除关联后删除")
        else:
            raise ValueError(f"Browser 不支持操作: {action}")
        session_resource = self._to_resource(updated_browser_resource, session_id)
        return SessionResourceControlResultDTO(
            session_id=session_id,
            resource_id=resource_id,
            kind=self.kind,
            action=action,
            status=session_resource.status,
            resource=session_resource,
        )

    async def cleanup_session(
        self, session_id: str, *, action: ResourceStopAction,
        thread_id: str | None = None,
    ) -> int:
        if action == "keep":
            raise ValueError("keep 不应派发到资源清理 owner")
        return await self._owner.cleanup_session(session_id, action=action, thread_id=thread_id)

    def _to_resource(
        self,
        browser_resource_data: dict[str, object],
        session_id: str,
    ) -> SessionResourceDTO:
        actions = []
        if (
            browser_resource_data["reconciliation_status"] == "verified"
            and browser_resource_data["status"] == "running"
        ):
            actions.append("cancel")
            if browser_resource_data.get("resource_state") in {"frozen", "discarded"}:
                actions.append("resume")
        return session_resource_mapper.browser_to_session_resource(
            {**browser_resource_data, "session_id": session_id},
            available_actions=actions,
        )
