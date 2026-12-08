"""在原工作区上冷装配资源 owner，保留调用方对恢复时机的控制。"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from app.container import AppContainer, WorkspaceContainerRegistry
from app.core.mounted_workspaces import MountedWorkspace, MountedWorkspaceRegistry
from app.core.path_utils import catalog_provider_scope


@asynccontextmanager
async def cold_resource_workspace(mount: MountedWorkspace) -> AsyncIterator[AppContainer]:
    with (
        WorkspaceContainerRegistry(
            mounted_workspaces=MountedWorkspaceRegistry([mount]), project_root=Path.cwd(),
        ) as registry,
        catalog_provider_scope(registry),
    ):
        container = registry.get(mount.workspace_id)
        async with AsyncExitStack() as owners:
            owners.callback(container.workspace_activity_service.close)
            owners.push_async_callback(container.browser_manager_client.aclose)
            owners.push_async_callback(container.terminal_manager_client.aclose)
            owners.push_async_callback(container.summarization_compactor.close)
            yield container
