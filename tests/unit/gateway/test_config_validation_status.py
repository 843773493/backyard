from __future__ import annotations

import asyncio
import errno
import json
from dataclasses import asdict
from pathlib import Path

import httpx
import jsonschema
import pytest
from fastapi import FastAPI

from app.core.trace_middleware import TraceMiddleware
from app.gateway.auth import GatewayAuthContext, verify_gateway_access
from app.gateway.config import GatewayConfigReloadService, load_gateway_config
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.routes.health_config import router
from app.services.infrastructure.config.state import ConfigConflictError
from configs.inheritance.resolver import ConfigNodeValidationError
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def validation_owner(tmp_path: Path):
    config_path = tmp_path / "gateway.jsonc"
    schema_path = tmp_path / "gateway_schema.jsonc"
    original = json.dumps({
        "config_version": 6, "extends": "builtin:gateway",
        "settings": {"gateway": {"workspaces": []}},
    })
    config_path.write_text(original, encoding="utf-8")
    schema_path.write_bytes(Path("configs/gateway_schema.jsonc").read_bytes())
    with GatewayStateStore(path=tmp_path / "gateway.sqlite") as store:
        config = load_gateway_config(
            config_path=config_path, schema_path=schema_path, state_store=store,
        )
        service = GatewayConfigReloadService(
            state_store=store, config=config, config_path=config_path,
            local_config_path=tmp_path / "gateway_local.jsonc", schema_path=schema_path,
        )
        service.initialize_active_snapshot()
        application = FastAPI()
        application.add_middleware(TraceMiddleware)
        application.include_router(router)
        application.state.gateway_config_reload = service
        application.dependency_overrides[verify_gateway_access] = lambda: GatewayAuthContext(kind="local")
        yield application, service, store, config_path, schema_path, original


@pytest.mark.parametrize("source", ["config", "schema"])
@pytest.mark.parametrize("fields", ["filename", "filename2", "errno_only"])
async def test_native_source_message_does_not_enter_reload_status_or_persistent_state(
    validation_owner, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    source: str, fields: str,
) -> None:
    application, service, store, config_path, schema_path, _ = validation_owner
    target = config_path if source == "config" else schema_path
    original_bytes = target.read_bytes()
    original_error = PermissionError(errno.EACCES, f"private-config-message: {target}")
    if fields == "filename":
        original_error.filename = str(target)
    elif fields == "filename2":
        original_error.filename2 = str(target)
    initial = service.config
    active = store.get_active_config_snapshot("gateway")
    source_keys = ("gateway_mutable_override", "gateway_local_mutable_override")

    def sources():
        # 既有秘密审计会更新时间；来源内容、归属和版本必须全部保持原值。
        return {key: {name: value for name, value in asdict(record).items() if name != "updated_at"}
                if (record := store.get_source_layer(key)) is not None else None for key in source_keys}

    before_sources = sources()
    read = Path.read_bytes

    def fail(path):
        if path == target:
            raise original_error
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", fail)
        with pytest.raises(PermissionError) as failure:
            await service.reload()
    assert failure.value.__cause__ is original_error
    assert failure.value.errno == errno.EACCES
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        failed = await client.get("/api/gateway/config/reload-status", headers={"X-Request-ID": "config-source-io"})
        assert failed.status_code == 200, failed.text
        body = failed.json()
        assert body["request_id"] == failed.headers["X-Request-ID"] == "config-source-io"
        status = body["data"]
        assert status["healthy"] is False and status["reason"] == "invalid_config"
        assert str(target) not in failed.text and "private-config-message" not in failed.text
        assert "stage=reload" in status["last_error"] and "errno=13" in status["last_error"]
        assert "operation=read" in caplog.text
        assert "PermissionError" in status["last_error"]
        assert service.config is initial
        assert store.get_active_config_snapshot("gateway") == active
        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert sources() == before_sources and service.list_events() == ()
        assert target.read_bytes() == original_bytes
        assert str(target) in caplog.text and "private-config-message" in caplog.text
        await service.reload()
        recovered = await client.get("/api/gateway/config/reload-status")
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"]["healthy"] is True
        assert recovered.json()["data"]["last_error"] is None
        assert service.config is initial and store.get_active_config_snapshot("gateway") == active
        assert sources() == before_sources and service.list_events() == ()
    store.close()
    with GatewayStateStore(path=store.path) as reopened:
        assert reopened.get_active_config_snapshot("gateway") == active
        assert reopened.get_pending_config_candidate(config_domain="gateway") is None
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    (context.artifacts_dir / "config-source-io.json").write_text(json.dumps({
        "failure": body, "recovered": recovered.json(),
    }, ensure_ascii=False, indent=2) + "\n")


