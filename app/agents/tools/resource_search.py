"""只读工作区发现与领域搜索；范围、队列及分页都归 Gateway。"""

from typing import Annotated

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidateAs,
)
from pydantic_core import to_json

from app.abstractions.session_context import WorkspaceSessionContextAccessError
from app.agents.custom_tools import CustomToolFactoryContext
from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.schemas.gateway.search import (
    MAX_SEARCH_WORKSPACES,
    GatewaySearchScopeDTO,
    GatewaySearchScopeRequest,
)
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO
from app.schemas.internal_v2.search import WorkspaceFileSearchTargetDTO
from app.schemas.internal_v2.session_context import (
    SessionContextReadResultDTO,
    SessionContextSearchResultDTO,
)
from app.schemas.search_federation import (
    MAX_SEARCH_BRANCHES,
    FederatedDiagnosticLogTargetDTO,
    FederatedFileSearchTargetDTO,
    FederatedSearchBranchKeyDTO,
    FederatedSearchContinuationDTO,
    FederatedSearchEventDTO,
    FederatedSearchQueryDTO,
    FederatedSearchRequest,
    GatewayContextSearchResultDTO,
)
from app.services.infrastructure.resource_platform.navigation_contract import (
    qualify_navigation_result,
)


def _workspace_owner(uri: str) -> GatewaySearchWorkspaceOwnerDTO:
    parsed = parse_resource_uri(uri)
    if parsed.kind != "workspace":
        raise ValueError("请选择工作区容器 URI")
    return GatewaySearchWorkspaceOwnerDTO(
        gateway_id=parsed.gateway_authority or require_current_gateway_id("工作区搜索"),
        workspace_id=parsed.scope_id,
    )


def _workspace_uri(owner: GatewaySearchWorkspaceOwnerDTO) -> str:
    return resource_display_uri(scope="workspace", scope_id=owner.workspace_id, kind="workspace",
                                tail_segments=(), gateway_authority=owner.gateway_id)


# 扩展信封校验后会重新序列化入参，交给工具时仍须是同一个公开 URI 合同。
_WorkspaceUri = Annotated[
    GatewaySearchWorkspaceOwnerDTO,
    BeforeValidator(_workspace_owner, json_schema_input_type=str),
    PlainSerializer(_workspace_uri, return_type=str),
]


class ToolFrozenScope(GatewaySearchScopeDTO):
    model_config = ConfigDict(serialize_by_alias=True)

    owners: tuple[_WorkspaceUri, ...] = Field(alias="uris", min_length=1, max_length=MAX_SEARCH_WORKSPACES)


class ToolSearchScope(GatewaySearchScopeRequest):
    """首次选择只传工作区 URI。续查原样交还 Gateway 冻结范围。"""

    model_config = ConfigDict(serialize_by_alias=True)

    origin: _WorkspaceUri | None = None
    owners: tuple[_WorkspaceUri, ...] = Field(default=(), alias="uris", max_length=MAX_SEARCH_WORKSPACES)
    scope: ToolFrozenScope | None = None


def _qualified_uri(uri: str, gateway_id: str | None) -> str:
    parsed = parse_resource_uri(uri)
    if parsed.gateway_authority or not gateway_id:
        return uri
    return resource_display_uri(scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                                tail_segments=parsed.tail_segments, gateway_authority=gateway_id)


def _search_root(uri: str, workspace_uri: str | None) -> tuple[GatewaySearchWorkspaceOwnerDTO, str | None]:
    parsed = parse_resource_uri(uri)
    if parsed.kind == "files" and parsed.scope == "gateway":
        if workspace_uri is None:
            raise ValueError("Gateway 挂载目录需要指定执行搜索的 workspace_uri")
        owner = _workspace_owner(workspace_uri)
        if owner.gateway_id != parsed.scope_id or parsed.gateway_authority not in {None, owner.gateway_id}:
            raise ValueError("挂载目录与工作区不属于同一 Gateway")
    elif workspace_uri is not None:
        raise ValueError("仅 Gateway 挂载目录需要 workspace_uri")
    elif parsed.kind == "workspace":
        return _workspace_owner(uri), None
    elif parsed.kind == "files" and parsed.scope == "workspace":
        owner = GatewaySearchWorkspaceOwnerDTO(
            gateway_id=parsed.gateway_authority or require_current_gateway_id("工作区搜索"), workspace_id=parsed.scope_id,
        )
    else:
        raise ValueError("请选择工作区或文件目录 URI")
    return owner, _qualified_uri(uri, owner.gateway_id)


def _root_fields(owner: GatewaySearchWorkspaceOwnerDTO, directory: str | None) -> dict[str, str]:
    if directory is None:
        return {"uri": _workspace_uri(owner)}
    fields = {"uri": directory}
    if parse_resource_uri(directory).scope == "gateway":
        fields["workspace_uri"] = _workspace_uri(owner)
    return fields


