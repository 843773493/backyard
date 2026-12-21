from __future__ import annotations

import io
import json
import logging
import os
import re
from dataclasses import replace
from pathlib import Path

import pytest
from backyard_plugin_sdk.logging import (
    APPLICATION_LOG_HANDLER_NAME,
    RuntimeLoggingApply,
    RuntimeLoggingConflictError,
    apply_runtime_logging,
    configure_application_logging,
    runtime_logging_state,
)
from backyard_plugin_sdk.request_context import (
    reset_current_request_id,
    set_current_request_id,
)

from tests.support.runtime_logging import isolated_root_logger as isolated_root_logger


def test_managed_startup_applies_revision_before_first_log_and_does_not_replay_on_lifespan(
    isolated_root_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = io.StringIO()
    monkeypatch.setattr("sys.stderr", output)
    monkeypatch.delenv("BACKYARD_RUNTIME_LOG_SINK", raising=False)
    monkeypatch.setenv("BACKYARD_RUNTIME_LOGGING", json.dumps({"revision": "startup-r1", "level": "warning", "pretty": False}))
    configure_application_logging(service="backend")
    initial = runtime_logging_state()
    assert (initial.applied_revision, initial.level, initial.pretty) == ("startup-r1", "warning", False)
    logging.getLogger("app.startup").info("首次日志已过滤")
    assert output.getvalue() == ""
    apply_runtime_logging(runtime_instance_id=initial.runtime_instance_id, revision="hot-r2", expected_revision="startup-r1", level="error", pretty=True)
    configure_application_logging(service="backend")
    current = runtime_logging_state()
    assert current == replace(initial, applied_revision="hot-r2", level="error", pretty=True)


@pytest.mark.parametrize("payload", [
    {}, {"revision": None, "level": "info", "pretty": True},
    {"revision": "r1", "level": "info", "pretty": "false"},
    {"revision": "r1", "level": 1, "pretty": False},
    {"revision": "r1", "level": "warn", "pretty": False},
    {"revision": "r1", "level": "info", "pretty": False, "extra": 1},
])
def test_malformed_managed_logging_startup_is_rejected_before_readiness(
    isolated_root_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object],
) -> None:
    monkeypatch.setenv("BACKYARD_RUNTIME_LOGGING", json.dumps(payload))
    with pytest.raises((ValueError, TypeError)):
        configure_application_logging(service="backend")


@pytest.mark.parametrize("pretty", [True, False])
def test_real_logging_entry_has_process_identity_and_no_invented_owner(
    isolated_root_logger: logging.Logger, pretty: bool,
) -> None:
    stream = io.StringIO()
    handler = configure_application_logging(service="backend", pretty=pretty, stream=stream)
    logging.getLogger("app.test").info("中文 DEBUG 正文\n第二行")
    rendered = stream.getvalue()
    assert handler.name == APPLICATION_LOG_HANDLER_NAME
    assert re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rendered)
    assert f"service=backend pid={os.getpid()} runtime_instance_id=" in rendered
    assert "logger=app.test" in rendered
    assert "中文 DEBUG 正文\n第二行\n" in rendered
    assert not any(f"{field}=" in rendered for field in (
        "workspace_id", "session_id", "thread_id", "request_id", "job_id", "turn_id", "execution_id",
    ))


@pytest.mark.parametrize("level,expected", [
    (" DEBUG ", ["debug", "info", "warning", "error", "critical"]),
    ("info", ["info", "warning", "error", "critical"]),
    (logging.WARNING, ["warning", "error", "critical"]),
    ("error", ["error", "critical"]),
    ("critical", ["critical"]),
])
def test_logging_filters_all_five_levels(
    isolated_root_logger: logging.Logger, level: str | int, expected: list[str],
) -> None:
    stream = io.StringIO()
    configure_application_logging(service="gateway", level=level, pretty=False, stream=stream)
    logger = logging.getLogger("app.test")
    for name in ("debug", "info", "warning", "error", "critical"):
        getattr(logger, name)(f"诊断 {name}")
    assert re.findall(r"level=(\w+)", stream.getvalue()) == expected


def test_context_and_exception_keep_original_stack_without_leaking_request_scope(
    isolated_root_logger: logging.Logger,
) -> None:
    stream = io.StringIO()
    configure_application_logging(service="gateway", stream=stream)
    token = set_current_request_id("req-real")
    try:
        try:
            raise RuntimeError("原始异常 中文")
        except RuntimeError:
            logging.getLogger("app.test").exception(
                "请求失败", extra={
                    "workspace_id": "workspace-real", "thread_id": "thread-real",
                    "job_id": "job-real", "turn_id": "turn-real", "execution_id": "execution-real",
                },
            )
    finally:
        reset_current_request_id(token)
    output = stream.getvalue()
    assert ('workspace_id="workspace-real" thread_id="thread-real" request_id="req-real" '
            'job_id="job-real" turn_id="turn-real" execution_id="execution-real"') in output
    assert "Traceback (most recent call last):" in output
    assert Path(__file__).name in output
    assert "RuntimeError: 原始异常 中文" in output
    stream.seek(0)
    stream.truncate()
    logging.getLogger("app.test").info("作用域已结束")
    assert "request_id=" not in stream.getvalue()