@pytest.mark.parametrize("native", ["/private-config/source.jsonc", r"C:\private-config\source.jsonc", r"\\server\private-config\source.jsonc"])
async def test_unexpected_loader_failure_keeps_native_details_in_diagnostics(
    validation_owner, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    native: str,
) -> None:
    application, service, store, _, _, _ = validation_owner
    initial = service.config
    active = store.get_active_config_snapshot("gateway")
    error = PermissionError(13, f"加载失败 {native}", native)

    def reject_load(**_kwargs: object):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr("app.gateway.config.reload_lifecycle.load_gateway_config", reject_load)
        with pytest.raises(PermissionError) as caught:
            await service.reload()
    assert caught.value is error
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        response = await client.get("/api/gateway/config/reload-status", headers={"X-Request-ID": "config-loader-failed"})
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "config-loader-failed"
        status = response.json()["data"]
        assert status["healthy"] is False
        assert status["last_error"].startswith("Gateway 配置应用失败: stage=reload, error=PermissionError, errno=13, reason=")
        assert native in status["last_error"]
        assert "stage=reload, error=PermissionError" in caplog.text
        assert native in caplog.text
        assert service.config is initial and store.get_active_config_snapshot("gateway") == active
        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert store.get_config_apply_claim(config_domain="gateway") is None
        assert service.list_events() == ()
        await service.reload()
        assert service.status().healthy and service.status().last_error is None


async def test_watcher_initial_reconcile_reports_failure_and_observes_repair(validation_owner) -> None:
    _, service, store, config_path, _, original = validation_owner
    active = store.get_active_config_snapshot("gateway")
    config_path.write_text("{ broken", encoding="utf-8")
    try:
        await service.start()
        failed = service.status()
        assert failed.healthy is False and failed.reason == "invalid_config"
        assert failed.last_error.startswith("Gateway 配置应用失败: stage=reload, error=ValueError, reason=配置 JSONC 解析失败")
        assert store.get_active_config_snapshot("gateway") == active
        config_path.write_text(original, encoding="utf-8")
        async with asyncio.timeout(10):
            while not service.status().healthy:
                await asyncio.sleep(0.05)
        assert service.status().last_error is None
        assert store.get_active_config_snapshot("gateway") == active
        assert service.list_events() == ()
    finally:
        await service.stop()


async def test_initial_reconcile_observes_repair_of_new_parent_source(validation_owner) -> None:
    _, service, store, config_path, _, original = validation_owner
    active = store.get_active_config_snapshot("gateway")
    parent = config_path.parent / "profiles" / "shared.jsonc"
    parent.parent.mkdir()
    config_path.write_text(json.dumps({
        **json.loads(original), "extends": "./profiles/shared.jsonc",
    }), encoding="utf-8")
    try:
        await service.start()
        assert service.status().reason == "invalid_config"
        assert store.get_active_config_snapshot("gateway") == active
        parent.write_text(original, encoding="utf-8")
        async with asyncio.timeout(3):
            while not service.status().healthy:
                await asyncio.sleep(0.05)
        assert parent in service.config.source_paths
        restored = store.get_active_config_snapshot("gateway")
        assert restored.active_revision == active.active_revision
        assert restored.source_baseline != active.source_baseline
        (event,) = service.list_events()
        assert (event.source, event.result, event.active_revision) == (
            "config-sources", "unchanged", active.active_revision,
        )
    finally:
        await service.stop()


