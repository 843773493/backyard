from __future__ import annotations

import asyncio
import logging
from _thread import RLock
from collections.abc import Callable
from datetime import UTC, datetime

from app.core.failures import failure_detail
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.config.contracts import ConfigSnapshotPublisher
from app.services.infrastructure.config.snapshot import (
    ConfigReloadFailureReason,
    ConfigReloadStatus,
    ConfigRestartRequiredError,
    ConfigSnapshot,
)

logger = logging.getLogger(__name__)

ConfigCandidateBuilder = Callable[[], ConfigSnapshot]


class ConfigSnapshotStore:
    def __init__(self, *, candidate_builder: ConfigCandidateBuilder) -> None:
        self._candidate_builder = candidate_builder
        self._snapshot: ConfigSnapshot | None = None
        self._status: ConfigReloadStatus | None = None
        self._reload_lock = asyncio.Lock()
        self.publication_lock = RLock()

    def initialize(self, candidate: ConfigSnapshot | None = None) -> None:
        self._commit(candidate or self._candidate_builder())

    def has_snapshot(self) -> bool:
        return self._snapshot is not None

    def current(self) -> ConfigSnapshot:
        with self.publication_lock:
            if self._snapshot is None:
                self.initialize()
            if self._snapshot is None:
                raise RuntimeError("配置快照初始化失败")
            return self._snapshot

    def status(self) -> ConfigReloadStatus:
        with self.publication_lock:
            self.current()
            if self._status is None:
                raise RuntimeError("配置热重载状态尚未初始化")
            return self._status

    async def reload(
        self,
        *,
        candidate_applier: ConfigSnapshotPublisher | None = None,
        apply_unchanged: bool = False,
        before_build: Callable[[], bool] | None = None,
    ) -> bool:
        async with self._reload_lock:
            previous = self.current()
            if before_build is not None and not before_build():
                return False
            try:
                candidate = await run_sync_shielded(self._candidate_builder)
            except Exception as error:
                self._record_failure(error, reason="invalid_config")
                raise
            changed = candidate.revision != previous.revision
            published = False
            finished = False

            def publish() -> None:
                nonlocal published
                with self.publication_lock:
                    if published:
                        raise RuntimeError("配置候选只能发布一次")
                    if finished:
                        raise RuntimeError("配置候选已结束，拒绝迟到的发布")
                    if self._snapshot is not previous:
                        raise RuntimeError("配置候选基线已变化，拒绝迟到的发布")
                    self._commit(candidate)
                    published = True

            try:
                if candidate_applier is not None and (changed or apply_unchanged):
                    await candidate_applier(previous, candidate, publish)
                    if not published:
                        raise RuntimeError("配置发布器返回时尚未发布候选")
                else:
                    publish()
            except BaseException as error:
                # 排空发生在发布后；失败诊断必须指向实际 active，而非假装回滚。
                self._record_failure(error, reason=(
                    "restart_required" if isinstance(error, ConfigRestartRequiredError) else "apply_failed"
                ))
                raise
            finally:
                finished = True
            if changed:
                logger.info("配置热重载成功: revision=%s", candidate.revision)
            return changed

    def _record_failure(
        self,
        error: BaseException,
        *,
        reason: ConfigReloadFailureReason,
    ) -> None:
        now = datetime.now(UTC)
        active = self.current()
        previous_status = self._status
        restart_required = isinstance(error, ConfigRestartRequiredError)
        self._status = ConfigReloadStatus(
            healthy=False,
            revision=active.revision,
            last_success_at=(
                previous_status.last_success_at
                if previous_status is not None
                else active.loaded_at
            ),
            last_attempt_at=now,
            last_error=failure_detail(error, stage=reason, label="Workspace 配置热重载失败"),
            restart_required=restart_required,
            reason=reason,
            changed_sections=(
                error.changed_sections
                if isinstance(error, ConfigRestartRequiredError)
                else ()
            ),
        )

    def _commit(self, candidate: ConfigSnapshot) -> None:
        # revision 表示最终有效配置内容；即使内容相同，也要刷新来源路径和加载时间，
        # 让元数据准确反映当前显式父链及已读取来源。
        self._snapshot = candidate
        active = self.current()
        now = datetime.now(UTC)
        self._status = ConfigReloadStatus(
            healthy=True,
            revision=active.revision,
            last_success_at=now,
            last_attempt_at=now,
            last_error=None,
            restart_required=False,
            reason=None,
            changed_sections=(),
        )
