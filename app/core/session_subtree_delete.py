"""SessionSubtreeDeleteService —— NavigationSubtreeDeleteRecord 删除流编排
（OpenSpec add-itemized-rollout-context 任务 8.1-B，R14）。

本模块实现 design.md §9（约 794-808 行）定义的子树删除协议：Session 删除
（含全部逻辑后代）与 ``recursive=true`` 的 Folder 删除走**同一协议**——

1. **gate exclusive 内冻结 + 原子关闭可见性**：
   ``create_or_get_subtree_delete_record``（递归 CTE 冻结精确
   node/revision 集合与每个 session 的不可变 locator）→
   ``mark_subtree_deleting``（单事务 CAS 整树 active→deleting——**唯一
   逻辑可见性关闭点**，「正常导航/业务 reader 不得看到部分子树仍
   active」由该事务原子性保证）→ 出 gate。
2. **drain（逐 session 按冻结顺序）**：对每个未记录进度的 session，先在
   Session gate 外执行已绑定的运行时与外部资源复合 drain 回调，再在
   对应 ``SessionLifecycleGate`` exclusive 内 CAS 关闭其 session-control fence（``(active, 1)`` →
   ``(deleting, 2)``；已 deleting 幂等跳过；generation 不符 fail
   closed），再把日期桶目录原子 rename 到
   ``sessions_root/.deleting/<idempotency_key>/<session_id>/`` 并做目录
   fsync durability barrier（**barrier 先于进度记录**：进度只承诺已
   durable 的事实，避免「进度已记、rename 未持久」的崩溃窗口产生源位置
   孤儿目录），最后 ``record_drain_progress`` 持久化进度。
3. **gate exclusive 内 finish**：``finish_subtree_delete`` 单事务校验
   drain 完整性并删除全部冻结 node 行（tombstone=行删除）、record →
   completed。

红线（模块边界，违反即失去本轮资格）：

- **单一权威**：生产路径由 ``SessionCatalogPathResolver`` 装配；SQLite
  catalog 是唯一权威。本流只负责编排冻结子树、资源 drain、物理隔离与
  tombstone，不直接承载导航业务规则。
- **单/批同一协议**：单 Session 删除也走本流，避免单/批两种互相矛盾的
  线性化点；非空 folder 的非递归删除仍由
  ``SessionCatalogStore.delete_empty_folder`` 明确拒绝（design.md §9 约
  776 行）。
- **恢复语义**：任一中途崩溃保持整棵子树 deleting 并按 record 定点继续
  （deleting 未 drain → 重入 drain；drain 中途 → 按
  ``drained_session_ids`` 定点继续；finish 前 → 重入 finish），**不回滚
  active**、不向 UI 逐个暴露已删/未删混合状态、不扫盘猜测目标；
  ``.deleting/`` 下无 record 对应的残留目录不属于本流，不触碰、不吸收
  （对齐 app/core/AGENTS.md「不得扫描磁盘并静默吸收改动」）。
- **排空与跨进程锁**：topology/lifecycle gate 使用稳定 inode 的 OS 文件锁。
  catalog deleting 先拒绝新准入；drain 在 gate 外结算 retention/creation，
  等旧 operation holder 退出并排空资源，再取得单个 Session exclusive gate
  等待读者释放并执行 fence CAS 与目录隔离，不持等待者结算所需的 gate。
  **8.1-D**：整树 catalog
  deleting 提交前的 pinned ``ForkRetentionClaim`` 预检已落在
  ``SessionCatalogStore.mark_subtree_deleting`` 的单写事务内——冻结集合
  内任一 session 存在未释放（preparing/active）claim 即在提交前抛
  ``SourceRetainedByForkError``/``SourceRetentionOperationPendingError``、
  整棵子树保持 active；claim 准入（要求 source active）与本预检在同一 DB
  的 ``BEGIN IMMEDIATE`` 事务序列上竞争，不保留任何独立 journal 提交后、
  本地 fence 前补 pin 的旧窗口。
- **并发边界**：进程内同 key 并发由 per-key ``asyncio.Lock`` 串行收敛到
  同一结果；同 key 的 preimage 是 (workspace_id, root_node_id)，不同
  preimage 冲突；子树闭包由 gate 纪律与 mark CAS（revision 漂移即拒绝）
  保证；跨进程由 topology/lifecycle OS 锁与 SQLite 事务共同串行化。

错误分类约定（沿用 ``session_catalog_store.py``）：``TypeError`` 类型错、
``ValueError`` 形态非法、``KeyError`` 目标不存在、``RuntimeError`` 语义
冲突/外部改动 fail closed。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.filesystem import (
    fsync_directory as _fsync_directory,
)
from app.core.identifier import validate_session_id
from app.core.key_lock_pool import KeyLockPool
from app.core.phase_observer import observe_phase
from app.core.session_catalog_store import (
    SessionCatalogStore,
    SubtreeDeleteRecord,
)
from app.core.session_catalog_store.contracts import (
    CatalogTransactionHook,
    SubtreeDeleteMarkRejectedError,
)
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import (
    SessionControlSchemaVersionError,
    SessionControlStore,
    ThreadCreationRecord,
)
from app.core.session_lifecycle_gate import (
    NavigationTopologyGate,
    OperationHolderGate,
    SessionLifecycleGate,
)
from app.core.shielded_cleanup import run_sync_shielded
from app.core.thread_creation import settle_thread_creations
from app.domain.communication_observation import RemoteObservationError

__all__ = ["SessionSubtreeDeleteService", "SubtreeDeleteResult", "SubtreeDeleteWaitTimeout"]

# 物理隔离区：sessions_root / ".deleting" / <idempotency_key> / <session_id>。
_DELETING_DIR_NAME = ".deleting"
logger = logging.getLogger(__name__)


def session_delete_isolation_directory(sessions_root: Path, key: str, session_id: str) -> Path:
    return sessions_root / _DELETING_DIR_NAME / key / session_id

# fence 初始 generation（R12/R13 初始化值）；CAS 成功后推进为 2。
_FENCE_INITIAL_GENERATION = 1

# 单次删除共用的协作式等待预算，包含同 key 锁与两次 topology gate。
SUBTREE_DELETE_WAIT_SECONDS: float = 30


class SubtreeDeleteWaitTimeout(TimeoutError):
    """本次删除的总等待预算耗尽；与底层 owner 自己的超时分开归属。"""


@dataclass(frozen=True, slots=True)
class SubtreeDeleteResult:
    """一次子树删除流的最终结果（record 已 completed 的幂等投影）。

    frozen_node_ids 仅返回节点 ID 元组；journal 同名字段保存 ID/revision 记录。
    """

    root_node_id: str
    frozen_node_ids: tuple[str, ...]
    drained_session_ids: tuple[str, ...]
    record_state: str


class SessionSubtreeDeleteService:
    """SQLite catalog 子树删除流编排。

    ``delete`` 状态机（幂等：同 key 重入按 record 状态分支收敛）：

    1. gate exclusive 内 ``create_or_get_subtree_delete_record``（新
       record 或幂等取既有）→ ``preparing`` 时 ``mark_subtree_deleting``
       （CAS 整树 deleting，唯一逻辑可见性关闭点）→ 出 gate。既有
       record：``completed`` → 幂等返回；``aborted`` → RuntimeError（含
       reason，换新 key 重试）；``preparing`` → 重入从 mark 继续；
       ``deleting``/``draining`` → 重入从 drain 继续。
    2. drain：对冻结集合内每个 session（folder 跳过——无物理目录）按冻结
       顺序在 Session gate 外排空运行时，再在 exclusive 临界区内执行
       fence CAS → rename 隔离 → durability barrier → 进度记录；已在
       ``drained_session_ids`` → 跳过。
    3. gate exclusive 内 ``finish_subtree_delete``（全树 tombstone）→
       出 gate。
    4. 返回 :class:`SubtreeDeleteResult`（frozen_node_ids、drained、
       record state）。
    """

    def __init__(
        self,
        *,
        store: SessionCatalogStore,
        sessions_root: Path,
        workspace_id: str,
        gate: NavigationTopologyGate | None = None,
        session_gate: SessionLifecycleGate | None = None,
        session_drain_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if not isinstance(store, SessionCatalogStore):
            raise TypeError(f"store 必须是 SessionCatalogStore: {store!r}")
        if not isinstance(sessions_root, Path):
            raise TypeError(f"sessions_root 必须是 Path: {sessions_root!r}")
        if not isinstance(workspace_id, str) or not workspace_id:
            raise ValueError(f"workspace_id 不能为空: {workspace_id!r}")
        self._store = store
        self._sessions_root = sessions_root.expanduser().resolve()
        # service 与 catalog store 必须指向同一物理根（日期桶/隔离区定位
        # 与 catalog locator 一致的前提），不一致 fail fast。
        if self._sessions_root != store.sessions_root:
            raise ValueError(
                "sessions_root 与 catalog store 的 sessions_root 不一致: "
                f"workspace_id={workspace_id}"
            )
        self._workspace_id = workspace_id
        self._gate = (
            gate if gate is not None else NavigationTopologyGate(self._sessions_root)
        )
        # 2.3-D drain 的 per-session 生命周期 gate：exclusive 获取天然等待
        # 全部 SessionReadGuard（共享读者）释放后才能进入。
        self._session_gate = (
            session_gate
            if session_gate is not None
            else SessionLifecycleGate(self._sessions_root)
        )
        if session_drain_callback is not None and not callable(
            session_drain_callback
        ):
            raise TypeError(
                "session_drain_callback 必须可调用: "
                f"{session_drain_callback!r}"
            )
        self._session_drain_callback = session_drain_callback
        self._session_drain_holders: tuple[OperationHolderGate, ...] = ()
        self._drain_thread_deletions: Callable[[str], Awaitable[None]] | None = None
        self._fork_retention_release_callback: Callable[[str], Awaitable[None]] | None = None
        self._fork_child_abort_callback: Callable[[str, ThreadCreationRecord], Awaitable[bool]] | None = None
        self._key_locks = KeyLockPool()

    def set_fork_retention_release_callback(
        self, callback: Callable[[str], Awaitable[None]],
    ) -> None:
        """跨 Session 释放在本地 drain gate 外完成，成功后才允许 fence/rename。"""
        if not callable(callback):
            raise TypeError("fork retention release callback 必须可调用")
        if self._fork_retention_release_callback is not None:
            raise RuntimeError("fork retention release callback 已绑定")
        self._fork_retention_release_callback = callback

    def set_fork_child_abort_callback(self, callback: Callable[[str, ThreadCreationRecord], Awaitable[bool]]) -> None:
        """未发布 child 的正文/附件仍由 fork owner 在单 gate saga 内释放。"""
        if self._fork_child_abort_callback is not None:
            raise RuntimeError("fork child abort callback 已绑定")
        self._fork_child_abort_callback = callback

    def set_session_drain_callback(
        self,
        callback: Callable[[str], Awaitable[None]],
        *, holders: tuple[OperationHolderGate, ...] = (),
    ) -> None:
        """绑定删除前的 Session 运行时与资源复合排空回调。

        回调属于共享删除协议的一部分，调用方负责在一个显式回调中按
        固定顺序收敛各类 owner；回调在 Session gate 外执行，短写由各
        owner 显式取得原 gate，不能持有等待者结算所需的 gate；抛错时
        删除流立即停止，绝不能继续 fence、物理隔离或 finish。生产装配
        在 NodeDebugService 与 SessionResourceService 都创建后绑定；未
        绑定时仅用于没有运行时/资源服务的低层存储测试。
        """
        if not callable(callback):
            raise TypeError(f"session_drain_callback 必须可调用: {callback!r}")
        if self._session_drain_callback is not None:
            raise RuntimeError("Session 删除排空回调已绑定")
        self._session_drain_callback = callback
        self._session_drain_holders = holders

    def bind_thread_deletion_drain(self, callback: Callable[[str], Awaitable[None]]) -> None:
        self._drain_thread_deletions = callback

    def resolve_operation_replay_node(self, session_id: str, *, now: datetime) -> Path:
        """删除 journal 的精确定点只读窗口，调用方还须核完整 operation preimage。"""
        record = self._store.find_operation_replay_delete(self._workspace_id, session_id)
        if record is None:
            raise RemoteObservationError("target-deleted")
        if now >= datetime.fromisoformat(record.record_updated_at) + timedelta(days=1, seconds=30):
            raise RemoteObservationError("operation-retry-expired")
        source = self._date_bucket_dir(record.frozen_session_locators[session_id])
        target = session_delete_isolation_directory(self._sessions_root, record.subtree_delete_idempotency_key, session_id)
        if session_id not in record.drained_session_ids and not target.exists():
            if not source.is_dir() or source.is_symlink():
                raise RuntimeError("删除 journal 的原 operation 节点缺失")
            return source
        self._verify_isolated_target(source, target, session_id, stage="operation replay")
        return target

    async def collect_expired_operation_replays(self, *, now: datetime) -> datetime | None:
        """唯一物理 GC：整节点所有观察/通信窗口结束且全部 lease 已终态才清理。"""
        # TODO(5.4)：原生I/O结算不代表整个GC/shutdown已有硬期限。
        next_expiry = None
        records = await run_sync_shielded(self._store.list_completed_subtree_deletes, self._workspace_id)
        for record in records:
            journal_deadline = datetime.fromisoformat(record.record_updated_at) + timedelta(days=1, seconds=30)
            if now < journal_deadline:
                next_expiry = journal_deadline if next_expiry is None else min(next_expiry, journal_deadline)
                continue
            for session_id in record.frozen_session_locators:
                async with self._session_gate.exclusive(session_id):
                    # 校验、删除及barrier均由同一worker完成，取消须先结算原I/O再归还gate。
                    try:
                        retained_until = await run_sync_shielded(
                            self._collect_operation_replay, record, session_id, now, journal_deadline,
                        )
                    except SessionControlSchemaVersionError as error:
                        # 不删除未知旧库；已删除节点的 GC 不应使活动会话通信失败。
                        logger.warning("隔离会话控制库版本需维护，原件保留: session_id=%s: %s", session_id, error)
                        continue
                if retained_until is not None:
                    next_expiry = retained_until if next_expiry is None else min(next_expiry, retained_until)
        return next_expiry

    def _collect_operation_replay(
        self, record: SubtreeDeleteRecord, session_id: str,
        now: datetime, journal_deadline: datetime,
    ) -> datetime | None:
        source = self._date_bucket_dir(record.frozen_session_locators[session_id])
        target = session_delete_isolation_directory(self._sessions_root, record.subtree_delete_idempotency_key, session_id)
        if not target.exists() and not target.is_symlink():
            if source.exists() or source.is_symlink():
                raise RuntimeError("GC 后原 Session locator 重新出现")
            return None
        self._verify_isolated_target(source, target, session_id, stage="operation replay GC")
        control = SessionControlStore(target / CONTROL_DATABASE_NAME, read_only=True)
        try:
            if control.list_non_terminal_leases() or control.list_pending_thread_creations():
                raise RuntimeError("删除恢复 GC 仍有非终态 operation lease")
            retained_until = journal_deadline
            for row in control.list_remote_observations():
                retained_until = max(retained_until, datetime.fromisoformat(row.expires_at))
            communication_deadline = control.communication_recovery_deadline()
            if communication_deadline is not None:
                retained_until = max(retained_until, communication_deadline)
        finally:
            control.close()
        if now < retained_until:
            return retained_until
        shutil.rmtree(target)
        _fsync_directory(target.parent)
        return None

    # ------------------------------------------------------------------
    # 公开入口
    # ------------------------------------------------------------------

    async def delete(
        self,
        *,
        idempotency_key: str,
        root_node_id: str,
        mark_transaction_hook: CatalogTransactionHook | None = None,
        finish_transaction_hook: CatalogTransactionHook | None = None,
        deadline: float | None = None,
    ) -> SubtreeDeleteResult:
        """执行（或幂等恢复）一次子树删除（协议见模块/类 docstring）。

        ``idempotency_key`` 同时是 ``.deleting/`` 隔离目录名，必须是安全
        单段路径名；``root_node_id`` 是被删子树的根（folder 或 session）。
        """
        self._validate_delete_inputs(
            idempotency_key=idempotency_key,
            root_node_id=root_node_id,
        )
        # TODO(5.4)：原生 I/O 与不合作取消仍需原 owner 核实，不能靠此预算抢占。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SUBTREE_DELETE_WAIT_SECONDS if deadline is None else deadline
        failure_detail = (
            "Session 子树删除等待已达总截止时间；保留原删除进度、未核实操作与恢复依据: "
            f"workspace_id={self._workspace_id}, root_node_id={root_node_id}, "
            f"operation_id={idempotency_key}, "
        )
        # 上一阶段可能已耗尽预算；进入同步mark前拒绝，不能等下次让出才发现。
        if deadline <= loop.time():
            raise SubtreeDeleteWaitTimeout(failure_detail + "phase=key-lock")
        budget = asyncio.timeout_at(deadline)
        phase = "key-lock"
        try:
            # 同 key 串行；全部阶段共用入口预算，不给逐 Session 排空重置期限。
            async with budget, self._key_lock(idempotency_key):
                phase = "catalog-mark"
                # 步骤 1：gate 内冻结 + mark（唯一逻辑可见性关闭点）。
                async with self._gate.exclusive():
                    record = await run_sync_shielded(
                        self._mark_subtree_delete, idempotency_key, root_node_id, mark_transaction_hook,
                    )
                if record.state == "completed":
                    if finish_transaction_hook is not None:
                        record = await run_sync_shielded(
                            self._finish_subtree_delete, idempotency_key, finish_transaction_hook,
                        )
                    return self._result_from_record(record)
                if record.state == "aborted":
                    raise RuntimeError(
                        "subtree delete record 已中止，调用方须换新 "
                        f"idempotency_key 重试: key={idempotency_key!r}, "
                        f"reason={record.abort_reason!r}"
                    )
                # 步骤 2：gate 外按冻结顺序排空；成功才允许 fence 与隔离。
                phase = "drain"
                await observe_phase(idempotency_key, "deletion.catalog_deleting")
                await self._drain(record, idempotency_key)
                # 步骤 3：gate 内 finish（全树 tombstone）。
                phase = "catalog-finish"
                async with self._gate.exclusive():
                    record = await run_sync_shielded(
                        self._finish_subtree_delete, idempotency_key, finish_transaction_hook,
                    )
                return self._result_from_record(record)
        except TimeoutError as error:
            if not budget.expired():
                raise
            raise SubtreeDeleteWaitTimeout(failure_detail + f"phase={phase}") from error

    def _mark_subtree_delete(
        self, idempotency_key: str, root_node_id: str,
        transaction_hook: CatalogTransactionHook | None,
    ) -> SubtreeDeleteRecord:
        """同一 worker 内完成原冻结、提交或拒绝记录；调用方持原 topology gate。"""
        record = self._store.create_or_get_subtree_delete_record(
            idempotency_key=idempotency_key, workspace_id=self._workspace_id, root_node_id=root_node_id,
        )
        if record.state == "preparing" or (transaction_hook is not None and record.state in ("deleting", "draining")):
            try:
                if record.state == "preparing":
                    for session_id, locator in record.frozen_session_locators.items():
                        if self._store.session_archival_pending(session_id):
                            raise SessionArchiveConflictError("archive_in_progress", session_id, None, "请等待会话归档收尾后再删除")
                        path = self._date_bucket_dir(locator) / CONTROL_DATABASE_NAME
                        with closing(SessionControlStore(path, read_only=True)) as control:
                            pending = control.running_thread_archives()
                        if pending:
                            raise SessionArchiveConflictError(
                                "archive_in_progress", session_id, pending[0]["thread_id"], "请等待 Thread 归档收尾后再删除",
                            )
                self._store.mark_subtree_deleting(idempotency_key, transaction_hook=transaction_hook)
            except (SubtreeDeleteMarkRejectedError, SessionArchiveConflictError) as error:
                self._store.abort_subtree_delete(idempotency_key, str(error))
                raise
            record = self._store.get_subtree_delete_record(idempotency_key)
        return record

    def _finish_subtree_delete(
        self, idempotency_key: str, transaction_hook: CatalogTransactionHook | None,
    ) -> SubtreeDeleteRecord:
        """结清原事务并读取已提交回执，不让取消遗弃尚未结算的 catalog 调用。"""
        self._store.finish_subtree_delete(idempotency_key, transaction_hook=transaction_hook)
        return self._store.get_subtree_delete_record(idempotency_key)

    # ------------------------------------------------------------------
    # 输入校验与并发原语
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_delete_inputs(
        *,
        idempotency_key: str,
        root_node_id: str,
    ) -> None:
        """delete 入参校验（在任何状态变更之前 fail fast）。"""
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError(
                f"idempotency_key 不能为空: {idempotency_key!r}"
            )
        # idempotency_key 是 .deleting/ 隔离目录名，必须是安全单段路径名。
        if (
            idempotency_key in (".", "..")
            or "/" in idempotency_key
            or "\\" in idempotency_key
            or "\x00" in idempotency_key
        ):
            raise ValueError(
                "idempotency_key 必须是安全单段路径名（不含分隔符/./..）: "
                f"{idempotency_key!r}"
            )
        validate_session_id(root_node_id)

    def _key_lock(self, idempotency_key: str) -> asyncio.Lock:
        """按 key 取进程内串行锁（固定分片，同 key 恒命中同一把）。"""
        return self._key_locks.lock_for(idempotency_key)

    # ------------------------------------------------------------------
    # 路径定位
    # ------------------------------------------------------------------

    def _date_bucket_dir(self, storage_relative_locator: str) -> Path:
        relative = storage_relative_locator[len("sessions/"):]
        return self._sessions_root / relative

    # ------------------------------------------------------------------
    # drain 阶段
    # ------------------------------------------------------------------

    async def _drain(
        self, record: SubtreeDeleteRecord, idempotency_key: str
    ) -> None:
        """drain 阶段：逐 session 运行时排空 + fence CAS + 物理隔离 + 进度记录。

        按冻结顺序（node_id 排序）遍历冻结 session 集合；folder 跳过
        （无物理目录，由 finish 的行删除承担）；已在
        ``drained_session_ids`` 的 session 跳过（崩溃重入定点继续）。
        catalog deleting 先关闭准入，复合资源回调在 Session gate 外排空；
        再在 exclusive 内收敛 fence 与隔离，等待原 reader 后才搬移目录。
        """
        for session_id in sorted(record.frozen_session_locators):
            if session_id in record.drained_session_ids:
                continue
            target = session_delete_isolation_directory(self._sessions_root, idempotency_key, session_id)
            # 前序探测只持同key锁；取消仍先结算原worker，不提前进入排空。
            if await run_sync_shielded(lambda path=target: path.exists() or path.is_symlink()):
                # 恢复窗口（上次运行已隔离、进度未记）：隔离目标存在即证
                # 明上次的运行时/资源排空回调已成功返回（回调严格前于
                # fence CAS，fence 前于 rename）——否则 rename 根本不会
                # 发生。此时源目录已消失，重新回调只会对已隔离的 session
                # 再次 resolve 而 fail closed，从而阻断崩溃恢复。跳回
                # 调，交由 _drain_session 校验目标一致性并补记进度。
                async with self._session_gate.exclusive(session_id):
                    await self._drain_session(
                        idempotency_key=idempotency_key,
                        session_id=session_id,
                        storage_relative_locator=record.frozen_session_locators[
                            session_id
                        ],
                    )
                await run_sync_shielded(self._store.record_drain_progress, idempotency_key, session_id)
                continue
            # 首次排空等待包含 retention/creation 的 holder 与 gate；
            # 观察点必须先于这些等待，且此时尚未持有任何排空锁。
            await observe_phase(idempotency_key, "deletion.drain_waiting/" + session_id)
            if self._drain_thread_deletions is not None:
                await self._drain_thread_deletions(session_id)
            # retention saga 自己按 target→source→target 取单个 gate；此处
            # 不能先持 target gate，否则 source 阶段会形成双 Session gate。
            if self._fork_retention_release_callback is not None:
                await self._fork_retention_release_callback(session_id)
            source = self._date_bucket_dir(record.frozen_session_locators[session_id])
            control_scope = ExitStack()

            def open_control(
                source: Path, session_id: str, control_scope: ExitStack,
            ) -> SessionControlStore:
                if not (source / CONTROL_DATABASE_NAME).is_file():
                    raise RuntimeError(
                        "删除排空缺少原控制库: "
                        f"session_id={session_id}, artifact=session-control, "
                        f"operation_id={idempotency_key}"
                    )
                # 先登记关闭再交付连接；取消可能发生在 worker 返回之前。
                return control_scope.enter_context(
                    closing(SessionControlStore(source / CONTROL_DATABASE_NAME))
                )

            try:
                control = await run_sync_shielded(open_control, source, session_id, control_scope)
                await settle_thread_creations(
                    control=control,
                    session_id=session_id,
                    session_dir=source,
                    sessions_root=self._sessions_root,
                    session_gate=self._session_gate,
                    reason="session_deletion_pending",
                    fork_abort=self._fork_child_abort_callback,
                )
            finally:
                await run_sync_shielded(control_scope.close)
            async with AsyncExitStack() as drain_scope:
                # 长操作先退出原 holder，旧 lease 才能短时取得 Session gate
                # 结算；删除等待期间绝不持有它需要的 publish/write gate。
                for holder in self._session_drain_holders:
                    await drain_scope.enter_async_context(holder.lock_for(session_id))
                # 先等已准入 reader 退出；catalog deleting 已拒绝后续 reader。
                # 随后释放短 gate，让排空回调内的原操作能够取得它结算。
                async with self._session_gate.exclusive(session_id):
                    pass
                # 复合资源回调必须先于 fence CAS 与物理 rename。回调失败时
                # 保留源目录与 catalog deleting 状态，供同一 record 定点
                # 重试；不得制造"目录已删但进程/claim 未收敛"的伪成功。
                if self._session_drain_callback is not None:
                    await self._session_drain_callback(session_id)
                await drain_scope.enter_async_context(self._session_gate.exclusive(session_id))
                await self._drain_session(
                    idempotency_key=idempotency_key,
                    session_id=session_id,
                    storage_relative_locator=record.frozen_session_locators[
                        session_id
                    ],
                )
            await run_sync_shielded(self._store.record_drain_progress, idempotency_key, session_id)

    async def _drain_session(
        self,
        *,
        idempotency_key: str,
        session_id: str,
        storage_relative_locator: str,
    ) -> None:
        """单个 session 的物理隔离：fence CAS → rename → durability barrier。

        恢复窗口（上次运行 rename 已完成、进度未记）：隔离目标已存在且
        源日期桶目录已不在 → 校验目标一致性后幂等跳过 fence CAS 与
        rename，但仍须重做目录 durability barrier 后才允许补记进度。
        目标存在只证明 fence 已关闭，不能证明上次 fsync 已经完成。
        """
        source = self._date_bucket_dir(storage_relative_locator)
        target = session_delete_isolation_directory(self._sessions_root, idempotency_key, session_id)
        already_isolated = await run_sync_shielded(
            self._prepare_session_isolation, source, target, session_id, idempotency_key,
        )
        if not already_isolated:
            await observe_phase(idempotency_key, "deletion.fence_closed/" + session_id)
        await run_sync_shielded(
            self._isolate_session_directory, source, target,
            idempotency_key=idempotency_key, session_id=session_id,
            already_isolated=already_isolated,
        )
        await observe_phase(idempotency_key, "deletion.renamed/" + session_id)

    def _isolate_session_directory(
        self, source: Path, target: Path, *,
        idempotency_key: str, session_id: str, already_isolated: bool,
    ) -> None:
        """同一worker完成隔离和全部barrier，结算前不释放原删除锁。"""
        stage = "子树删除 drain"
        io_stage = "mkdir-isolation"
        try:
            if not already_isolated:
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(source, target)
                except OSError as error:
                    raise RuntimeError(
                        f"{stage}: 日期桶目录隔离失败: session_id={session_id}, "
                        f"operation_id={idempotency_key}, artifact=session-directory, "
                        f"stage=rename, error={type(error).__name__}, errno={error.errno}"
                    ) from error
            # 进度只承诺已 durable 的事实，目录 barrier 必须先于进度记录。
            io_stage = "fsync-isolation-bucket"
            _fsync_directory(target.parent)
            io_stage = "fsync-isolation-root"
            _fsync_directory(target.parent.parent)
            io_stage = "fsync-source-bucket"
            _fsync_directory(source.parent)
        except OSError as error:
            raise type(error)(
                error.errno,
                f"{stage}: session_id={session_id}, operation_id={idempotency_key}, "
                f"artifact=session-directory, stage={io_stage}, "
                f"error={type(error).__name__}, errno={error.errno}",
            ) from error

    def _prepare_session_isolation(
        self,
        source: Path,
        target: Path,
        session_id: str,
        idempotency_key: str,
    ) -> bool:
        """核验原源或隔离目标；未隔离时关闭本地fence，返回是否已隔离。

        - CAS 返回 ``False`` 且 fence 已 ``deleting`` → 幂等跳过（上次运行 CAS
          后、rename 前崩溃的恢复窗口）；
        - CAS 返回 ``False`` 且 generation 不符 → fail closed；
        - 控制库文件缺失 → fail closed（``SessionControlStore`` 构造会
          新建空库，必须先判存在性，绝不在源位置制造假库）。
        """
        stage = "子树删除 drain"
        if target.exists() or target.is_symlink():
            self._verify_isolated_target(source, target, session_id, stage=stage)
            return True
        if not source.is_dir() or source.is_symlink():
            raise RuntimeError(
                f"{stage}: 源日期桶目录缺失且隔离目标不存在，无法证明"
                f"（外部改动，fail closed）: session_id={session_id}, "
                f"operation_id={idempotency_key}, artifact=session-directory"
            )
        control_path = source / CONTROL_DATABASE_NAME
        if not control_path.is_file():
            raise RuntimeError(
                f"{stage}: session 日期桶目录缺少 {CONTROL_DATABASE_NAME}"
                f"（无法执行 fence CAS，fail closed）: "
                f"session_id={session_id}, artifact=session-control"
            )
        try:
            control = SessionControlStore(control_path)
        except sqlite3.Error as error:
            raise RuntimeError(
                f"{stage}: session-control.sqlite 无法打开: "
                f"session_id={session_id}, artifact=session-control, "
                f"error={type(error).__name__}, sqlite_code={getattr(error, 'sqlite_errorcode', None)}"
            ) from error
        try:
            control.settle_collaboration_for_session_delete()
            advanced = control.cas_fence_transition(
                _FENCE_INITIAL_GENERATION, "deleting"
            )
            if not advanced:
                state, generation = control.get_fence()
                if state != "deleting":
                    raise RuntimeError(
                        f"{stage}: session fence CAS 失败且 fence 非 "
                        f"deleting（generation 不符，fail closed）: "
                        f"session_id={session_id}, fence_state={state!r}, "
                        f"fence_generation={generation}"
                    )
        except KeyError as error:
            raise RuntimeError(
                f"{stage}: session-control fence row 缺失（库被外部改动，"
                f"fail closed）: session_id={session_id}, "
                "artifact=session-control"
            ) from error
        finally:
            control.close()
        return False

    def _verify_isolated_target(
        self,
        source: Path,
        target: Path,
        session_id: str,
        *,
        stage: str,
    ) -> None:
        """恢复窗口校验：隔离目标存在时验证源已不在且目标内容可归属。

        一致性判据（record 未冻结内容清单，无法逐字节对账，按可归属性
        fail closed）：源必须已不在（源+目标并存 = 外部改动）；目标必须
        是目录且携带 session-control.sqlite；其 fence 必须已是
        ``deleting``（fence CAS 严格先于 rename，该状态无法由本协议之外
        产生）。
        """
        if source.exists() or source.is_symlink():
            raise RuntimeError(
                f"{stage}: 源日期桶目录与隔离目标同时存在（外部改动，"
                f"fail closed）: session_id={session_id}, artifact=session-directory"
            )
        if not target.is_dir() or target.is_symlink():
            raise RuntimeError(
                f"{stage}: 隔离目标不是目录（外部改动，fail closed）: "
                f"session_id={session_id}, artifact=isolated-session-directory"
            )
        control_path = target / CONTROL_DATABASE_NAME
        if not control_path.is_file():
            raise RuntimeError(
                f"{stage}: 隔离目标缺少 {CONTROL_DATABASE_NAME}"
                f"（内容不一致，fail closed）: "
                f"session_id={session_id}, artifact=isolated-session-control"
            )
        try:
            control = SessionControlStore(control_path, read_only=True)
        except sqlite3.Error as error:
            raise RuntimeError(
                f"{stage}: 隔离目标 session-control.sqlite 无法打开: "
                f"session_id={session_id}, artifact=isolated-session-control, "
                f"error={type(error).__name__}, sqlite_code={getattr(error, 'sqlite_errorcode', None)}"
            ) from error
        try:
            state, _generation = control.get_fence()
        except (KeyError, sqlite3.Error) as error:
            raise RuntimeError(
                f"{stage}: 隔离目标控制库 fence 不可读（内容不一致，"
                f"fail closed）: session_id={session_id}, "
                "artifact=isolated-session-control, "
                f"error={type(error).__name__}"
            ) from error
        finally:
            control.close()
        if state != "deleting":
            raise RuntimeError(
                f"{stage}: 隔离目标 fence 非 deleting（fence CAS 严格先于 "
                f"rename，该状态无法由本协议产生，外部改动 fail closed）: "
                f"session_id={session_id}, fence_state={state!r}"
            )

    # ------------------------------------------------------------------
    # 结果投影
    # ------------------------------------------------------------------

    def _result_from_record(
        self,
        record: SubtreeDeleteRecord,
    ) -> SubtreeDeleteResult:
        return SubtreeDeleteResult(
            root_node_id=record.root_node_id,
            frozen_node_ids=tuple(item.node_id for item in record.frozen_node_ids),
            drained_session_ids=record.drained_session_ids,
            record_state=record.state,
        )