async def test_watcher_callback_preserves_caller_cancellation(
    validation_owner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, service, store, _, _, _ = validation_owner
    active = store.get_active_config_snapshot("gateway")
    cancellation = asyncio.CancelledError("停止原监听")

    async def cancelled(*, before_build) -> None:
        assert before_build == service._watcher_can_apply
        raise cancellation

    monkeypatch.setattr(service, "reload", cancelled)
    with pytest.raises(asyncio.CancelledError) as failure:
        await service._reload_from_watcher()
    assert failure.value is cancellation
    assert store.get_active_config_snapshot("gateway") == active
    assert service.list_events() == ()


async def test_stop_drains_config_event_pruner_after_watcher_failure(
    validation_owner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, service, _, _, _, _ = validation_owner
    fail_observer = asyncio.Event()
    pruning = asyncio.Event()
    pruner_stopped = asyncio.Event()
    observer_error = OSError("目录观察关闭失败")

    async def watch(*_directories, **_options):
        yield set()
        await fail_observer.wait()
        raise observer_error

    async def prune() -> None:
        pruning.set()
        try:
            await asyncio.Future()
        finally:
            pruner_stopped.set()

    monkeypatch.setattr("app.services.infrastructure.config.watcher.awatch", watch)
    monkeypatch.setattr(service, "_prune_events_periodically", prune)
    await service.start()
    try:
        async with asyncio.timeout(3):
            await pruning.wait()
            fail_observer.set()
            with pytest.raises(OSError) as failure:
                await service.stop()
        assert failure.value is observer_error
        assert pruner_stopped.is_set()
    finally:
        fail_observer.set()
        await service.stop()


@pytest.mark.parametrize("stage", ["apply", "promotion", "rollback"])
@pytest.mark.parametrize("locator", ["/private/runtime/gateway.jsonc", r"C:\private\gateway.jsonc", r"\\server\private\gateway.jsonc"])
async def test_runtime_failure_keeps_native_diagnostics_out_of_config_state(
    validation_owner, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    stage: str, locator: str, runtime_apply_result_factory,
) -> None:
    application, service, store, config_path, _, original = validation_owner
    active = store.get_active_config_snapshot("gateway")
    initial = service.config
    apply_error = OSError(13, "runtime source denied", locator)
    promotion_error = ConfigConflictError(f"runtime promotion failed: {locator}")
    rollback_error = RuntimeError(f"runtime rollback failed: {locator}")
    calls: list[str] = []

    async def apply(candidate, previous, fencing_token, fence_check):
        assert previous is initial
        assert candidate.revision != initial.revision
        assert fencing_token
        fence_check()
        calls.append("apply")
        if stage == "apply":
            raise apply_error

        async def rollback() -> None:
            calls.append("rollback")
            if stage == "rollback":
                raise rollback_error

        return runtime_apply_result_factory(rollback)

    def reject_promotion(*args, **kwargs):
        raise promotion_error

    monkeypatch.setattr(service, "_on_runtime_config", apply)
    monkeypatch.setattr(store, "promote_active_config_snapshot", reject_promotion)
    payload = json.loads(original)
    payload["settings"]["gateway"]["logging"] = {"runtime": {"level": "debug", "pretty": True}}
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises((OSError, RuntimeError)) as failure:
        await service.reload()

    pending = store.get_pending_config_candidate(config_domain="gateway")
    assert pending is not None and pending.last_apply_id is not None
    journal = store.get_config_apply_journal(apply_id=pending.last_apply_id)
    assert journal is not None
    expected_state = "conflict" if stage == "promotion" else "recovery_required"
    assert pending.state == expected_state
    assert journal.state == ("compensated" if stage == "promotion" else "recovery_required")
    assert calls == (["apply"] if stage == "apply" else ["apply", "rollback"])
    assert service.config is initial
    assert store.get_active_config_snapshot("gateway") == active
    assert store.get_config_apply_claim(config_domain="gateway") is None
    assert len(service.list_events()) == 1

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test",
    ) as client:
        responses = [await client.get(path, headers={"X-Request-ID": "runtime-failure"}) for path in (
            "/api/gateway/config/reload-status", "/api/gateway/config/events",
        )]
    for response in responses:
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "runtime-failure"
    assert responses[0].json()["data"]["healthy"] is False
    assert responses[0].json()["data"]["state"] == expected_state
    assert str(apply_error if stage == "apply" else promotion_error) in (pending.last_error or "")
    # 冷重开同一事实库，确认安全正文来自 writer，而非响应层临时过滤。
    store.close()
    with GatewayStateStore(path=store.path) as reopened:
        assert reopened.get_pending_config_candidate(config_domain="gateway") == pending
        assert reopened.get_config_apply_journal(apply_id=pending.last_apply_id) == journal
    original_error = apply_error if stage == "apply" else promotion_error
    assert failure.value.__cause__ is original_error
    assert f"error={type(original_error).__name__}" in caplog.text
    assert str(original_error) in caplog.text
    if stage == "rollback":
        rollback_record = next(record for record in caplog.records if "stage=runtime_rollback" in record.message)
        assert f"子错误: RuntimeError: {rollback_error}" in rollback_record.message
        assert f"原因: ConfigConflictError: {promotion_error}" in rollback_record.message
        assert str(rollback_error) in caplog.text
    assert "stage=" in (pending.last_error or "")
    assert type(original_error).__name__ in (pending.last_error or "")
    if stage == "apply":
        assert "errno=13" in (pending.last_error or "")


async def test_expired_claim_cannot_run_unfenced_gateway_rollback(
    validation_owner,
    monkeypatch: pytest.MonkeyPatch,
    runtime_apply_result_factory,
) -> None:
    _, service, store, config_path, _, original = validation_owner
    active = store.get_active_config_snapshot("gateway")
    calls: list[str] = []

    async def apply(_candidate, _previous, _fencing_token, fence_check):
        fence_check()
        claim = store.get_config_apply_claim(config_domain="gateway")
        assert claim is not None
        store.renew_config_apply_claim(
            config_domain="gateway",
            apply_id=claim.apply_id,
            fencing_token=claim.fencing_token,
            lease_seconds=0.01,
        )
        calls.append("apply")
        await asyncio.sleep(0.03)

        async def rollback() -> None:
            calls.append("rollback")

        return runtime_apply_result_factory(rollback)

    monkeypatch.setattr(service, "_on_runtime_config", apply)
    payload = json.loads(original)
    payload["settings"]["gateway"]["logging"] = {
        "runtime": {"level": "debug", "pretty": True}
    }
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ConfigConflictError, match="apply claim 已失效"):
        await service.reload()

    assert calls == ["apply"]
    assert store.get_active_config_snapshot("gateway") == active
    pending = store.get_pending_config_candidate(config_domain="gateway")
    assert pending is not None and pending.state == "recovery_required"
    assert pending.last_apply_id is not None
    journal = store.get_config_apply_journal(apply_id=pending.last_apply_id)
    assert journal is not None and journal.state == "recovery_required"
    assert any(
        effect.get("phase") == "compensation"
        and effect.get("status") == "failed"
        for effect in journal.side_effects
    )
    assert store.get_config_apply_claim(config_domain="gateway") is None


