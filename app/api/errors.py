"""API 适配层的统一异常翻译。"""

from __future__ import annotations

from collections.abc import Mapping

from backyard_plugin_sdk.failures import bounded_failure_text, failure_message
from fastapi import HTTPException

from app.abstractions.session_context import (
    ForkTargetAgentUnavailableError,
    SessionContextRevisionChangedError,
)
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.core.exceptions import ForbiddenError, NotFoundError, WorkspaceError
from app.core.failures import public_failure_message
from app.core.session_control_store.contracts import ThreadSelectionChangedError
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.domain.itemized.execution_steering import SteerTargetExpiredError
from app.protocol.federation import WORKSPACE_ERROR_DISCLOSURE_HEADER

__all__ = [
    "client_error_message",
    "forbidden_http_error",
    "not_found_http_error",
    "session_context_revision_http_error",
    "state_conflict_error",
    "state_conflict_http_error",
    "unimplemented_http_error",
    "workspace_business_error",
    "workspace_error_status",
]


def workspace_business_error(
    status_code: int, detail: str | Mapping[str, object], *, disclose: bool = True,
) -> HTTPException:
    """标记可联邦披露的原业务结果，保留本机 HTTP 响应形状。"""
    if disclose:
        if isinstance(detail, str):
            detail = bounded_failure_text(detail)
        else:
            detail = {key: bounded_failure_text(value) if isinstance(value, str) else value
                      for key, value in detail.items()}
    return HTTPException(status_code, detail=detail, headers={
        WORKSPACE_ERROR_DISCLOSURE_HEADER: "public" if disclose else "hidden",
    })


def session_context_revision_http_error(error: SessionContextRevisionChangedError, *, search: bool = False) -> HTTPException:
    """原上下文与统一搜索保留同一版本冲突信封。"""
    return workspace_business_error(409, {
        "code": "snapshot_changed", "expected_revision": error.expected_revision,
        "actual_revision": error.actual_revision, "message": str(error),
        **({"owner": "context_revision", "requery": True} if search else {}),
    })


def workspace_error_status(error: WorkspaceError) -> int:
    if isinstance(error, ForbiddenError):
        return 403
    if isinstance(error, NotFoundError):
        return 404
    return 500


def not_found_http_error(error: NotFoundError | KeyError) -> HTTPException:
    return HTTPException(status_code=404, detail=client_error_message(error))


def client_error_message(error: Exception) -> str:
    """抽取经脱敏的对外文本；KeyError 保留原参数文本。"""
    if (public_message := public_failure_message(error)) is not None:
        return public_message
    if isinstance(error, KeyError) and error.args and isinstance(error.args[0], str):
        return bounded_failure_text(error.args[0])
    return failure_message(error)


def unimplemented_http_error(error: RuntimeError) -> HTTPException:
    """把「服务端尚未实现的能力」落成 501，而不是无上下文的 500。"""
    return HTTPException(status_code=501, detail=client_error_message(error))


def state_conflict_error(error: ClientStateConflictError) -> HTTPException:
    """把「客户端可触发的状态冲突」按**类型**落成 409（唯一实现）。

    参数类型即契约：只接受 :class:`ClientStateConflictError`（及其子类）。服务端
    完整性故障是裸 ``RuntimeError``，不满足该注解，路由应当**不捕获**它，由
    ``TraceMiddleware`` 统一落 5xx 并保留完整服务端日志——而不是伪装成 409。

    这是本目录所有「状态冲突 → 409」入口的唯一实现：状态码与文本抽取都收敛在这里，
    各路由只负责把已类型化的异常交给它，不再逐路由手写
    ``HTTPException(status_code=409, detail=...)``，也不做任何消息字符串匹配。
    """
    return _state_conflict_http_exception(error)


def _state_conflict_http_exception(error: Exception) -> HTTPException:
    """状态冲突响应的唯一构造实现（两个公开入口共用，零重复）。"""
    message = client_error_message(error)
    if isinstance(error, SessionDeletionPendingError):
        return HTTPException(status_code=409, detail={"code": "session_deletion_pending", "message": message})
    if isinstance(error, SessionArchiveConflictError):
        return workspace_business_error(409, {
            "code": error.code, "session_id": error.session_id, "thread_id": error.thread_id,
            "reason": error.reason, "message": message,
        })
    if isinstance(error, ThreadSelectionChangedError):
        return HTTPException(status_code=409, detail={"code": "thread_selection_changed", "message": message})
    if isinstance(error, SteerTargetExpiredError):
        return HTTPException(status_code=409, detail={"code": "steer_target_expired", "reason": error.reason, "message": message})
    if isinstance(error, ForkTargetAgentUnavailableError):
        return workspace_business_error(409, {"owner": error.owner, "code": error.code, "message": message})
    return HTTPException(status_code=409, detail=message)


def state_conflict_http_error(error: Exception) -> HTTPException:
    """[过渡期] 尚未类型化的垂直链路按裸 ``RuntimeError`` 契约落 409。

    存在原因：仍有服务端未把「客户端可触发的状态冲突」换成
    :class:`ClientStateConflictError`。迁移目标是把这些 raiser 换成该类型、路由改调
    :func:`state_conflict_error`（按类型判定）并删除本函数；在那之前保留本函数以维持
    既有 409 契约（零回归）。

    它与 :func:`state_conflict_error` 共用 ``_state_conflict_http_exception`` 这一份
    状态码与文本抽取实现，不是双轨；区别只在声明的参数契约（宽 vs 精确）。
    """
    return _state_conflict_http_exception(error)


def forbidden_http_error(error: ForbiddenError) -> HTTPException:
    return HTTPException(status_code=workspace_error_status(error), detail=client_error_message(error))
