"""模型文件工具使用真实共享文件 owner；测试仅显式装配依赖。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.agents.tool_invocation_context import (
    ThreadRuntimeBinding,
    ToolInvocationContext,
)
from app.domain.itemized.identity.item_projection import ItemProjectionIdentity
from app.domain.model_plan import agent_request_overrides
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config_service import ConfigService
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream import UpstreamSelection
from tests.support.communication.probe import (
    SOURCE_SESSION,
    SOURCE_THREAD,
    CommunicationProbe,
)
from tests.support.workspaces import install_test_workspace_config

if TYPE_CHECKING:
    from deepagents.middleware.filesystem import FilesystemMiddleware

    from app.abstractions.resource_file_content import ResourceFileReader
    from app.services.infrastructure.resource_platform.sources.resource_navigation import (
        ResourceNavigation,
    )
    from app.services.infrastructure.workspace_files.paths import (
        AttachmentDirectoryPaths,
    )


@pytest.fixture(scope="module")
async def live_newapi_config(request: pytest.FixtureRequest, module_upstream: UpstreamSelection):
    """缓存、流式推理和参数专项与 E2E 共用服务配置和凭据来源。"""
    key = "HYF_NEW_API_KEY"
    credentials = module_upstream.credentials("model", key)
    root = Path.cwd() / "configs"
    workspace = TestRunContext.from_test_file(request.node.path).runtime_root_for_node(request.node.nodeid) / "workspace"
    install_test_workspace_config(
        workspace_root=workspace, config_path=root / "tests/workspace/live.jsonc",
        schema_path=root / "workspace_schema.jsonc",
    )
    service = ConfigService(config_dir=root, workspace_root=workspace)

    async def resolve(plan_id: str):
        runtime = service.get_agent_runtime_config("default", model_plan_id=plan_id)
        selected, = runtime["models"]
        with pytest.MonkeyPatch.context() as environment:
            environment.setenv(key, credentials[key])
            provider = await service.resolve_llm_model(ModelReferenceDTO(
                provider_id=selected["provider_id"], model_id=selected["model_id"],
            ))
        return provider, agent_request_overrides(runtime)

    try:
        yield resolve
    finally:
        await service.close()


@pytest.fixture
def communication_probe() -> CommunicationProbe:
    return CommunicationProbe()


@pytest.fixture
def communication_invocation() -> Iterator[ToolInvocationContext]:
    invocation = ToolInvocationContext(thread_binding=ThreadRuntimeBinding(SOURCE_SESSION, SOURCE_THREAD))
    token = invocation.set_tool_call_id("call_communication", projection_identity=ItemProjectionIdentity(
        model_call_id=SOURCE_SESSION.removeprefix("ses_"),
    ))
    try:
        yield invocation
    finally:
        invocation.reset_tool_call_id(token)


@pytest.fixture
def configure_filesystem_tools() -> Iterator[Callable[..., ResourceNavigation]]:
    from app.agents.workspace_filesystem_tools import (
        configure_workspace_filesystem_tools,
    )
    from app.core.execution_identity import (
        reset_current_gateway_id,
        set_current_gateway_id,
    )
    from app.core.workspace_identity import load_or_create_workspace_id
    from app.services.infrastructure.resource_platform.sources.resource_navigation import (
        ResourceNavigation,
    )
    from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
    from app.services.infrastructure.workspace_files.text_owner import (
        WorkspaceTextMutationOwner,
    )

    token = set_current_gateway_id("gateway_0123456789abcdef0123456789abcdef")

    def configure(
        middleware: FilesystemMiddleware,
        *,
        workspace_root: Path,
        project_root: Path | None = None,
        artifact_reader: ResourceFileReader | None = None,
        attachments: AttachmentDirectoryPaths | None = None,
    ) -> ResourceNavigation:
        workspace_id = load_or_create_workspace_id(workspace_root)
        paths = WorkspaceFilePaths(workspace=workspace_root, workspace_id=workspace_id, bindings=None, attachments=attachments)
        navigation = ResourceNavigation(
            workspace_root=workspace_root,
            workspace_id=workspace_id,
            project_root=project_root,
            file_paths=paths,
            artifact_reader=artifact_reader,
        )
        configure_workspace_filesystem_tools(
            middleware,
            workspace_root=workspace_root,
            resource_navigation=navigation,
            text_mutations=WorkspaceTextMutationOwner(paths=paths),
            artifact_reader=artifact_reader,
        )
        return navigation

    try:
        yield configure
    finally:
        reset_current_gateway_id(token)