@pytest.mark.parametrize(
    ("override", "location"),
    [
        ({"workspaces": "invalid"}, "workspaces"),
        ({"logging": {"runtime": {"level": 3}}}, "logging.runtime.level"),
    ],
)
async def test_invalid_reload_exposes_schema_reason_and_source_identity(
    validation_owner, override: dict[str, object], location: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    application, service, store, config_path, schema_path, original = validation_owner
    initial_config = service.config
    active = store.get_active_config_snapshot("gateway")
    payload = json.loads(original)
    payload["settings"]["gateway"].update(override)
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ConfigNodeValidationError, match="JSON schema type") as failure:
        await service.reload()
    cause = failure.value.__cause__
    assert isinstance(cause, jsonschema.ValidationError)
    assert list(cause.absolute_path) == ["gateway", *location.split(".")]
    assert failure.value.issues[0]["code"] == "type"
    assert "gateway_mutable_override" in failure.value.source_uri
    assert failure.value.source_uri not in str(failure.value)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test",
    ) as client:
        response = await client.get(
            "/api/gateway/config/reload-status", headers={"X-Request-ID": "invalid-config"},
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "invalid-config"
        status = response.json()["data"]
        assert status["healthy"] is False
        assert status["reason"] == "invalid_config"
        assert status["last_error"].startswith("Gateway 配置应用失败: stage=reload, error=ConfigNodeValidationError, reason=配置节点校验失败")
        assert "stage=reload, error=ConfigNodeValidationError" in caplog.text
        assert str(config_path) not in response.text
        assert str(schema_path) not in response.text
        assert str(config_path.parent) not in response.text
        assert service.config is initial_config
        assert store.get_active_config_snapshot("gateway") == active

        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert service.list_events() == ()
        # 修正源文件后走同一 reload，错误必须清除，原 active 不被坏候选覆盖。
        config_path.write_text(original, encoding="utf-8")
        await service.reload()
        recovered = await client.get("/api/gateway/config/reload-status")
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["data"]["healthy"] is True
        assert recovered.json()["data"]["last_error"] is None
        assert recovered.json()["data"]["reason"] is None
        assert store.get_active_config_snapshot("gateway") == active


@pytest.mark.parametrize("damage", ["value", "key", "schema", "policy", "ref_fragment", "ref_file"])
async def test_schema_failure_status_never_echoes_values_or_dynamic_keys(
    validation_owner, damage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    application, service, store, config_path, schema_path, original = validation_owner
    schema_bytes = schema_path.read_bytes()
    initial_config = service.config
    active = store.get_active_config_snapshot("gateway")
    marker = str(config_path.parent / "secret-marker")
    payload = json.loads(original)
    if damage == "value":
        payload["settings"]["gateway"]["workspaces"] = marker
    elif damage == "key":
        payload[marker] = "unexpected"
    else:
        schema = read_jsonc_object(schema_path)
        if damage == "schema":
            schema["$defs"]["gatewayPayload"]["type"] = marker
        elif damage.startswith("ref_"):
            schema["$defs"]["gatewayPayload"]["properties"]["workspaces"]["$ref"] = (
                "#/$defs/secret-marker" if damage == "ref_fragment"
                else (config_path.parent / "secret-marker.json").as_uri()
            )
        else:
            schema["x-backyard-policy-manifest"] = [marker]
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="配置.*失败") as failure:
        await service.reload()
    assert failure.value.__cause__ is not None
    assert "secret-marker" in str(failure.value.__cause__)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test",
    ) as client:
        response = await client.get("/api/gateway/config/reload-status")
        assert response.status_code == 200, response.text
        status = response.json()["data"]
        assert status["healthy"] is False
        assert status["reason"] == "invalid_config"
        error_type = "ConfigNodeValidationError" if damage in {"value", "key"} else "ValueError"
        assert status["last_error"].startswith(f"Gateway 配置应用失败: stage=reload, error={error_type}, reason=")
        assert f"stage=reload, error={error_type}" in caplog.text
        assert "secret-marker" not in response.text
        assert str(config_path.parent) not in response.text
        assert service.config is initial_config
        assert store.get_active_config_snapshot("gateway") == active
        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert service.list_events() == ()
        schema_path.write_bytes(schema_bytes)
        config_path.write_text(original, encoding="utf-8")
        await service.reload()
        recovered = (await client.get("/api/gateway/config/reload-status")).json()["data"]
        assert recovered["healthy"] is True
        assert recovered["last_error"] is None
        assert store.get_active_config_snapshot("gateway") == active