class ToolFileRoot(WorkspaceFileSearchTargetDTO):
    uri: str = Field(description="工作区根 URI 或 files 目录 URI")
    workspace_uri: str | None = Field(default=None, description="仅 Gateway 挂载目录需要指定执行搜索的工作区 URI")

    def as_target(self) -> FederatedFileSearchTargetDTO:
        owner, directory = _search_root(self.uri, self.workspace_uri)
        return FederatedFileSearchTargetDTO(owner=owner, target=WorkspaceFileSearchTargetDTO(
            uri=directory, search_options=self.search_options, max_bytes=self.max_bytes,
        ))


def _file_root(target: FederatedFileSearchTargetDTO) -> dict:
    return {**target.target.model_dump(exclude={"uri"}), **_root_fields(target.owner, target.target.uri)}


_FileRoot = Annotated[
    FederatedFileSearchTargetDTO, ValidateAs(ToolFileRoot, ToolFileRoot.as_target), PlainSerializer(_file_root),
]


class ToolSearchQuery(FederatedSearchQueryDTO):
    file_targets: tuple[_FileRoot, ...] = Field(default=(), max_length=MAX_SEARCH_BRANCHES)


class ToolBranch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uri: str | None = None
    workspace_uri: str | None = None
    diagnostics: FederatedDiagnosticLogTargetDTO | None = None
    category: str
    operation: str = "name"

    def as_branch(self) -> FederatedSearchBranchKeyDTO:
        if self.uri is None and self.workspace_uri is not None:
            raise ValueError("挂载目录续查缺少目录 URI")
        owner, directory = _search_root(self.uri, self.workspace_uri) if self.uri is not None else (None, None)
        return FederatedSearchBranchKeyDTO(owner=owner, resource_uri=directory, diagnostics=self.diagnostics,
                                           category=self.category, operation=self.operation)


def _branch_key(branch: FederatedSearchBranchKeyDTO) -> dict:
    key = branch.model_dump(mode="json", exclude={"owner", "resource_uri"}, exclude_none=True)
    if branch.owner is not None:
        key.update(_root_fields(branch.owner, branch.resource_uri))
    return key


class ToolContinuation(FederatedSearchContinuationDTO):
    branch: Annotated[
        FederatedSearchBranchKeyDTO, ValidateAs(ToolBranch, ToolBranch.as_branch), PlainSerializer(_branch_key),
    ]


def _context_page(result: SessionContextReadResultDTO | SessionContextSearchResultDTO, gateway_id: str | None) -> dict:
    # returned_chars 度量的是原协议页。只投影地址字段，不改写正文、工具载荷及封存来源。
    page = result.model_dump(mode="json", exclude={"resource_identity", "scope", "returned_chars"})
    page["uri"] = _qualified_uri(result.uri, gateway_id)
    for item in page["items" if isinstance(result, SessionContextReadResultDTO) else "matches"]:
        item.pop("resource_identity")
        item.pop("scope")
        if item.get("kind") == "workspace":
            data = item["data"]
            item["uri"] = _workspace_uri(GatewaySearchWorkspaceOwnerDTO(
                gateway_id=data.pop("gateway_id"), workspace_id=data.pop("workspace_id"),
            ))
        elif item["uri"]:
            item["uri"] = _qualified_uri(item["uri"], gateway_id)
            if item.get("kind") == "session":
                item["data"].pop("workspace_id")
                item["data"].pop("session_id")
    for error in page["partial_errors"]:
        if error["resource_identity"] == result.resource_identity:
            del error["resource_identity"]
            error["uri"] = page["uri"]
    return page


def _search_event(event: FederatedSearchEventDTO) -> dict:
    # scope 和分支键供续查原样传回。命中地址按分支归属生成，不能套用发起端 Gateway。
    thread_ids = {"workspace_id", "session_id", "thread_id"}
    data = event.model_dump(mode="json", exclude={"page": {
        "context": True, "catalog": True, "files": True, "workspace_id": True,
        "threads": {"items": {"__all__": thread_ids}},
        "messages": {"items": {"__all__": {"thread": thread_ids}}},
    }})
    if event.scope is not None:
        frozen = data["scope"]["scope"]
        del frozen["owners"]
        frozen["uris"] = [_workspace_uri(owner) for owner in event.scope.scope.owners]
        for item, branch in zip(data["scope"]["branches"], event.scope.branches, strict=True):
            del item["owner"]
            item["uri"] = _workspace_uri(branch.owner)
    if event.branch is not None:
        data["branch"]["branch"] = _branch_key(event.branch.branch)
    if event.summary is not None:
        for item, outcome in zip(data["summary"]["branches"], event.summary.branches, strict=True):
            item["branch"] = _branch_key(outcome.branch)
    if event.page is None:
        return data
    assert event.branch is not None and event.branch.branch.owner is not None
    owner = event.branch.branch.owner
    if event.page.files is not None:
        root = event.branch.branch.resource_uri or resource_display_uri(
            scope="workspace", scope_id=owner.workspace_id, kind="files", tail_segments=("root",),
        )
        data["page"]["files"] = qualify_navigation_result(
            event.page.files, uri=root, gateway_id=owner.gateway_id,
        ).model_dump(mode="json")
    if event.page.context is not None:
        data["page"]["context"] = _context_page(event.page.context, owner.gateway_id)
    if event.page.catalog is not None:
        catalog = event.page.catalog
        data["page"]["catalog"] = {
            **catalog.model_dump(mode="json", exclude={"items"}),
            "items": [
                {"kind": hit.node.kind, "name": hit.node.name, "relative_path": hit.relative_path,
                 "uri": resource_display_uri(scope="workspace", scope_id=owner.workspace_id, kind=hit.node.kind,
                                             tail_segments=(hit.node.node_id,), gateway_authority=owner.gateway_id)}
                for hit in catalog.items
            ],
        }
    return data


