"""资源导航各执行边界共用的期限、信封预算与目标归属校验。"""

from __future__ import annotations

import asyncio
import math
import time
from contextvars import ContextVar
from threading import Event

from app.core.resource_uri import (
    ResourceUriGrammarError,
    parse_resource_uri,
    resource_display_uri,
)
from app.protocol.federation import FEDERATION_MALFORMED_FRAME, FederationError
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.resource_navigation import (
    ResourceNavigationBudget,
    ResourceNavigationNodeDTO,
    ResourceNavigationRequest,
    ResourceNavigationResultDTO,
)
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
    resource_navigation_node,
)

_navigation_cancelled: ContextVar[Event | None] = ContextVar("resource_navigation_cancelled", default=None)


def check_navigation_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise ResourceFileOperationError("output_limit_exceeded", "文件导航超过本次总期限", reason="deadline")
    cancelled = _navigation_cancelled.get()
    if cancelled is not None and cancelled.is_set():
        raise asyncio.CancelledError


class ResourceFileOperationError(ValueError):
    """文件执行失败与 URI grammar/归属解析失败保持独立错误域。"""

    def __init__(self, code: str, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.code, self.reason = code, reason

    def detail(self) -> dict[str, object]:
        return {"owner": "resource_file_operations", "code": self.code,
                "reason": self.reason, "message": str(self)}

    def search_detail(self) -> dict[str, object]:
        detail = self.detail()
        if self.reason in {"invalid_cursor", "stale_cursor"}:
            detail["requery"] = True
        return detail


NAVIGATION_DEADLINE_HEADER = "X-Backyard-Resource-Navigation-Deadline"


def navigation_deadline(
    request: ResourceNavigationBudget, *, deadline: float | None = None,
    deadline_at: str | float | None = None,
) -> float:
    """查询限制不随路由改变；执行期限只能扣减，跨进程复用联邦 UTC 期限语义。"""
    now = time.monotonic()
    effective = min(now + request.timeout_ms / 1000, deadline) if deadline is not None else now + request.timeout_ms / 1000
    if deadline_at is not None:
        try:
            timestamp = float(deadline_at)
            if not math.isfinite(timestamp):
                raise ValueError
        except (ValueError, TypeError) as error:
            raise ResourceFileOperationError("execution_failed", "文件导航执行期限无效", reason="invalid_deadline") from error
        effective = min(effective, now + (timestamp - time.time()))
    check_navigation_deadline(effective)
    return effective


def navigation_deadline_at(deadline: float) -> float:
    check_navigation_deadline(deadline)
    return time.time() + (deadline - time.monotonic())


def reserve_navigation_envelope(request: ResourceNavigationRequest, request_id: str) -> ResourceNavigationRequest:
    """原生查询在生产页时预留实际 HTTP 信封，不在交付后截断或重跑。"""
    if request.operation != "list" and not (request.operation == "search" and request.search_mode in {"glob", "content"}):
        return request
    overhead = len(APIResponse(data={}, request_id=request_id).model_dump_json().encode()) - 2
    return request.model_copy(update={"max_response_bytes": request.max_response_bytes - overhead})


def qualify_navigation_result(
    result: ResourceNavigationResultDTO, *, uri: str, gateway_id: str,
) -> ResourceNavigationResultDTO:
    """各边界共用归属校验；文件匹配必须属于已返回节点及原请求根。"""
    root = parse_resource_uri(uri, local_gateway_id=gateway_id)
    try:
        resource_navigation_node(root, resource_shape=result.node.resource_shape)
    except ResourceUriResolveError as error:
        raise FederationError(FEDERATION_MALFORMED_FRAME, "导航响应的节点形态不符合资源根合同") from error

    canonical_root = root
    if result.node.canonical_uri is not None:
        try:
            canonical_root = parse_resource_uri(result.node.canonical_uri, local_gateway_id=gateway_id)
        except ResourceUriGrammarError as error:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文件规范引用包含非法 URI") from error
        if (root.kind != "files" or canonical_root.gateway_authority is not None
                or (canonical_root.scope, canonical_root.scope_id, canonical_root.kind) != (root.scope, root.scope_id, root.kind)
                or len(canonical_root.tail_segments) != len(root.tail_segments)
                or canonical_root.tail_segments[:1] != root.tail_segments[:1]):
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文件规范引用改变资源根或归属")

    def qualify_uri(value: str, *, child: bool, canonical: bool = False) -> str:
        try:
            resource = parse_resource_uri(value, local_gateway_id=gateway_id)
        except ResourceUriGrammarError as error:
            raise FederationError(FEDERATION_MALFORMED_FRAME, "导航响应包含非法 URI") from error
        if resource.gateway_authority is not None or (resource.scope, resource.scope_id, resource.kind) != (root.scope, root.scope_id, root.kind):
            raise FederationError(FEDERATION_MALFORMED_FRAME, "导航响应改变资源归属")
        tail = resource.tail_segments
        boundary = canonical_root if canonical else root
        same_file = result.node.resource_shape == "file" and tail == boundary.tail_segments
        if (not child and tail != boundary.tail_segments) or (child and not same_file and (len(tail) <= len(boundary.tail_segments) or tail[:len(boundary.tail_segments)] != boundary.tail_segments)):
            raise FederationError(FEDERATION_MALFORMED_FRAME, "导航响应越出请求根")
        return resource_display_uri(scope=resource.scope, scope_id=resource.scope_id, kind=resource.kind,
            tail_segments=tail, gateway_authority=None if canonical else gateway_id)

    file_uris = {node.uri for node in result.entries if node.resource_shape == "file"}
    if any(match.uri not in file_uris for match in (*result.matches, *result.contexts, *result.counts)):
        raise FederationError(FEDERATION_MALFORMED_FRAME, "搜索匹配没有对应的文件节点")
    def qualify_node(node: ResourceNavigationNodeDTO, *, child: bool) -> ResourceNavigationNodeDTO:
        canonical = node.canonical_uri
        if canonical is not None and (result.node.canonical_uri is None or (
            canonical != result.node.canonical_uri + node.uri[len(result.node.uri):]
        )):
            raise FederationError(FEDERATION_MALFORMED_FRAME, "文件节点的规范引用与本次根不配对")
        return node.model_copy(update={"uri": qualify_uri(node.uri, child=child),
            "canonical_uri": None if canonical is None else qualify_uri(canonical, child=child, canonical=True)})

    return result.model_copy(update={
        "node": qualify_node(result.node, child=False),
        "entries": tuple(qualify_node(node, child=True) for node in result.entries),
        "matches": tuple(match.model_copy(update={"uri": qualify_uri(match.uri, child=True)}) for match in result.matches),
        "counts": tuple(count.model_copy(update={"uri": qualify_uri(count.uri, child=True)}) for count in result.counts),
        "skip_examples": tuple(qualify_uri(uri, child=True) for uri in result.skip_examples),
        "contexts": tuple(line.model_copy(update={"uri": qualify_uri(line.uri, child=True)}) for line in result.contexts),
    })
