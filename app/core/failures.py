"""失败的公开事实与原始诊断共用出口。"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from typing import TypedDict, TypeVar

from backyard_plugin_sdk.failures import (
    DIAGNOSTIC_BYTES,
    PUBLIC_ERROR_BYTES,
    PublicError,
    bounded_failure_text,
    failure_message,
    format_failure_diagnostic,
    validation_issues,
)
from backyard_plugin_sdk.failures import (
    public_error as build_public_error,
)

from app.domain.context_compaction import ContextCapacityError

logger = logging.getLogger(__name__)

_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)[^\s,;'\"\)\]]+")
_FAILURE_LOCATION = re.compile(
    r"""(?i)(?P<url>https?://[^\s,'"<>]+)|(?<![\w:/])(?:[A-Za-z]:[\\/]|\\\\|/(?!/))[^\s,;'"|)]+"""
)
_REQUEST_ECHO = re.compile(
    r"""(?i)(?:["'](?:messages|instructions|input|tools|complete_input_dict|request_body)\\*["']\s*:|\b(?:request body|request_body|complete_input_dict)\s*[:=])"""
)


def _contains_absolute_path(value: str) -> bool:
    return _ABSOLUTE_PATH.search(value) is not None


def _provider_diagnostic(text: str, *, public: bool) -> str:
    # SDK 异常可能把请求 JSON 附在错误后。保留此前的原因，不解析或复制剩余载荷。
    match = _REQUEST_ECHO.search(text)
    if match:
        start = text.find("{", text.rfind("\n", 0, match.start()) + 1, match.start())
        text = text[:start if start >= 0 else match.start()] + "[已省略模型请求]"

    return redact_failure_locations(text, public=public)


def redact_failure_locations(text: str, *, public: bool = True) -> str:
    """只脱敏公开投影，原生位置仍保留在既有诊断中。"""
    def location(found: re.Match[str]) -> str:
        if url := found["url"]:
            return url.partition("?")[0].partition("#")[0]
        return "<path>" if public else found[0]

    return _FAILURE_LOCATION.sub(location, text)


_PROVIDER_FAILURE_ATTRIBUTE = "_backyard_provider_failure"
_PUBLIC_FAILURE_ATTRIBUTE = "_backyard_public_failure"
_HTTP_FAILURE_ATTRIBUTE = "_backyard_http_failure"
HTTP_FAILURE_HEADER = "X-Backyard-Error-Context"
_ProviderError = TypeVar("_ProviderError", bound=Exception)
_PublicError = TypeVar("_PublicError", bound=BaseException)


class HttpFailureContext(TypedDict, total=False):
    source: dict[str, str]
    target: dict[str, str]
    stage: str
    error_type: str
    status_code: int


def mark_http_failure(error: BaseException, context: HttpFailureContext) -> None:
    """传输边界只登记已知事实，保留原异常身份供既有重试与收尾消费。"""
    setattr(error, _HTTP_FAILURE_ATTRIBUTE, context)


def http_failure_context(error: BaseException | None) -> HttpFailureContext:
    """沿显式因果链寻找传输来源，业务包装不能丢失原失败位置。"""
    while error is not None:
        context: HttpFailureContext | None = getattr(error, _HTTP_FAILURE_ATTRIBUTE, None)
        if context is not None:
            return context.copy()
        error = error.__cause__
    return {}


def mark_public_failure(error: _PublicError, message: str | None = None) -> _PublicError:
    """由错误来源登记已核定的公开说明，保持原异常实例、类别和 cause。"""
    text = message if message is not None else f"{type(error).__name__}: {failure_message(error)}"
    setattr(error, _PUBLIC_FAILURE_ATTRIBUTE, bounded_failure_text(text))
    return error


def public_failure_message(error: BaseException) -> str | None:
    """只读取显式登记的说明，不根据异常类别或正文猜测是否可公开。"""
    return getattr(error, _PUBLIC_FAILURE_ATTRIBUTE, None)