def context_result_json(result: SessionContextReadResultDTO | SessionContextSearchResultDTO | GatewayContextSearchResultDTO) -> str:
    if isinstance(result, GatewayContextSearchResultDTO):
        return to_json({"events": [_search_event(event) for event in result.events]}).decode()
    return to_json(_context_page(result, get_current_gateway_id())).decode()


class DiscoverWorkspacesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(default="", max_length=512, description="按名称、ID 或 Gateway 导航归属发现工作区，不读取会话正文。")
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None
    include_folders: bool = False


class SearchResourcesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    queries: tuple[ToolSearchQuery, ...] = Field(min_length=1, max_length=8, description=(
        "领域查询：catalog/thread 使用 name、fuzzy；message/tool_result/llm_request 使用 content、literal；"
        "file 支持 name/fuzzy 和 content/literal；context/content 保留原有效上下文，支持 literal/regex。"
        "file_targets 每项传工作区或目录 uri 及文件条件，上下文来源／大小写／字符预算放在 context，不扫描未选类别。"
    ))
    scope: ToolSearchScope | None = Field(default=None, description=(
        "省略时只查发起工具所属工作区；selected 的 uris 直接使用 discover_workspaces 返回的工作区 URI 列表，all 为当前 Gateway 全部登记工作区，"
        "resume 使用此前返回的冻结 scope。没有命中不扩大范围。"
    ))
    continuations: tuple[ToolContinuation, ...] = ()
    max_results: int = Field(default=200, ge=0, le=1000)
    connection_id: str | None = Field(default=None, min_length=1, max_length=256, description=(
        "明确选择一个远端工作区时可指定其 Gateway 连接；续页及读取该分支的历史沿用此连接。"
    ))


def create_discover_workspaces_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def discover_workspaces(
        query: str = "", limit: int = 50, cursor: str | None = None, include_folders: bool = False,
    ) -> str:
        try:
            result = await context.workspace_session_context_client.resource_search.discover_workspaces(
                query=query, limit=limit, cursor=cursor, include_folders=include_folders,
                request_id=context.invocation_context.require_operation_id("discover_workspaces"),
            )
        except WorkspaceSessionContextAccessError as error:
            raise ToolException(str(error)) from error
        payload = result.model_dump(mode="json", exclude={"items", "gateway_id"})
        payload["items"] = [
            {"uri": _workspace_uri(hit.owner), "name": hit.name, "breadcrumb_names": hit.breadcrumb_names}
            for hit in result.items
        ]
        return to_json(payload).decode()

    return StructuredTool.from_function(
        coroutine=discover_workspaces, name="discover_workspaces", args_schema=DiscoverWorkspacesInput,
        description="只读发现当前 Gateway 已登记工作区，返回可直接用于 read_context、search_context 或 search_resources 的工作区 URI、导航归属和独立 cursor；不连接、启动或激活工作区。",
        handle_tool_error=True,
    )


def create_search_resources_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def search_resources(
        queries: tuple[ToolSearchQuery, ...], scope: ToolSearchScope | None = None,
        continuations: tuple[ToolContinuation, ...] = (), max_results: int = 200,
        connection_id: str | None = None,
    ) -> str:
        selection = scope or GatewaySearchScopeRequest(mode="origin", origin=GatewaySearchWorkspaceOwnerDTO(
            gateway_id=require_current_gateway_id("search_resources"),
            workspace_id=context.session_context_query_service.workspace_id,
        ))
        request = FederatedSearchRequest(scope=selection, queries=queries, continuations=continuations, max_results=max_results)
        try:
            events = [_search_event(event) async for event in context.workspace_session_context_client.resource_search.search(
                request, request_id=context.invocation_context.require_operation_id("search_resources"),
                connection_id=connection_id,
            )]
        except WorkspaceSessionContextAccessError as error:
            raise ToolException(str(error)) from error
        return to_json(events).decode()

    return StructuredTool.from_function(
        coroutine=search_resources, name="search_resources", args_schema=SearchResourcesInput,
        description=(
            "在明确工作区范围只读搜索目录、Thread、文件、canonical 消息、工具结果、模型请求记录或有效上下文。"
            "返回联邦 scope/page/branch/end 事件、会话 URI 和 owner 独立 cursor；只对原冻结范围的分支显式续查或重试。"
            "已知工作区 URI 可直接选取；仅按名称寻找工作区时使用 discover_workspaces；精确单资源查询与读取使用 search_context/read_context。"
        ), handle_tool_error=True,
    )