@pytest.mark.parametrize(("damage", "exception", "reason"), [
    ("config_root", TypeError, "配置文件根节点必须是对象"),
    ("schema_root", TypeError, "配置文件根节点必须是对象"),
    ("schema_missing", FileNotFoundError, "配置文件不存在"),
    ("schema_directory", IsADirectoryError, "配置文件读取失败"),
])
async def test_source_read_failure_has_no_native_path_and_preserves_active_state(
    validation_owner, damage: str, exception: type[Exception], reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    application, service, store, config_path, schema_path, original = validation_owner
    initial_config = service.config
    active = store.get_active_config_snapshot("gateway")
    schema_bytes = schema_path.read_bytes()
    if damage == "config_root":
        config_path.write_text("[]", encoding="utf-8")
    elif damage == "schema_root":
        schema_path.write_text("[]", encoding="utf-8")
    else:
        schema_path.unlink()
        if damage == "schema_directory":
            schema_path.mkdir()

    with pytest.raises(exception, match=reason):
        await service.reload()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test",
    ) as client:
        response = await client.get("/api/gateway/config/reload-status")
        assert response.status_code == 200, response.text
        status = response.json()["data"]
        assert status["healthy"] is False
        assert status["reason"] == "invalid_config"
        assert f"stage=reload, error={exception.__name__}" in status["last_error"]
        assert f"stage=reload, error={exception.__name__}" in caplog.text
        assert reason in caplog.text
        assert str(config_path.parent) not in response.text
        assert service.config is initial_config
        assert store.get_active_config_snapshot("gateway") == active
        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert service.list_events() == ()
        if damage == "schema_directory":
            schema_path.rmdir()
        schema_path.write_bytes(schema_bytes)
        config_path.write_text(original, encoding="utf-8")
        await service.reload()
        recovered = (await client.get("/api/gateway/config/reload-status")).json()["data"]
        assert recovered["healthy"] is True
        assert recovered["last_error"] is None
        assert store.get_active_config_snapshot("gateway") == active


