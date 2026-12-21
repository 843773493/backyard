"""Workspace 配置结算故障经真实 owner、SQLite 与 ASGI 投影保持同一事实。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import NoReturn

import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import config as config_api
from app.api.deps import get_config_service, verify_local_token
from app.core.trace_middleware import TraceMiddleware
from app.services.infrastructure.config.apply_settlement import (
    ConfigApplyOutcomeUnknown,
    ConfigApplySettlement,
)
from app.services.infrastructure.config.state import new_config_id
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceStateStore
from configs.installer import install_user_configuration
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import TestRunContext
from tests.support.workspaces import prepare_default_test_workspace

_SCENARIOS = (
    "precommit",
    "confirmation_loss",
    "postcommit_cleanup",
    "turnover",
)


def _configure_workspace(config_path: Path, *, auto_summarize: bool) -> None:
    document = read_jsonc_object(config_path)
    settings = document.setdefault("settings", {})
    if not isinstance(settings, dict):
        raise TypeError("Workspace 用户配置 settings 必须是对象")
    workspace = settings.setdefault("workspace", {})
    if not isinstance(workspace, dict):
        raise TypeError("Workspace 用户配置 settings.workspace 必须是对象")
    ui = workspace.setdefault("ui", {})
    if not isinstance(ui, dict):
        raise TypeError("Workspace 用户配置 settings.workspace.ui 必须是对象")
    ui["auto_summarize"] = auto_summarize
    config_path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


async def _http_projection(
    client: AsyncClient,
    *,
    request_id: str,
) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    status_response = await client.get(
        "/api/v1/config/reload-status",
        headers={"X-Request-ID": request_id},
    )
    events_response = await client.get(
        "/api/v1/config/events",
        headers={"X-Request-ID": request_id},
    )
    for response in (status_response, events_response):
        assert response.status_code == 200, response.text
        assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
    status = status_response.json()["data"]
    events = events_response.json()["data"]["events"]
    assert isinstance(status, dict)
    assert isinstance(events, list) and all(isinstance(event, dict) for event in events)
    return status, tuple(events)


@pytest.mark.parametrize("scenario", _SCENARIOS)
async def test_workspace_apply_settlement_preserves_authoritative_result_and_generation(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
    )
    runtime_root = context.runtime_root_for_node(request.node.nodeid)
    config_root = runtime_root / "config"
    install_user_configuration(
        config_root=config_root,
        profile="default",
        workspace_root=workspace,
    )
    config_path = config_root / "workspace.jsonc"
    _configure_workspace(config_path, auto_summarize=True)

    store = WorkspaceStateStore(workspace_root=workspace)
    service = ConfigService(
        config_dir=config_root,
        config_path=config_path,
        workspace_root=workspace,
        workspace_state_store=store,
    )
    app = FastAPI()
    app.add_middleware(TraceMiddleware)
    app.include_router(config_api.router, prefix="/api/v1")
    app.dependency_overrides[verify_local_token] = lambda: "settlement-test-token"
    app.dependency_overrides[get_config_service] = lambda: service

    service_closed = False
    candidate_scopes: list[LifetimeScope] = []
    activations: list[str] = []
    candidate_releases: list[str] = []
    cleanup_calls = 0
    replacement: dict[str, str] = {}
    try:
        service.validate_workspace_config()
        await service._ensure_shadow_started()
        baseline_active = store.get_active_config_snapshot("workspace")
        assert baseline_active is not None
        baseline_revision = service.get_revision()
        baseline_generation = service._shadow_lifecycle.generation
        baseline_scope = service._shadow_lifecycle.active.scope

        if scenario == "postcommit_cleanup":

            def fail_old_scope_once() -> None:
                nonlocal cleanup_calls
                cleanup_calls += 1
                if cleanup_calls == 1:
                    raise OSError("Workspace 已提交后旧 generation 清理失败")

            baseline_scope.register(
                fail_old_scope_once,
                label="workspace-settlement-old-generation",
            )

        precommit_error = PermissionError("Workspace candidate 提交前准备失败")

        async def apply_candidate(
            _previous: object,
            _candidate: object,
            scope: LifetimeScope,
            _record_side_effect: object,
        ):
            candidate_scopes.append(scope)
            scope.register(
                lambda: candidate_releases.append(scenario),
                label="workspace-settlement-candidate",
            )
            if scenario == "precommit":
                raise precommit_error
            return lambda: activations.append(scenario)

        original_promote = store.promote_active_config_snapshot
        confirmation_error = ConnectionError("Workspace promotion 已提交但确认丢失")
        promotion_attempted = False
        turnover_started = False

        if scenario == "confirmation_loss":

            def commit_then_lose_confirmation(**kwargs: object) -> NoReturn:
                original_promote(**kwargs)
                raise confirmation_error

            monkeypatch.setattr(
                store,
                "promote_active_config_snapshot",
                commit_then_lose_confirmation,
            )
        elif scenario == "turnover":

            def fail_before_promotion(**_kwargs: object) -> NoReturn:
                nonlocal promotion_attempted
                promotion_attempted = True
                raise ConnectionError("Workspace promotion 确认前连接中断")

            original_get_journal = store.get_config_apply_journal

            def replace_owner_during_reconciliation(*, apply_id: str):
                nonlocal turnover_started
                journal = original_get_journal(apply_id=apply_id)
                if not promotion_attempted or turnover_started:
                    return journal
                turnover_started = True
                if journal is None or journal.pending_revision is None:
                    raise RuntimeError("Workspace 换代缺少原 apply journal")
                claim = store.get_config_apply_claim(config_domain="workspace")
                if claim is None or claim.apply_id != apply_id:
                    raise RuntimeError("Workspace 换代缺少原 apply claim")
                store.renew_config_apply_claim(
                    config_domain="workspace",
                    apply_id=claim.apply_id,
                    fencing_token=claim.fencing_token,
                    lease_seconds=0.001,
                )
                time.sleep(0.01)
                recovered = store.recover_expired_config_applies(
                    config_domain="workspace"
                )
                assert recovered == (journal.candidate_id,)
                replacement_attempt_id = new_config_id("attempt")
                replacement_apply_id = new_config_id("apply")
                replacement_settlement = ConfigApplySettlement.begin(
                    store,
                    config_domain="workspace",
                    candidate_id=journal.candidate_id,
                    attempt_id=replacement_attempt_id,
                    apply_id=replacement_apply_id,
                    owner="workspace-config-recovery-test",
                    base_active_revision=journal.base_active_revision,
                    target_generation=claim.target_generation,
                    pending_revision=journal.pending_revision,
                    source_baseline=journal.source_baseline,
                    active_baseline=journal.active_baseline,
                    expected_candidate_state="recovery_required",
                    registry_revision=journal.registry_revision,
                )
                replacement.update(
                    attempt_id=replacement_attempt_id,
                    apply_id=replacement_apply_id,
                    fencing_token=replacement_settlement.claim.fencing_token,
                )
                raise OSError("Workspace 对账期间应用权已换代")

            monkeypatch.setattr(
                store,
                "promote_active_config_snapshot",
                fail_before_promotion,
            )
            monkeypatch.setattr(
                store,
                "get_config_apply_journal",
                replace_owner_during_reconciliation,
            )

        _configure_workspace(config_path, auto_summarize=False)
        if scenario == "precommit":
            with pytest.raises(PermissionError) as caught:
                await service.reload(candidate_applier=apply_candidate)
            assert caught.value is precommit_error
        elif scenario == "confirmation_loss":
            with pytest.raises(ConnectionError) as caught:
                await service.reload(candidate_applier=apply_candidate)
            assert caught.value is confirmation_error
        elif scenario == "postcommit_cleanup":
            with pytest.raises(ExceptionGroup, match="LifetimeScope close 失败"):
                await service.reload(candidate_applier=apply_candidate)
        else:
            with pytest.raises(ConfigApplyOutcomeUnknown):
                await service.reload(candidate_applier=apply_candidate)

        assert len(candidate_scopes) == 1
        candidate_scope = candidate_scopes[0]
        active = store.get_active_config_snapshot("workspace")
        pending = store.get_pending_config_candidate(config_domain="workspace")
        claim = store.get_config_apply_claim(config_domain="workspace")
        journals = store.list_config_apply_journals(config_domain="workspace")
        events = store.list_config_events(config_domain="workspace")
        assert active is not None and pending is not None

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://workspace-settlement.test",
        ) as client:
            status, serialized_events = await _http_projection(
                client,
                request_id=f"workspace-settlement-{scenario}",
            )

        assert [event["result"] for event in serialized_events] == [
            event.result for event in events
        ]
        assert [event["apply_id"] for event in serialized_events] == [
            event.apply_id for event in events
        ]

        if scenario == "precommit":
            assert active == baseline_active
            assert service.get_revision() == baseline_revision
            assert service._shadow_lifecycle.generation == baseline_generation
            assert pending.state == "rejected"
            assert len(journals) == 1 and journals[0].state == "failed"
            assert claim is None
            assert [event.result for event in events] == ["apply_failed"]
            assert candidate_scope.is_closed and candidate_releases == [scenario]
            assert activations == []
            assert status["state"] == "rejected" and status["healthy"] is False
            assert status["active_revision"] == baseline_active.active_revision
        elif scenario == "confirmation_loss":
            assert active.active_revision > baseline_active.active_revision
            assert active.candidate_id == pending.candidate_id
            assert active.promoted_apply_id == pending.last_apply_id
            assert pending.state == "active"
            assert len(journals) == 1 and journals[0].state == "committed"
            assert claim is None
            assert [event.result for event in events] == ["applied"]
            assert service.get_revision() == active.effective_digest != baseline_revision
            assert service._shadow_lifecycle.generation == baseline_generation + 1
            assert service._shadow_lifecycle.active.scope is candidate_scope
            assert candidate_scope.state == "open" and candidate_releases == []
            assert activations == [scenario]
            assert status["state"] == "active" and status["healthy"] is False
            assert "确认丢失" in str(status["last_error"])
        elif scenario == "postcommit_cleanup":
            assert active.active_revision > baseline_active.active_revision
            assert active.candidate_id == pending.candidate_id
            assert active.promoted_apply_id == pending.last_apply_id
            assert pending.state == "active"
            assert len(journals) == 1 and journals[0].state == "committed"
            assert claim is None
            assert [event.result for event in events] == ["applied"]
            assert service.get_revision() == active.effective_digest != baseline_revision
            assert service._shadow_lifecycle.generation == baseline_generation + 1
            assert service._shadow_lifecycle.active.scope is candidate_scope
            assert candidate_scope.state == "open" and candidate_releases == []
            assert activations == [scenario]
            assert cleanup_calls == 1
            assert status["state"] == "active" and status["healthy"] is False
            assert f"LifetimeScope close 失败: {baseline_scope.name}" in str(status["last_error"])
            await service.close()
            service_closed = True
            assert cleanup_calls == 2
            assert candidate_scope.is_closed and candidate_releases == [scenario]
        else:
            assert active == baseline_active
            assert service.get_revision() == baseline_revision
            assert service._shadow_lifecycle.generation == baseline_generation
            assert pending.state == "applying"
            assert pending.last_attempt_id == replacement["attempt_id"]
            assert pending.last_apply_id == replacement["apply_id"]
            assert claim is not None
            assert claim.owner == "workspace-config-recovery-test"
            assert claim.apply_id == replacement["apply_id"]
            assert claim.fencing_token == replacement["fencing_token"]
            assert {journal.apply_id: journal.state for journal in journals} == {
                next(
                    journal.apply_id
                    for journal in journals
                    if journal.apply_id != replacement["apply_id"]
                ): "recovery_required",
                replacement["apply_id"]: "applying",
            }
            assert events == ()
            assert candidate_scope.is_closed and candidate_releases == [scenario]
            assert activations == []
            assert status["state"] == "applying" and status["healthy"] is False
            assert "尚无法核实" in str(status["last_error"])
    finally:
        if not service_closed:
            await service.close()
        store.close()
