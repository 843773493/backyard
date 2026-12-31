"""Agent 使用普通文件传输 owner，浏览器下载仍由用户确认。"""

from typing import Literal

from backyard_plugin_sdk.request_context import require_current_request_id
from deepagents.middleware.filesystem import _check_fs_permission
from deepagents.middleware.permissions import FilesystemPermission
from langchain_core.tools import BaseTool, tool

from app.agents.tool_invocation_context import ToolInvocationContext
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import require_current_gateway_id
from app.core.resource_uri import (
    ParsedResourceUri,
    file_uri_child,
    parse_resource_uri,
    resource_display_uri,
)
from app.schemas.internal_v2.session_navigation.operations import validate_operation_id
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryKeyDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileOperationReceiptDTO,
)
from app.schemas.internal_v2.workspace_file_transfers import (
    WorkspaceServerTransferStart,
)
from app.services.infrastructure.workspace_files.sending import (
    TRANSFER_PATH,
    WorkspaceServerFileSender,
)


def create_workspace_file_transfer_tool(
    sender: WorkspaceServerFileSender, context: ToolInvocationContext, permissions: list[FilesystemPermission] | None,
) -> BaseTool:
    def require_access(uri: str, permission: Literal["read", "write"]) -> None:
        target = parse_resource_uri(uri)
        if target.kind != "files" or target.scope != "workspace":
            raise ForbiddenError("文件传输工具仅允许普通工作区文件")
        path = "/" + "/".join(target.tail_segments[1:])
        if _check_fs_permission(permissions or [], permission, path) == "deny":
            raise ForbiddenError("当前 Agent 文件规则拒绝此传输路径")

    @tool
    async def workspace_file_transfer(
        action: Literal["start", "status", "pause", "cancel", "resume", "retry", "request_download"],
        target: str,
        source: str | None = None,
        operation_id: str | None = None,
        retry_path: str | None = None,
    ) -> dict:
        """在普通工作区之间发送服务器文件或目录，或查询、暂停、恢复、取消已有传输。

        target 使用带 Gateway ID 的工作区资源 URI。start 的 target 是目的目录，
        source 是当前 Gateway／工作区中带 Gateway ID 的普通文件或目录 URI。
        status、pause、cancel、resume、retry 同时提供原目标目录和 operation_id。
        retry 还需提供状态回执中未发布条目的 retry_path。
        用户要求下载文件或目录时，使用 request_download，target 复用工具返回的带 Gateway ID 的资源 URI。
        工具结果会显示供用户确认的下载按钮。
        接收回执只表示任务已登记，最终结果以 status 的回执为准。
        """
        local = require_current_gateway_id("Agent 文件传输")
        request_id = require_current_request_id("Agent 文件传输")
        addressed = parse_resource_uri(target)
        if addressed.gateway_authority is None:
            raise ValueError("Agent 文件传输需要固定目标 Gateway")
        unqualified = parse_resource_uri(target, local_gateway_id=addressed.gateway_authority).display_uri
        permission = "read" if action in {"status", "request_download"} else "write"
        require_access(target, permission)

        def target_file(uri: str) -> ParsedResourceUri:
            parsed = parse_resource_uri(uri, local_gateway_id=addressed.gateway_authority)
            if (parsed.scope, parsed.scope_id, parsed.kind, parsed.gateway_authority) != (
                "workspace", addressed.scope_id, "files", None,
            ):
                raise ForbiddenError("传输回执指向目标工作区以外的文件")
            return parsed

        def qualify(uri: str) -> str:
            parsed = target_file(uri)
            return resource_display_uri(
                scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind,
                tail_segments=parsed.tail_segments, gateway_authority=addressed.gateway_authority,
            )

        def directory_key(key: WorkspaceDirectoryKeyDTO) -> WorkspaceDirectoryKeyDTO:
            return key.model_copy(update={"root": qualify(key.root), "path": qualify(key.path)})

        def receipt_result(receipt: WorkspaceFileOperationReceiptDTO) -> dict:
            return receipt.model_copy(update={
                "created_path": qualify(receipt.created_path) if receipt.created_path is not None else None,
                "items": [item.model_copy(update={"path": qualify(item.path)}) for item in receipt.items],
                "directories": [item.model_copy(update={"directory_key": directory_key(item.directory_key)})
                                for item in receipt.directories],
                "snapshots": [item.model_copy(update={
                    "root_path": qualify(item.root_path), "path": qualify(item.path),
                    "directory_key": directory_key(item.directory_key),
                    "items": [entry.model_copy(update={"path": qualify(entry.path)}) for entry in item.items],
                }) for item in receipt.snapshots],
            }).model_dump(mode="json")

        async with sender.client(addressed.gateway_authority, addressed.scope_id, request_id) as client:
            if action == "request_download":
                response = await client.get("/api/v1/workspace/files/download", params={
                    "path": unqualified, "scope": "workspace", "check_only": "true",
                })
                response.raise_for_status()
                return {"state": "awaiting_user_confirmation", "download": {
                    "path": addressed.display_uri, "name": addressed.tail_segments[-1],
                    "gateway_id": addressed.gateway_authority, "workspace_id": addressed.scope_id,
                }}
            if action == "start":
                if source is None:
                    raise ValueError("开始服务器源传输需要明确 source")
                require_access(source, "read")
                directory = await sender.request(client, "/api/v1/workspace/files", method="GET",
                                                 params={"path": unqualified, "limit": 1})
                identity = context.require_operation_id("workspace_file_transfer")
                payload = WorkspaceServerTransferStart(
                    source_uri=source, target_gateway=addressed.gateway_authority, client_id=identity,
                    intent=WorkspaceFileMutationIntentDTO(
                        client_operation_id="op_" + identity.removeprefix("cop_")[:32], client_sequence=1,
                        expected_directory_revision=directory["directory_revision"], directory_key=directory["directory_key"],
                    ),
                )
            else:
                validate_operation_id(operation_id)
                route = f"{TRANSFER_PATH}/{operation_id}"
                details = await sender.request(client, route + "/details", method="GET")
                if details["directory"] != unqualified:
                    raise ForbiddenError("传输记录与请求的目标目录不一致")
                for item in details["receipt"]["items"]:
                    require_access(item["path"], permission)
                for relative in [*(value["path"] for value in details["files"]), *details["empty_directories"]]:
                    require_access(file_uri_child(target, *relative.split("/")), permission)
                if action == "status":
                    receipt = receipt_result(WorkspaceFileOperationReceiptDTO.model_validate(details["receipt"]))
                    # 消费 details 的轻量回执，保持按操作查询的输出范围。
                    return {**{key: receipt[key] for key in details["receipt"]},
                            "pause_requested": details["pause_requested"]}
                if action in {"pause", "cancel"}:
                    receipt = await sender.request(client, route + "/" + action)
                    return receipt_result(WorkspaceFileOperationReceiptDTO.model_validate(receipt))
                if details["server_source"] is None:
                    raise ValueError("浏览器上传必须由持有原文件的客户端继续")
                if action == "retry":
                    if retry_path is None:
                        raise ValueError("重试需要提供原传输未发布条目的 retry_path")
                    retry_path = target_file(retry_path).display_uri
                payload = WorkspaceServerTransferStart(
                    source_uri=details["server_source"], target_gateway=addressed.gateway_authority,
                    client_id=details["client_id"], intent=details["intent"], resume=True,
                    retry_path=retry_path if action == "retry" else details["retry_path"],
                )
        receipt = await sender.begin(payload, local_gateway=local, request_id=request_id,
                                     authorize_read=lambda uri: require_access(uri, "read"),
                                     authorize_write=lambda uri: require_access(uri, "write"))
        return receipt_result(receipt)

    workspace_file_transfer.metadata = {"backyard_receipt": "download"}
    return workspace_file_transfer
