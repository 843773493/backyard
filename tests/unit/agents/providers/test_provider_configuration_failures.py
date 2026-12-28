"""模型构建失败在列表与首选模型入口共享公开事实，诊断不展开校验输入。"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import TypeAdapter, ValidationError

from app.core import failures
from app.runtime import provider_model
from app.runtime.agent_runtime import prepare_agent_model
from app.services.infrastructure.config_service import ConfigService


@pytest.fixture(params=["native", "native-text", "validation", "sqlite"])
def model_failure(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Exception, str]:
    location = tmp_path / "private-provider-build" / "credentials.json"
    if request.param in {"native", "native-text"}:
        try:
            location.read_bytes()
        except OSError as error:
            return (error if request.param == "native" else OSError(str(error))), str(location)
        raise AssertionError("缺失凭据文件必须失败")
    if request.param == "validation":
        with pytest.raises(ValidationError) as caught:
            TypeAdapter(dict[str, int]).validate_python({str(location): "invalid"})
        return caught.value, str(location)
    with closing(sqlite3.connect(":memory:")) as connection, pytest.raises(sqlite3.OperationalError) as caught:
        connection.execute("ATTACH DATABASE ? AS provider", (str(location),))
    return caught.value, str(location)


@pytest.fixture
def provider_config() -> dict[str, object]:
    return {"provider_id": "configuration-failure", "model_id": "test", "model": "test-model", "custom_llm_provider": "openai",
            "api_mode": {"protocol": "chat_completions", "model_info": {"supports_function_calling": True}}}


@pytest.fixture
def runtime_config(provider_config: dict[str, object]) -> ConfigService:
    return cast(ConfigService, SimpleNamespace(
        get_agent_runtime_config=lambda *_args, **_kwargs: {
            "models": [provider_config], "system_prompt": "test", "runtime_identity_description": "",
        },
        get_snapshot=lambda: None,
        use_snapshot=lambda _snapshot: nullcontext(),
        expand_llm_model=lambda recipe: {**provider_config, **recipe},
    ))


@pytest.mark.parametrize("changed,reason", [
    ({"custom_llm_provider": ""}, "custom_llm_provider"),
    ({"custom_llm_provider": "chatgpt"}, "auth.type='oauth'"),
    ({"api_mode": {"protocol": "anthropic_messages", "model_info": {"supports_reasoning": True},
                   "supports_reasoning": {"thinking_blocks": {"thinking": True}}}}, "custom_llm_provider='anthropic'"),
    ({"request_options": {"unknown_option": True}}, "不支持的字段"),
])
def test_local_configuration_rejection_is_shared_by_list_and_execution(provider_config, changed, reason):
    provider = {**provider_config, **changed}
    message = provider_model.provider_configuration_error(provider)
    assert reason in message
    with pytest.raises((TypeError, ValueError)) as caught:
        provider_model.build_model_from_provider(provider, {})
    assert str(caught.value) == message


@pytest.mark.parametrize("entry", ["availability", "selected"])
@pytest.mark.parametrize("broken_log", [False, True], ids=["logging", "broken-logging"])
def test_provider_native_failure_does_not_become_a_public_runtime_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path,
    model_failure: tuple[Exception, str], provider_config: dict[str, object], runtime_config: ConfigService,
    entry: str, broken_log: bool,
) -> None:
    error, location = model_failure
    original_args = error.args
    blocked = tmp_path / "provider-log-blocker"
    blocked.write_bytes(b"keep log obstruction")
    diagnostics: list[str] = []

    class FailingLog(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            diagnostics.append(record.getMessage())
            with (blocked / "service.log").open("a", encoding="utf-8"):
                pass

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    handler = FailingLog()
    if broken_log:
        failures.logger.addHandler(handler)
    try:
        monkeypatch.setattr(provider_model, "validate_provider_configuration" if entry == "availability" else "build_model_from_provider", fail)
        if entry == "availability":
            message = provider_model.provider_configuration_error(provider_config)
            assert message is not None
        else:
            with pytest.raises(RuntimeError) as caught:
                prepare_agent_model("default", runtime_config)
            assert caught.value.__cause__ is error
            message = str(caught.value)
            assert "provider_id=configuration-failure" in message
        assert type(error).__name__ in message
        if isinstance(error, OSError) and error.filename is not None:
            # 目标机器的结构化 I/O 位置可供排障；不把任意异常原文直接发布。
            assert location in message and error.strerror in message
        else:
            assert location not in message
        assert error.args == original_args
        if broken_log:
            assert len(diagnostics) == 1
            diagnostic = diagnostics[0]
            assert "diagnostic_sink_error=NotADirectoryError" in message
            assert any(str(blocked) in note for note in error.__notes__)
        else:
            # 安全诊断沿日志正文发布，不再把原异常对象塞回 exc_info。
            diagnostic, = [record.getMessage() for record in caplog.records if record.name == failures.logger.name]
            assert "configuration-failure" in caplog.text
        assert type(error).__name__ in diagnostic
        if isinstance(error, ValidationError):
            # 字典键来自校验输入，并非操作系统确认的文件位置。
            assert location not in diagnostic and "<path>" in diagnostic and "int_parsing" in diagnostic
            assert "input_value" not in diagnostic
        else:
            assert location in diagnostic
    finally:
        failures.logger.removeHandler(handler)
        handler.close()
        assert blocked.read_bytes() == b"keep log obstruction"


@pytest.mark.parametrize("entry", ["availability", "selected"])
def test_provider_business_rejection_keeps_its_existing_message(
    monkeypatch: pytest.MonkeyPatch, provider_config: dict[str, object], runtime_config: ConfigService, entry: str,
) -> None:
    error = ValueError("OAuth 凭据缺少账号信息")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(provider_model, "validate_provider_configuration" if entry == "availability" else "build_model_from_provider", fail)
    if entry == "availability":
        assert provider_model.provider_configuration_error(provider_config) == str(error)
    else:
        with pytest.raises(RuntimeError, match="当前选择的模型配置不可用.*OAuth 凭据缺少账号信息") as caught:
            prepare_agent_model("default", runtime_config)
        assert caught.value.__cause__ is error