def mark_provider_failure(
    error: _ProviderError, *, secrets: tuple[str | None, ...] = (),
    diagnostic_logger: logging.Logger | None = None,
) -> _ProviderError:
    """原来源消费当次凭据，只留下安全事实；多层捕获不重复提取原异常。"""
    if is_provider_failure(error):
        return error
    known_secrets = tuple(secret for secret in secrets if secret)
    # 为消费者覆盖 code/stage 预留 JSON 转义预算，保留同一安全原因树。
    def project_message(current: BaseException) -> str:
        reason = failure_message(current, secrets=known_secrets)
        return _provider_diagnostic(reason, public=True)

    fact = build_public_error(
        error, secrets=known_secrets, max_bytes=PUBLIC_ERROR_BYTES - 4096, project_message=project_message,
    )
    if diagnostic_logger is not None:
        report_failure(error, detail=f"模型上游请求失败: error={type(error).__name__}",
            diagnostic_logger=diagnostic_logger, secrets=known_secrets, provider_source=True)
    mark_public_failure(error, fact["message"])
    setattr(error, _PROVIDER_FAILURE_ATTRIBUTE, fact)
    return error


def is_provider_failure(error: BaseException) -> bool:
    """判断异常是否由 Provider 请求或其原始流迭代直接产生。"""
    return isinstance(getattr(error, _PROVIDER_FAILURE_ATTRIBUTE, None), dict)


def public_error(
    error: BaseException, *, code: str = "unknown_error", stage: str | None = None,
) -> PublicError:
    """Provider 只消费原来源已脱敏的原因树，其余异常复用 SDK 出口。"""
    fact: PublicError | None = getattr(error, _PROVIDER_FAILURE_ATTRIBUTE, None)
    if fact is None:
        def project_message(current: BaseException) -> str:
            # 仅文本包装的系统错误不能经嵌套 cause 重新公开诊断文件名。
            if current is not error and isinstance(error, OSError) and error.filename is None and isinstance(current, OSError):
                return _io_failure_message(current, include_filename=False)
            return execution_failure_message(current)

        result = build_public_error(
            error, code=code, stage=stage, project_message=project_message if stage == "agent_execution" else None,
        )
        if isinstance(error, ContextCapacityError):
            result["details"]["context_budget"] = error.public_budget_details()
        return result
    result = deepcopy(fact)
    result["message"] = public_failure_message(error) or result["message"]
    result["code"] = bounded_failure_text(code, max_bytes=256)
    if stage:
        result["details"]["stage"] = bounded_failure_text(stage, max_bytes=256)
    return result


def execution_failure_message(error: BaseException) -> str:
    """保留原执行分类，以及经过统一脱敏和预算处理的真实原因。"""
    if is_provider_failure(error):
        return failure_detail(error, stage="execution-provider", label="模型执行失败")
    if (message := public_failure_message(error)) is not None:
        return message
    from pydantic import ValidationError

    if isinstance(error, ValidationError):
        # 公开原因保留字段段与 code，但不回显输入值和本地绝对路径。
        reasons = "; ".join(
            f"{'.'.join(map(str, issue['path'])) or '<root>'}: {issue['message']} ({issue['code']})"
            for issue in validation_issues(error)[:5]
        )
        return bounded_failure_text(
            f"执行参数校验失败: error={type(error).__name__}, reason={reasons}"
        )
    if isinstance(error, sqlite3.Error):
        detail = (
            f"执行数据库失败: error={type(error).__name__}, "
            f"sqlite_errorcode={getattr(error, 'sqlite_errorcode', None)}"
        )
        reason = failure_message(error)
        if not _contains_absolute_path(reason):
            detail += f", reason={reason}"
        return bounded_failure_text(detail)
    # 有 filename 的系统错误明确属于文件操作；不从任意异常正文猜测文件或目标。
    if isinstance(error, OSError) and (
        not isinstance(error, TimeoutError)
        or error.errno is not None
        or error.filename is not None
        or error.filename2 is not None
    ):
        return _io_failure_message(error, include_filename=True)
    return failure_message(error)


def _io_failure_message(error: OSError, *, include_filename: bool) -> str:
    detail = f"执行系统 I/O 失败: error={type(error).__name__}, errno={error.errno}"
    if include_filename and error.errno is not None and error.filename is not None:
        detail += f", reason={error.strerror}, filename={error.filename!r}"
        if error.filename2 is not None:
            detail += f", filename2={error.filename2!r}"
    return bounded_failure_text(detail)