def test_reconfiguration_preserves_instance_and_unifies_uvicorn_handlers(
    isolated_root_logger: logging.Logger,
) -> None:
    stream = io.StringIO()
    legacy = io.StringIO()
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = [logging.StreamHandler(legacy)]
        logger.propagate = False
        logger.setLevel(logging.ERROR)
    first = configure_application_logging(service="backend", stream=stream)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).info("单次 %s", name)
    second = configure_application_logging(service="backend", level="debug", stream=stream)
    logging.getLogger("uvicorn.error").debug("调整后")
    assert first is second
    assert [handler for handler in isolated_root_logger.handlers
            if handler.name == APPLICATION_LOG_HANDLER_NAME] == [first]
    assert isolated_root_logger.level == logging.DEBUG
    assert legacy.getvalue() == ""
    assert stream.getvalue().count("单次 ") == 3
    assert stream.getvalue().count("调整后") == 1
    identities = re.findall(r"runtime_instance_id=([0-9a-f]+)", stream.getvalue())
    assert len(identities) == 4
    assert len(set(identities)) == 1


@pytest.mark.parametrize("level", ["verbose", "", "warn", True, 15])
def test_application_logging_rejects_unknown_level(
    isolated_root_logger: logging.Logger, level: str | int,
) -> None:
    with pytest.raises(ValueError, match="不支持的日志级别"):
        configure_application_logging(service="backend", level=level)


@pytest.mark.parametrize("pretty", ["false", 1, [], {}])
def test_pretty_requires_boolean(
    isolated_root_logger: logging.Logger, pretty: object,
) -> None:
    with pytest.raises(TypeError, match="必须是布尔值"):
        configure_application_logging(service="backend", pretty=pretty)  # type: ignore[arg-type]


def test_sink_failure_raises_original_error_once(isolated_root_logger: logging.Logger) -> None:
    original = OSError("日志磁盘写入失败")

    class BrokenStream(io.StringIO):
        calls = 0

        def write(self, content: str) -> int:
            self.calls += 1
            raise original

    stream = BrokenStream()
    configure_application_logging(service="backend", stream=stream)
    with pytest.raises(OSError) as failure:
        logging.getLogger("app.test").error("不能静默失败")
    assert failure.value is original
    assert stream.calls == 1


def test_revision_cas_and_idempotence_control_actual_handler(
    isolated_root_logger: logging.Logger,
) -> None:
    stream = io.StringIO()
    configure_application_logging(service="backend", stream=stream)
    original = runtime_logging_state()
    apply = RuntimeLoggingApply(runtime_instance_id=original.runtime_instance_id,
                                revision="r1", expected_revision=None, level=" DEBUG ", pretty=False)
    applied = apply_runtime_logging(**apply.model_dump())
    assert applied.level == "debug" and applied.pretty is False
    assert apply_runtime_logging(**apply.model_dump()) == applied
    assert stream.getvalue().count("应用产品日志设置: revision=r1") == 1
    with pytest.raises(RuntimeLoggingConflictError, match="设置不一致"):
        apply_runtime_logging(**apply.model_copy(update={"pretty": True}).model_dump())
    with pytest.raises(RuntimeLoggingConflictError, match="运行实例已变化"):
        apply_runtime_logging(**apply.model_copy(update={"runtime_instance_id": "old-instance"}).model_dump())
    with pytest.raises(RuntimeLoggingConflictError, match="当前 revision 已变化"):
        apply_runtime_logging(**apply.model_copy(update={"revision": "late"}).model_dump())
    assert runtime_logging_state() == applied
    changed = apply_runtime_logging(**apply.model_copy(update={
        "revision": "r2", "expected_revision": "r1", "level": "warning", "pretty": True,
    }).model_dump())
    logging.getLogger("app.test").debug("不能出现")
    logging.getLogger("app.test").warning("保留 WARNING")
    assert "不能出现" not in stream.getvalue()
    assert "[WARNING]" in stream.getvalue()
    assert changed.runtime_instance_id == original.runtime_instance_id
    with pytest.raises(RuntimeLoggingConflictError, match="当前 revision 已变化"):
        apply_runtime_logging(**apply.model_dump())
    assert runtime_logging_state() == changed
