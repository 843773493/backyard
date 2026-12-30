from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast

from app.core.config_sources import (
    StableConfigFile,
    read_stable_config_file,
    verify_stable_config_file,
)
from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.runtime.consumer_protocol import (
    GatewayRuntimeConsumerApplyError,
    GatewayRuntimeConsumerApplyResult,
)
from app.services.infrastructure.config import ConfigFileWatcher, ConfigReloadStatus
from app.services.infrastructure.config.apply_settlement import (
    ConfigApplyOutcomeUnknown,
    ConfigApplySettlement,
)
from app.services.infrastructure.config.policy import gateway_config_policy
from app.services.infrastructure.config.source_uri import installed_inline_change
from app.services.infrastructure.config.state import (
    ConfigConflictError,
    ConfigEventInput,
    GatewayRestartIntentRecord,
    build_secret_binding_summary,
    changed_json_paths,
    new_config_id,
    prepare_config_for_persistence,
)

from .loader import load_gateway_config
from .sources import _gateway_persisted_source_details
from .values import (
    GatewayConfig,
    GatewayConfigRuntimeApplier,
    GatewayUserDataSource,
)

if TYPE_CHECKING:
    from . import GatewayConfigReloadService

logger = logging.getLogger(__name__)
_INSTALLED_UPGRADE_SOURCE = "installed-upgrade"


