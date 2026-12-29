"""模型和目标工作区共用的文本修改入口；工具层只投影参数与回执。"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import httpx

from app.core.execution_identity import (
    get_current_gateway_id,
    require_current_gateway_id,
)
from app.core.failures import mark_public_failure
from app.core.path_utils import is_resource_uri_input
from app.core.resource_uri import (
    file_uri_child,
    file_uri_root,
    parse_resource_uri,
    resource_display_uri,
)
from app.protocol.federation import FederationError
from app.schemas.internal_v2.text_mutation import (
    MAX_MUTATION_REQUEST_BYTES,
    CreateText,
    EditText,
    PatchText,
    TextMutation,
    TextMutationReceiptDTO,
    TextMutationRequest,
    TextMutationTransferDTO,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.gateway_text_mutation import (
    GatewayTextMutation,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_files.text_mutation import (
    TextEdit,
    TextMutationOutputLimitError,
    TextWriteAuthorization,
    execute_text_mutation,
    resolve_text_target,
    text_mutation_failure,
)
from app.services.infrastructure.workspace_files.text_patch.executor import (
    PatchPreparation,
)
from app.services.infrastructure.workspace_files.text_patch.models import DiffError
from app.services.infrastructure.workspace_files.text_publication import (
    FilePreimage,
)
from app.services.infrastructure.workspace_files.text_transfer import (
    mutation_file_uris,
    unconfirmed_text_mutation,
)

logger = logging.getLogger(__name__)


class WorkspaceTextMutationOwner:
    def __init__(self, *, paths: WorkspaceFilePaths, gateway: GatewayTextMutation | None = None) -> None:
        self._paths, self._gateway = paths, gateway

    def execute(self, request: TextMutation, *, authorize: TextWriteAuthorization | None = None) -> dict[str, object]:
        routed = self._routed_command(request)
        if routed is None:
            return self._execute_local(request, *resolve_text_target(self._paths, request.target), authorize=authorize)
        # 源端只核声明 URI 和本次工具规则；绝不以本机路径参与对端解析。
        for uri in mutation_file_uris(routed):
            if authorize is not None:
                authorize(uri, None)
        payload = TextMutationRequest.from_command(routed)
        if len(payload.model_dump_json(exclude_none=True).encode("utf-8")) + 4096 > MAX_MUTATION_REQUEST_BYTES:
            raise TextMutationOutputLimitError("文本修改请求超过传输预算，尚未发送")
        try:
            return self._gateway.execute(payload).receipt.model_dump(exclude_none=True)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError, FederationError) as error:
            logger.exception("远端文本修改未得到有效回执，保留原目标核实")
            return unconfirmed_text_mutation(routed, error)

    def _routed_command(self, request: TextMutation) -> TextMutation | None:
        if not is_resource_uri_input(request.target):
            return None
        parsed = parse_resource_uri(request.target, local_gateway_id=get_current_gateway_id())
        if parsed.gateway_authority is None and not (parsed.scope == "workspace" and parsed.scope_id != self._paths.workspace_id):
            return None
        if parsed.scope != "workspace" or parsed.kind not in {"files", "attachments"} or self._gateway is None:
            raise ResourceUriResolveError("capability_denied", "此目标尚无已授权的文本写入 owner")
        if not isinstance(request, PatchText):
            _require_file_name(parsed.tail_segments)
        return request.model_copy(update={"target": resource_display_uri(
            scope=parsed.scope, scope_id=parsed.scope_id, kind=parsed.kind, tail_segments=parsed.tail_segments,
            gateway_authority=parsed.gateway_authority or require_current_gateway_id("文本修改目标"),
        )})

    def execute_transfer(self, payload: TextMutationRequest) -> TextMutationTransferDTO:
        """目标 HTTP 入口只执行本机固定 owner，禁止递归 relay。"""
        command = payload.command
        if len(payload.model_dump_json(exclude_none=True).encode("utf-8")) > MAX_MUTATION_REQUEST_BYTES:
            result = text_mutation_failure(TextMutationOutputLimitError("文本修改请求超过目标预算，尚未发布"))
        else:
            try:
                actual, uri = resolve_text_target(self._paths, command.target)
                declared = parse_resource_uri(command.target, local_gateway_id=get_current_gateway_id())
                if uri != declared.display_uri:
                    raise ResourceUriResolveError("capability_denied", "目标路径拼写与声明不符，请使用目标机返回的规范 URI")
                result = self._execute_local(command, actual, uri, authorize=self._require_transfer_target,
                                             max_receipt_bytes=payload.max_response_bytes)
            except (OSError, RuntimeError, ValueError) as error:
                result = text_mutation_failure(error)
        transfer = TextMutationTransferDTO(receipt=TextMutationReceiptDTO.model_validate(result))
        if len(transfer.model_dump_json().encode("utf-8")) + 512 > payload.max_response_bytes:
            transfer = TextMutationTransferDTO(receipt=TextMutationReceiptDTO.model_validate(
                unconfirmed_text_mutation(command, TextMutationOutputLimitError("逐路径回执超过传输预算"))))
        return transfer

    def _require_transfer_target(self, uri: str, native_path: str | None) -> None:
        # 来源仅能核准声明的工作区文件，目标不能借目录链接改写其它路径后再报告回执漂移。
        parsed = parse_resource_uri(uri)
        if parsed.kind == "files" and self._paths.workspace.joinpath(*parsed.tail_segments[1:]).as_posix() != native_path:
            raise ResourceUriResolveError("capability_denied", "跨端写入路径经链接指向未声明的文件")

    def _execute_local(self, request: TextMutation, actual: Path, uri: str, *, authorize: TextWriteAuthorization | None,
                       max_receipt_bytes: int | None = None) -> dict[str, object]:
        if isinstance(request, PatchText):
            preparation = PatchPreparation(request.input)
            try:
                result = execute_text_mutation(
                    paths=self._paths, root=actual, root_uri=uri, edits=preparation.edits, patch=True,
                    explanation=request.explanation, authorize=authorize, max_receipt_bytes=max_receipt_bytes,
                )
            except ValueError as error:
                # V4A 格式错误保留公开类型；内容版本冲突不归入补丁语法。
                if type(error) is ValueError:
                    raise DiffError(str(error)) from error
                raise
            result["fuzz"] = preparation.fuzz
            return result
        parsed = parse_resource_uri(uri)
        relative = _require_file_name(parsed.tail_segments)
        parent_uri = file_uri_child(file_uri_root(uri), *parsed.tail_segments[1:-1])

        def prepare(before: FilePreimage | None) -> bytes:
            return request.content.encode("utf-8") if isinstance(request, CreateText) else _edit(request, before)

        result = execute_text_mutation(
            paths=self._paths, root=actual.parent, root_uri=parent_uri, authorize=authorize, max_receipt_bytes=max_receipt_bytes,
            edits=[TextEdit(relative, "add" if isinstance(request, CreateText) else "update", prepare)],
        )
        result["target"] = uri
        return result

    async def execute_async(self, request: TextMutation, *, authorize: TextWriteAuthorization | None = None) -> dict[str, object]:
        fixed = self._routed_command(request)
        if fixed is None:
            _, uri = await asyncio.to_thread(resolve_text_target, self._paths, request.target)
            fixed = request.model_copy(update={"target": uri})
        # 生命周期留在调用者事件循环；工作线程继续记录实际发布结果。
        try:
            return await asyncio.to_thread(self.execute, fixed, authorize=authorize)
        except asyncio.CancelledError as error:
            receipt = unconfirmed_text_mutation(fixed, error)
            receipt.update(code="cancellation_requested", error="文件调用等待已取消，目标尚未确认停止")
            # 保留标准 CancelledError，asyncio.timeout 才能正确收敛自身的超时。
            raise asyncio.CancelledError(TextMutationReceiptDTO.model_validate(receipt)) from error


def _require_file_name(segments: tuple[str, ...]) -> str:
    if len(segments) == 1:
        raise ResourceUriResolveError("capability_denied", "文本写入必须指定具体文件，不能把目录根当成文件")
    return segments[-1]


def _edit(request: EditText, before: FilePreimage | None) -> bytes:
    if before is None:
        error = FileNotFoundError("精确编辑的目标文件不存在")
        raise mark_public_failure(error, str(error))
    if not request.old_string or request.old_string == request.new_string:
        raise ValueError("old_string 必须非空且与 new_string 不同")
    original = before.content.decode("utf-8")
    occurrences = original.count(request.old_string)
    if occurrences == 0 or (not request.replace_all and occurrences != 1):
        raise ValueError(f"精确编辑匹配数量无效: occurrences={occurrences}; 需要唯一匹配或明确 replace_all")
    return original.replace(request.old_string, request.new_string, -1 if request.replace_all else 1).encode("utf-8")