@pytest.mark.parametrize("source", ["config", "schema"])
@pytest.mark.parametrize("damage", ["character", "token", "utf8"])
async def test_parse_failure_status_does_not_echo_document_or_advance_sources(
    validation_owner, source: str, damage: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    application, service, store, config_path, schema_path, _ = validation_owner
    target = config_path if source == "config" else schema_path
    original = target.read_bytes()
    initial_config = service.config
    active = store.get_active_config_snapshot("gateway")
    source_keys = ("gateway_mutable_override", "gateway_local_mutable_override")

    def source_state() -> dict[str, object]:
        # 既有秘密迁移检查会刷新审计时间；其余全部持久字段必须保持原值。
        return {
            key: {name: value for name, value in asdict(record).items() if name != "updated_at"}
            if (record := store.get_source_layer(key)) is not None else None
            for key in source_keys
        }

    sources = source_state()
    prefix = json.dumps({"private": "secret-marker", "native": str(target)})[:-1]
    suffix = {"character": b', "broken": @}', "token": b' "another"}', "utf8": b"\xff"}[damage]
    target.write_bytes(prefix.encode("utf-8") + suffix)

    with pytest.raises(ValueError, match="配置 .*失败") as failure:
        await service.reload()
    assert failure.value.__cause__ is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://test",
    ) as client:
        response = await client.get(
            "/api/gateway/config/reload-status", headers={"X-Request-ID": "parse-failure"},
        )
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == "parse-failure"
        status = response.json()["data"]
        assert status["healthy"] is False
        assert status["reason"] == "invalid_config"
        assert status["last_error"].startswith("Gateway 配置应用失败: stage=reload, error=ValueError, reason=")
        assert "stage=reload, error=ValueError" in caplog.text
        assert "secret-marker" not in response.text
        assert str(config_path.parent) not in response.text
        assert "another" not in response.text
        assert service.config is initial_config
        assert store.get_active_config_snapshot("gateway") == active
        assert store.get_pending_config_candidate(config_domain="gateway") is None
        assert source_state() == sources
        assert service.list_events() == ()

        target.write_bytes(original)
        await service.reload()
        recovered = (await client.get("/api/gateway/config/reload-status")).json()["data"]
        assert recovered["healthy"] is True
        assert recovered["last_error"] is None
        assert store.get_active_config_snapshot("gateway") == active
        assert source_state() == sources