def file_access_error_detail(error: BaseException) -> str:
    """消费原文件 owner 的说明；未登记错误只公开已知文件事实。"""
    if is_provider_failure(error):
        # Provider 的系统错误不证明本地文件访问，不能把其路径和 strerror 当作文件诊断公开。
        if isinstance(error, OSError) and (error.filename is not None or error.filename2 is not None):
            return failure_detail(error, stage="execution-provider", label="模型执行失败", include_reason=False)
        return execution_failure_message(error)
    if (detail := public_failure_message(error)) is not None:
        return detail
    if isinstance(error, OSError):
        if error.errno is not None and error.filename is not None:
            return report_failure(error, detail=execution_failure_message(error))
        return failure_detail(error, stage="file-access", label="目标文件系统访问失败", include_reason=False)
    return str(error)


@contextmanager
def file_access(reference: str | None, stage: str) -> Iterator[None]:
    """原生文件访问保留原异常和目标原因，URI 继续承担资源定位。"""
    try:
        yield
    except OSError as error:
        if public_failure_message(error) is None and not is_provider_failure(error):
            detail = (f"文件访问失败: uri={reference}, stage={stage}, "
                      f"error={type(error).__name__}, errno={error.errno}, reason={error}")
            mark_public_failure(error, report_failure(error, detail=detail))
        raise


def tool_failure_detail(error: BaseException, *, stage: str, label: str) -> str:
    """文件 owner 已声明的说明保留。工具内部诊断路径只进入日志，不进入后续请求。"""
    if not is_provider_failure(error) and public_failure_message(error) is None:
        reason = failure_message(error)
        if _contains_absolute_path(reason) or _FAILURE_LOCATION.search(reason):
            from app.domain.itemized.errors import ItemSchemaError

            if isinstance(error, ItemSchemaError):
                reason = f"执行数据校验失败: error={type(error).__name__}"
            elif isinstance(error, OSError):
                reason = _io_failure_message(error, include_filename=False)
            else:
                reason = redact_failure_locations(reason)
            mark_public_failure(error, reason)
    return failure_detail(error, stage=stage, label=label)


def failure_detail(
    error: BaseException, *, stage: str, label: str, secrets: tuple[str, ...] = (),
    include_reason: bool = True,
) -> str:
    """始终记录脱敏诊断；调用方按错误字段职责决定是否公开原因。"""
    detail = f"{label}: stage={stage}, error={type(error).__name__}"
    if isinstance(error, OSError):
        detail += f", errno={error.errno}"
        if (winerror := getattr(error, "winerror", None)) is not None:
            detail += f", winerror={winerror}"
    elif isinstance(error, sqlite3.Error):
        detail += f", sqlite_errorcode={getattr(error, 'sqlite_errorcode', None)}"
    for coordinate in ("lineno", "colno", "pos"):
        if isinstance(value := getattr(error, coordinate, None), int):
            detail += f", {coordinate}={value}"
    if include_reason:
        detail += ", reason=" + (public_failure_message(error) or failure_message(error, secrets=secrets))
    return report_failure(error, detail=detail, secrets=secrets)


def report_failure(
    error: BaseException, *, detail: str,
    diagnostic_logger: logging.Logger = logger,
    extra: Mapping[str, object] | None = None,
    secrets: tuple[str, ...] = (),
    provider_source: bool = False,
) -> str:
    """沿原日志出口记录有界安全诊断，不重复输出原始堆栈。"""
    detail = bounded_failure_text(detail, secrets=secrets)
    diagnostic = (
        "" if is_provider_failure(error) else format_failure_diagnostic(
            error, secrets=secrets, max_bytes=DIAGNOSTIC_BYTES - len(detail.encode("utf-8")) - 1,
        )
    )
    if provider_source:
        diagnostic = _provider_diagnostic(diagnostic, public=False)
    try:
        diagnostic_logger.error("%s\n%s", detail, diagnostic, extra=extra)
    except Exception as sink_error:  # noqa: BLE001 — 不递归写入失败sink，原异常继续携带两份原因。
        # Provider 凭据已离开源边界，不能经 sink 的隐式 context 重读原异常。
        sink_diagnostic = (
            f"error={type(sink_error).__name__}, errno={getattr(sink_error, 'errno', None)}"
            if is_provider_failure(error) else format_failure_diagnostic(sink_error, secrets=secrets)
        )
        error.add_note("诊断日志输出失败：\n" + sink_diagnostic)
        detail += f", diagnostic_sink_error={type(sink_error).__name__}"
    return bounded_failure_text(detail)