class ReloadLifecycleMixin:
    _CONFIG_DOMAIN = "gateway"

    @asynccontextmanager
    async def mutation_guard(self) -> AsyncIterator[None]:
        """包删除／显式重启与配置提交共享原准入，不新增配置事实源。"""
        async with self._mutation_lock:
            yield

    def __init__(
        self,
        *,
        state_store: GatewayStateStore,
        config: GatewayConfig,
        config_path: Path,
        local_config_path: Path,
        schema_path: Path | None = None,
        on_runtime_config: GatewayConfigRuntimeApplier | None = None,
        on_committed_config: Callable[[GatewayConfig], Awaitable[None]] | None = None,
        on_source_config: Callable[[GatewayConfig, GatewayConfig], None] | None = None,
        validate_user_data_source: Callable[[GatewayUserDataSource], None] | None = None,
        gateway_id: str | None = None,
    ) -> None:
        self._state_store = state_store
        self._config = config
        self._config_path = config_path.expanduser().resolve()
        self._local_config_path = local_config_path.expanduser().resolve()
        self._schema_path = schema_path.expanduser().resolve() if schema_path else None
        self._on_runtime_config = on_runtime_config
        self._on_committed_config = on_committed_config
        self._on_source_config = on_source_config
        self._validate_user_data_source = validate_user_data_source
        self._remove_released_plugin_private_inputs: Callable[[object], None] | None = None
        self._gateway_id = gateway_id
        self._watcher: ConfigFileWatcher | None = None
        self._event_prune_task: asyncio.Task[None] | None = None
        self._reload_lock = asyncio.Lock()
        self._mutation_lock = asyncio.Lock()
        now = datetime.now(UTC)
        self._state_store.recover_expired_config_applies(
            config_domain=self._CONFIG_DOMAIN
        )
        active = state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
        if active is not None and active.state != "active":
            raise ConfigConflictError(
                "Gateway active snapshot 当前需要恢复，禁止继续启动: "
                f"state={active.state}, error={active.last_error}"
            )

        pending = state_store.get_pending_config_candidate(
            config_domain=self._CONFIG_DOMAIN
        )
        restart_intent = (
            state_store.get_gateway_restart_intent(candidate_id=pending.candidate_id)
            if pending is not None
            else None
        )
        if restart_intent is not None and restart_intent.state in {
            "active",
            "discarded",
        }:
            restart_intent = None
        visible_pending = (
            pending if pending is not None and pending.state != "active" else None
        )
        self._status = ConfigReloadStatus(
            healthy=True,
            revision=config.revision,
            last_success_at=now,
            last_attempt_at=now,
            last_error=None,
            state=(
                visible_pending.state
                if visible_pending is not None
                else "active"
            ),
            active_revision=active.active_revision if active is not None else None,
            pending_revision=(
                visible_pending.pending_revision
                if visible_pending is not None
                else None
            ),
            candidate_id=(
                visible_pending.candidate_id if visible_pending is not None else None
            ),
            candidate_ref=(
                restart_intent.candidate_ref if restart_intent is not None else None
            ),
            attempt_id=(
                visible_pending.last_attempt_id
                if visible_pending is not None
                else None
            ),
            apply_id=(
                visible_pending.last_apply_id if visible_pending is not None else None
            ),
        )
    def _assert_gateway_restart_intent_owner(self, intent) -> None:
        if self._gateway_id is None:
            return
        if intent.gateway_id is None:
            raise ConfigConflictError(
                "Gateway pending intent 缺少 gateway_id 绑定，必须重新生成 intent"
            )
        if intent.gateway_id != self._gateway_id:
            raise ConfigConflictError("Gateway pending intent 不属于当前 Gateway")
    @property
    def config(self) -> GatewayConfig:
        return self._config
    def status(self) -> ConfigReloadStatus:
        active = self._state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
        pending = self._state_store.get_pending_config_candidate(
            config_domain=self._CONFIG_DOMAIN
        )
        visible_pending = (
            pending if pending is not None and pending.state != "active" else None
        )
        if active is None and pending is None:
            return self._status
        state = visible_pending.state if visible_pending is not None else "active"
        restart_intent = (
            self._state_store.get_gateway_restart_intent(
                candidate_id=visible_pending.candidate_id
            )
            if visible_pending is not None
            else None
        )
        if restart_intent is not None and restart_intent.state in {
            "active",
            "discarded",
        }:
            restart_intent = None
        reason = self._status.reason
        if state == "discarded":
            reason = None
        elif state == "pending_restart":
            reason = "restart_required"
        elif state in {"conflict", "rejected", "recovery_required"}:
            reason = state
        return ConfigReloadStatus(
            healthy=(self._status.healthy or state == "discarded")
            and state
            not in {
                "conflict",
                "rejected",
                "recovery_required",
            },
            revision=(
                active.effective_digest if active is not None else self._status.revision
            ),
            last_success_at=self._status.last_success_at,
            last_attempt_at=self._status.last_attempt_at,
            last_error=(
                visible_pending.last_error
                if visible_pending is not None and visible_pending.last_error is not None
                else self._status.last_error
            ),
            restart_required=state == "pending_restart",
            reason=reason,
            changed_sections=self._status.changed_sections,
            state=state,
            active_revision=active.active_revision if active is not None else None,
            pending_revision=(
                visible_pending.pending_revision
                if visible_pending is not None
                else None
            ),
            candidate_id=(
                visible_pending.candidate_id if visible_pending is not None else None
            ),
            candidate_ref=(
                restart_intent.candidate_ref if restart_intent is not None else None
            ),
            attempt_id=(
                visible_pending.last_attempt_id
                if visible_pending is not None
                else None
            ),
            apply_id=(
                visible_pending.last_apply_id if visible_pending is not None else None
            ),
            layer_digests=active.layer_digests if active is not None else None,
            applied_paths=self._status.applied_paths,
            deferred_paths=self._status.deferred_paths,
        )
    def stream_events(self, *, after: int):
        return self._state_store.config_event_notifications.records(
            lambda cursor: self.list_events(after=cursor, limit=200), after,
        )

    def list_events(self, *, after: int = 0, limit: int = 100):
        return self._state_store.list_config_events(
            config_domain=self._CONFIG_DOMAIN,
            after=after,
            limit=limit,
        )
    def claim_events_for_consumer(
        self,
        *,
        after: int,
        consumer_id: str,
        limit: int = 100,
    ):
        return self._state_store.claim_config_events_for_consumer(
            config_domain=self._CONFIG_DOMAIN,
            after=after,
            consumer_id=consumer_id,
            limit=limit,
        )
    def mark_event_delivered_for_consumer(
        self,
        *,
        event_id: str,
        consumer_id: str,
    ):
        return self._state_store.mark_config_event_delivered_for_consumer(
            event_id=event_id,
            consumer_id=consumer_id,
        )
    def ensure_event_cursor(self, *, after: int) -> None:
        self._state_store.ensure_config_event_cursor(
            config_domain=self._CONFIG_DOMAIN,
            after=after,
        )
    def initialize_active_snapshot(self) -> None:
        baseline, source_generation, revisions, digests = self._source_baseline(
            self._config
        )
        payload = prepare_config_for_persistence(self._config.payload)
        if not isinstance(payload, dict):
            raise TypeError("Gateway 脱敏 active payload 必须是对象")
        self._state_store.ensure_active_config_snapshot(
            config_domain=self._CONFIG_DOMAIN,
            payload=payload,
            source_baseline=baseline,
            source_generation=source_generation,
            layer_revisions=revisions,
            layer_digests=digests,
            effective_digest=self._config.revision,
            schema_version=int(self._config.payload["config_version"]),
            promoted_generation="gateway-bootstrap",
            secret_bindings=build_secret_binding_summary(self._config.payload),
        )
    async def start(self) -> None:
        if self._watcher is not None or self._event_prune_task is not None:
            raise RuntimeError("Gateway 配置监听器不允许重复启动")
        self.initialize_active_snapshot()
        watcher = ConfigFileWatcher(
            directories={path.parent for path in self._config.source_paths},
            candidate_paths=self._config.source_paths,
            on_change=self._reload_from_watcher,
        )
        # 首次对账也可能发现新的父来源，回调运行前就必须能重绑监听。
        self._watcher = watcher
        try:
            await watcher.start()
        except BaseException:
            self._watcher = None
            raise
        self._event_prune_task = asyncio.create_task(
            self._prune_events_periodically(), name="gateway-config-events-prune",
        )
        self._event_prune_task.add_done_callback(self._report_event_prune_failure)

    async def _prune_events_periodically(self) -> None:
        while True:
            await asyncio.sleep(3600)
            removed = await run_sync_shielded(
                self._state_store.prune_config_events, config_domain=self._CONFIG_DOMAIN,
            )
            if removed:
                logger.info("清理 Gateway 配置事件: removed=%s", removed)

    @staticmethod
    def _report_event_prune_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Gateway 配置事件清理失败", exc_info=(type(error), error, error.__traceback__))

    async def stop(self) -> None:
        watcher = self._watcher
        try:
            if watcher is not None:
                await watcher.stop()
                self._watcher = None
        finally:
            # 两个任务独立持有状态库，目录监听失败也必须等待事件清理退出。
            prune = self._event_prune_task
            if prune is not None:
                prune.cancel()
                try:
                    await prune
                except asyncio.CancelledError:
                    pass
                finally:
                    self._event_prune_task = None
    async def _reload_from_watcher(self) -> None:
        try:
            await self.reload(before_build=self._watcher_can_apply)
        except Exception:
            # reload 已保留旧 active 和真实失败状态；本次失败不能终止后续文件修复的监听。
            logger.exception("Gateway 配置 watcher reload 失败，继续监听后续修改")

    def _watcher_can_apply(self) -> bool:
        change = installed_inline_change(self._config.source_details, logical_name="gateway_inline")
        if change:
            logger.warning("Gateway 监听保留已提交配置，发行来源不一致，请核对安装版本及配置备份: %s", change)
            return False
        pending = self._state_store.get_pending_config_candidate(config_domain=self._CONFIG_DOMAIN)
        if pending is None or pending.state not in {"pending_restart", "recovery_required", "discarded"}:
            return True
        # 首次监听不能把旧候选或已丢弃的正文作为本次升级的一部分重新接纳。
        if pending.state == "discarded":
            return any(
                read_stable_config_file(self._source_path(key)).digest != detail["layer_digest"]
                for key, detail in pending.source_baseline.items()
                if isinstance(detail, dict) and detail["layer"] != "inline"
            )
        return installed_inline_change(
            _gateway_persisted_source_details(pending.source_baseline), logical_name="gateway_inline",
        ) is None

    def _check_user_data_selection(self, candidate: GatewayConfig) -> None:
        # 已选来源失联或被移除时，仍允许独立启停类别和切回本机。
        source = candidate.user_data.shared_source
        if source == self._config.user_data.shared_source or source.gateway_id is None:
            return
        if self._validate_user_data_source is None:
            raise ValueError("Gateway 连接目录尚未就绪，无法选择新的用户数据来源")
        self._validate_user_data_source(source)

    async def reload(
        self, *, before_build: Callable[[], bool] | None = None,
        idempotency_key: str | None = None, source_edit: dict[str, object] | None = None,
    ) -> None:
        async with self._reload_lock, AsyncExitStack() as admission:
            await admission.enter_async_context(self.mutation_guard())
            if before_build is not None and not before_build():
                return
            await self._reload_candidate(admission, idempotency_key=idempotency_key, source_edit=source_edit)

    async def prepare_installed_upgrade_restart(self, *, inline_uri: str) -> GatewayRestartIntentRecord | None:
        async with self._reload_lock, AsyncExitStack() as admission:
            await admission.enter_async_context(self.mutation_guard())
            return await self._reload_candidate(admission, idempotency_key=None, source_edit=None, release_upgrade=inline_uri)

    async def _reload_candidate(
        self, admission: AsyncExitStack, *, idempotency_key: str | None, source_edit: dict[str, object] | None,
        release_upgrade: str | None = None,
    ) -> GatewayRestartIntentRecord | None:
        service = cast("GatewayConfigReloadService", self)
        now = datetime.now(UTC)
        reported_error: Exception | None = None
        error_detail: str | None = None
        try:
            dependencies = {} if release_upgrade else {path: read_stable_config_file(path) for path in self._config.source_paths}
            candidate_dependencies: dict[Path, StableConfigFile] = {}
            try:
                candidate = load_gateway_config(
                    config_path=self._config_path, local_config_path=self._local_config_path,
                    inline_config_path=self._config.inline_path, entry_path=self._config.entry_path,
                    gateway_id=self._gateway_id, schema_path=self._schema_path,
                    state_store=self._state_store, dependencies=candidate_dependencies,
                    refresh_inline=self._config if release_upgrade else None,
                )
                if source_edit is None:
                    self._check_user_data_selection(candidate)
            finally:
                if self._watcher is not None:
                    paths = set(self._config.source_paths) | candidate_dependencies.keys()
                    self._watcher.replace_candidates(directories={path.parent for path in paths}, candidate_paths=paths)
            dependencies.update(candidate_dependencies)

            def assert_dependencies() -> None:
                try:
                    for file in dependencies.values():
                        verify_stable_config_file(file)
                except RuntimeError as error:
                    raise ConfigConflictError("Gateway 配置父依赖在候选构建后发生变化") from error

            assert_dependencies()
            if release_upgrade is None and source_edit is None:
                saved = service._saved_source_edit_candidate(candidate)
                if saved is not None:
                    # 已执行或需要恢复的原候选只查询，不重复进入 applier。
                    if saved.state != "candidate_validated":
                        return
                    idempotency_key, source_edit = saved.idempotency_key, saved.source_edit
            if release_upgrade is not None:
                if not any(item.layer == "inline" and item.uri == release_upgrade for item in candidate.source_details):
                    raise ConfigConflictError("Gateway 发行内置来源在启动期间变化，请核对安装包")
                latest = self._state_store.get_pending_config_candidate(config_domain=self._CONFIG_DOMAIN)
                if latest is not None and latest.state in {"applying", "recovery_required"}:
                    raise ConfigConflictError("Gateway 内置更新遇到未结清配置事务，请先在设置中核对原操作")
            if candidate.revision == self._config.revision:
                baseline, generation, revisions, digests = self._source_baseline(candidate)
                active = self._state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
                if active is None:
                    raise ConfigConflictError("Gateway 来源更新缺少 active snapshot")
                pending = (service._prepare_candidate(candidate, idempotency_key=idempotency_key, source_edit=source_edit)
                           if source_edit is not None else None)
                assert_dependencies()
                if baseline != active.source_baseline or pending is not None:
                    self._state_store.refresh_active_config_sources(
                        config_domain=self._CONFIG_DOMAIN, expected_active_revision=active.active_revision,
                        effective_digest=candidate.revision, source_baseline=baseline, source_generation=generation,
                        expected_source_baseline=active.source_baseline, inline_refresh=release_upgrade is not None,
                        layer_revisions=revisions, layer_digests=digests,
                        candidate_id=pending.candidate_id if pending is not None else None,
                    )
                if candidate.source_details != self._config.source_details:
                    if self._on_source_config is not None:
                        self._on_source_config(candidate, self._config)
                    self._config = candidate
                self._status = replace(
                    self._status, healthy=True, last_attempt_at=now, state="active", reason=None, last_error=None,
                )
                if self._watcher is not None:
                    self._watcher.replace_candidates(directories={path.parent for path in candidate.source_paths}, candidate_paths=candidate.source_paths)
                return
            policy = gateway_config_policy()
            changed_paths = changed_json_paths(self._config.payload, candidate.payload, array_identity_keys=policy.array_identity_keys())
            restart_paths = policy.restart_paths(changed_paths)
            baseline, source_generation, revisions, digests = self._source_baseline(
                candidate
            )
            payload = prepare_config_for_persistence(candidate.payload)
            if not isinstance(payload, dict):
                raise TypeError("Gateway 脱敏 candidate payload 必须是对象")
            active = self._state_store.get_active_config_snapshot(self._CONFIG_DOMAIN)
            if release_upgrade is None and restart_paths and source_edit is None and active is not None:
                latest = self._state_store.get_pending_config_candidate(config_domain=self._CONFIG_DOMAIN)
                if latest is not None and latest.base_active_revision == active.active_revision:
                    if latest.state == "discarded" and (
                        {key: value for key, value in latest.source_baseline.items() if key != "inline:0"}
                        == {key: value for key, value in baseline.items() if key != "inline:0"}
                    ):
                        return None
                    if (latest.state == "recovery_required" and latest.source_edit is None
                            and latest.idempotency_key.startswith(_INSTALLED_UPGRADE_SOURCE + ":")
                            and latest.source_baseline == baseline):
                        return None
            if release_upgrade is not None:
                if active is None:
                    raise ConfigConflictError("发行版配置升级缺少 Gateway active snapshot")
                idempotency_key = f"{_INSTALLED_UPGRADE_SOURCE}:{release_upgrade}:{active.active_revision}:{source_generation}:{candidate.revision}"
            candidate_id, _ = service._candidate_identity(candidate, idempotency_key, source_edit)
            # 已发布的重启意图由 retry/discard/proof 处理，文件重复观察不能重新接纳、
            # 覆写失败正文或续发 token。来源真正变化后会得到新的 candidate_id。
            intent = self._state_store.get_gateway_restart_intent(candidate_id=candidate_id)
            if intent is not None:
                if release_upgrade is None:
                    return None
                if intent.state != "pending":
                    raise ConfigConflictError("Gateway 内置更新上次未完成，请在设置中核对原重启操作")
                if intent.expires_at is None or intent.expires_at <= now:
                    intent = self._state_store.retry_gateway_restart(
                        candidate_ref=intent.candidate_ref, target_generation=new_config_id("gateway_generation"),
                        requested_by=_INSTALLED_UPGRADE_SOURCE,
                    )
                return intent
            pending = service._prepare_candidate(
                candidate, idempotency_key=idempotency_key, source_edit=source_edit,
            )
            attempt_id = new_config_id("attempt")
            apply_id = new_config_id("apply")
            registry_revision = self._state_store.get_registry_revision()
            assert_dependencies()
            settlement = ConfigApplySettlement.begin(
                self._state_store,
                config_domain=self._CONFIG_DOMAIN,
                candidate_id=pending.candidate_id,
                attempt_id=attempt_id,
                apply_id=apply_id,
                owner="gateway-config-service",
                base_active_revision=active.active_revision
                if active is not None
                else None,
                target_generation="gateway-runtime",
                pending_revision=pending.pending_revision,
                source_baseline=pending.source_baseline,
                active_baseline=(active.source_baseline if active is not None else {}),
                registry_revision=registry_revision,
            )
            settlement.start_renewal()
            claim = settlement.claim

            def assert_apply_claim() -> None:
                assert_dependencies()
                settlement.assert_apply_authority()

            try:
                if release_upgrade is not None or restart_paths:
                    restart_source = _INSTALLED_UPGRADE_SOURCE if release_upgrade is not None else "gateway-config-watcher"
                    settlement.assert_apply_authority()
                    self._state_store.update_pending_config_candidate_state(
                        config_domain=self._CONFIG_DOMAIN,
                        candidate_id=pending.candidate_id,
                        expected_state="applying",
                        state="pending_restart",
                        last_error="Gateway 配置包含需要受控重启的运行时依赖",
                        event=ConfigEventInput(
                            event_id=f"config:{candidate_id}:restart_required",
                            config_domain=self._CONFIG_DOMAIN,
                            candidate_id=candidate_id,
                            attempt_id=attempt_id,
                            apply_id=apply_id,
                            idempotency_key=pending.idempotency_key,
                            commit_revision=None,
                            active_revision=None,
                            pending_revision=pending.pending_revision,
                            source=restart_source,
                            result="restart_required",
                            activation_scope="restart_gateway",
                            changed_paths=changed_paths,
                            deferred_paths=changed_paths,
                            error="Gateway 配置包含需要受控重启的运行时依赖",
                        ),
                    )
                    active_runtime_generation = (
                        self._state_store.active_gateway_runtime_generation()
                    )
                    old_generation = active.promoted_generation if active is not None and release_upgrade is None else None
                    if active_runtime_generation is not None:
                        old_generation = active_runtime_generation.generation_id
                    intent = self._state_store.request_gateway_restart(
                        candidate_ref=new_config_id("candidate_ref"),
                        candidate_id=candidate_id,
                        base_active_revision=(
                            active.active_revision if active is not None else None
                        ),
                        old_generation=old_generation,
                        target_generation=new_config_id("gateway_generation"),
                        requested_by=restart_source,
                        fencing_token=claim.fencing_token,
                        gateway_id=self._gateway_id,
                    )
                    self._status = replace(
                        self._status,
                        healthy=True,
                        revision=self._config.revision,
                        last_attempt_at=now,
                        last_error="Gateway 配置包含需要受控重启的运行时依赖",
                        restart_required=True,
                        reason="restart_required",
                        changed_sections=("gateway_runtime",),
                        state="pending_restart",
                        pending_revision=pending.pending_revision,
                        candidate_id=candidate_id,
                        candidate_ref=intent.candidate_ref,
                        attempt_id=attempt_id,
                        apply_id=apply_id,
                        deferred_paths=changed_paths,
                    )
                    self._state_store.update_config_apply_journal(
                        apply_id=claim.apply_id,
                        expected_state="applying",
                        state="failed",
                        last_error="Gateway 配置等待受控重启",
                    )
                    return intent

                runtime_apply_started = False
                runtime_result: GatewayRuntimeConsumerApplyResult | None = None
                failure_stage = "runtime_apply"
                promoted = False
                try:
                    if self._on_runtime_config is not None:
                        runtime_apply_started = True
                        runtime_result = await self._on_runtime_config(
                            candidate,
                            self._config,
                            claim.fencing_token,
                            assert_apply_claim,
                        )
                        settlement.record_side_effect({
                            "resource": "gateway-runtime-config",
                            "action": "apply",
                            "candidate_id": candidate_id,
                            "changed_paths": list(changed_paths),
                            "consumer_proofs": [
                                {
                                    "consumer_id": proof.consumer_id,
                                    "generation": proof.generation,
                                    "state": proof.state,
                                    "details": proof.details,
                                    "fencing_token_digest": proof.fencing_token_digest,
                                }
                                for proof in runtime_result.proofs
                            ],
                        })
                        await runtime_result.promote()
                    failure_stage = "promotion"
                    active = self._state_store.get_active_config_snapshot(
                        self._CONFIG_DOMAIN
                    )
                    if active is None:
                        raise RuntimeError("Gateway active snapshot 在 promotion 前丢失")
                    pending_layer_revisions = {
                        str(key): int(detail["layer_revision"])
                        for key, detail in pending.source_baseline.items()
                        if isinstance(detail, dict)
                        and detail.get("layer_revision") is not None
                    }
                    pending_layer_digests = {
                        str(key): (
                            str(detail.get("layer_digest"))
                            if detail.get("layer_digest") is not None
                            else None
                        )
                        for key, detail in pending.source_baseline.items()
                        if isinstance(detail, dict)
                        and detail.get("layer_revision") is not None
                    }

                    def promote_active():
                        assert_dependencies()
                        return self._state_store.promote_active_config_snapshot(
                            config_domain=self._CONFIG_DOMAIN,
                            candidate_id=candidate_id,
                            payload=payload,
                            source_baseline=baseline,
                            source_generation=source_generation,
                            layer_revisions=revisions,
                            layer_digests=digests,
                            effective_digest=candidate.revision,
                            schema_version=int(candidate.payload["config_version"]),
                            expected_active_revision=active.active_revision,
                            expected_pending_revision=pending.pending_revision,
                            expected_source_baseline=pending.source_baseline,
                            expected_source_generation=(
                                pending.source_generation
                                if pending.source_generation is not None
                                else source_generation
                            ),
                            expected_layer_revisions=pending_layer_revisions,
                            expected_layer_digests=pending_layer_digests,
                            expected_registry_revision=registry_revision,
                            expected_fencing_token=claim.fencing_token,
                            promoted_apply_id=claim.apply_id,
                            secret_bindings=build_secret_binding_summary(
                                candidate.payload
                            ),
                            event=ConfigEventInput(
                                event_id=f"config:{candidate_id}:active",
                                config_domain=self._CONFIG_DOMAIN,
                                candidate_id=candidate_id,
                                attempt_id=attempt_id,
                                apply_id=apply_id,
                                idempotency_key=pending.idempotency_key,
                                commit_revision=None,
                                active_revision=None,
                                pending_revision=pending.pending_revision,
                                source="gateway-config-watcher",
                                result="applied",
                                activation_scope=(
                                    gateway_config_policy().activation_scope_for(
                                        changed_paths
                                    )
                                ),
                                changed_paths=changed_paths,
                                applied_paths=changed_paths,
                            ),
                        )

                    settlement.commit_promotion(promote_active)
                    promoted = True
                except ConfigApplyOutcomeUnknown as error:
                    error_detail = failure_detail(
                        error,
                        stage="recovery_required",
                        label="Gateway 配置应用失败",
                    )
                    reported_error = error
                    raise
                except Exception as error:
                    error_detail = failure_detail(
                        error,
                        stage=failure_stage,
                        label="Gateway 配置应用失败",
                    )
                    # 只允许仍绑定原身份的 owner 写旧 journal／candidate；
                    # rollback 自身仍会用未过期 claim 做外部 fencing。
                    settlement.assert_claim_identity()
                    (
                        recovery_required,
                        recovery_error,
                    ) = await self._handle_runtime_apply_failure(
                        apply_id=claim.apply_id,
                        runtime_apply_started=runtime_apply_started,
                        runtime_result=runtime_result,
                        assert_rollback_allowed=settlement.assert_apply_authority,
                        error_detail=error_detail,
                        error=error,
                    )
                    error_detail = recovery_error or error_detail
                    journal = self._state_store.get_config_apply_journal(
                        apply_id=claim.apply_id
                    )
                    recovery_required = recovery_required or bool(
                        journal
                        and journal.side_effects
                        and journal.state != "compensated"
                    )
                    if journal is not None and journal.state == "applying":
                        self._state_store.update_config_apply_journal(
                            apply_id=claim.apply_id,
                            expected_state="applying",
                            state=(
                                "recovery_required"
                                if recovery_required
                                else "failed"
                            ),
                            last_error=error_detail,
                        )
                    conflict = isinstance(error, ConfigConflictError) or (
                        isinstance(error, GatewayRuntimeConsumerApplyError)
                        and isinstance(error.original_error, ConfigConflictError)
                    )
                    self._finish_gateway_candidate(
                        pending,
                        attempt_id=attempt_id,
                        apply_id=apply_id,
                        state=(
                            "recovery_required"
                            if recovery_required
                            else "conflict"
                            if conflict
                            else "rejected"
                        ),
                        result=(
                            "recovery_required"
                            if recovery_required
                            else "conflict"
                            if conflict
                            else "apply_failed"
                        ),
                        error=error_detail,
                        changed_paths=changed_paths,
                    )
                    failure_type = ConfigConflictError if conflict else RuntimeError
                    reported_error = failure_type(error_detail)
                    raise reported_error from error
                finally:
                    if runtime_result is not None:
                        try:
                            await runtime_result.finalize()
                        except BaseException as finalize_error:  # noqa: BLE001 - active 结算必须继续执行其余收尾。
                            settlement.record_settlement_error(finalize_error)
                    if promoted:
                        try:
                            self._config = candidate
                            if self._watcher is not None:
                                self._watcher.replace_candidates(
                                    directories={
                                        path.parent for path in candidate.source_paths
                                    },
                                    candidate_paths=candidate.source_paths,
                                )
                            self._status = replace(
                                self._status,
                                healthy=True,
                                revision=candidate.revision,
                                last_success_at=now,
                                last_attempt_at=now,
                                last_error=None,
                                restart_required=False,
                                reason=None,
                                changed_sections=tuple(
                                    sorted(
                                        {
                                            path.strip("/").split("/")[0]
                                            for path in changed_paths
                                            if path != "/"
                                        }
                                    )
                                ),
                                state="active",
                                candidate_id=None,
                                candidate_ref=None,
                                attempt_id=None,
                                apply_id=None,
                                applied_paths=changed_paths,
                                deferred_paths=(),
                            )
                        except BaseException as activation_error:  # noqa: BLE001 - 已提交事实不能被单项收尾覆盖。
                            settlement.record_settlement_error(activation_error)
                        if (
                            self._remove_released_plugin_private_inputs is not None
                            and active is not None
                        ):
                            try:
                                self._remove_released_plugin_private_inputs(
                                    active.payload
                                )
                            except BaseException as cleanup_error:  # noqa: BLE001 - 私密输入退役错误独立结算。
                                settlement.record_settlement_error(cleanup_error)
                # 期望已发布，运行句柄仍保护旧包。配置写入保持顺序，独立管理操作无需等进程退出。
                await admission.aclose()
                if promoted and self._on_committed_config is not None:
                    try:
                        # active 已提交；运行消费失败不得改写配置提交事实。
                        await self._on_committed_config(candidate)
                    except BaseException as notification_error:  # noqa: BLE001 - 提交通知错误独立结算。
                        settlement.record_settlement_error(notification_error)
            finally:
                await settlement.close(sys.exception())
            return None
        except Exception as error:
            self._status = replace(
                self._status,
                healthy=False,
                last_attempt_at=now,
                last_error=(error_detail if error is reported_error else failure_detail(
                    error, stage="reload", label="Gateway 配置应用失败",
                )),
                reason=self._status.reason or "invalid_config",
            )
            raise
    async def _handle_runtime_apply_failure(
        self,
        *,
        apply_id: str,
        runtime_apply_started: bool,
        runtime_result: GatewayRuntimeConsumerApplyResult | None,
        assert_rollback_allowed: Callable[[], None],
        error_detail: str,
        error: Exception,
    ) -> tuple[bool, str | None]:
        """在 active promotion 失败时补偿已经发生的 Gateway 运行时变更。"""

        if not runtime_apply_started:
            return False, None
        if runtime_result is None:
            if isinstance(error, GatewayRuntimeConsumerApplyError):
                self._state_store.update_config_apply_journal(
                    apply_id=apply_id, expected_state="applying", state="recovery_required", last_error=error_detail,
                )
                self._state_store.record_config_apply_compensation(
                    apply_id=apply_id, compensation={
                        "resource": "gateway-runtime-config", "action": "rollback",
                        "status": "failed" if error.recovery_required else "succeeded",
                        "detail": {"consumer_states": error.consumer_states},
                        "error": error_detail if error.recovery_required else None,
                    },
                )
                return error.recovery_required, None
            self._state_store.update_config_apply_journal(
                apply_id=apply_id,
                expected_state="applying",
                state="recovery_required",
                last_error=(f"{error_detail}; Gateway 运行时 apply 未提供可执行的回退句柄"),
            )
            return (
                True,
                f"{error_detail}; Gateway 运行时 apply 未提供可执行的回退句柄",
            )

        self._state_store.update_config_apply_journal(
            apply_id=apply_id,
            expected_state="applying",
            state="recovery_required",
            last_error=error_detail,
        )
        try:
            assert_rollback_allowed()
            await runtime_result.rollback()
        except Exception as rollback_error:  # noqa: BLE001 - 回退必须捕获所有运行时故障
            rollback_detail = failure_detail(rollback_error, stage="runtime_rollback", label="Gateway 配置应用失败")
            self._state_store.record_config_apply_compensation(
                apply_id=apply_id,
                compensation={
                    "resource": "gateway-runtime-config",
                    "action": "rollback",
                    "status": "failed",
                    "error": rollback_detail,
                },
            )
            return (
                True,
                f"{error_detail}; {rollback_detail}",
            )
        self._state_store.record_config_apply_compensation(
            apply_id=apply_id,
            compensation={
                "resource": "gateway-runtime-config",
                "action": "rollback",
                "status": "succeeded",
            },
        )
        return False, None
