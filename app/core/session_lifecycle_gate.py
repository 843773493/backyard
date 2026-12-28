"""跨进程生命周期 gate、读 guard 与通用 operation lease 类型合同（OpenSpec 2.3-E/2.3-F）。

固定锁序（不得反向获取或同时持有两个 Session gate）::

    NavigationTopologyGate → 至多一个 SessionLifecycleGate / SessionReadGuard
    → 至多一个 SQLite 写事务

拓扑/Session gate 均为跨平台跨进程短时共享/独占文件锁：

- topology 锁文件：<workspace .bkyd>/navigation/topology.lock；
- session gate 锁文件：
  <workspace .bkyd>/navigation/session-lifecycle-gates/{session_id}.lock；
- 锁文件只创建、从不删除或重建（锁 inode 不重建）；进程退出时由 OS
  自动释放；同进程经不同 fd 重复获取同一把锁同样互斥（不可重入）。

OperationHolderGate 使用独立固定分片 OS 锁证明长操作 holder 存活；网络/等待
仅持此锁，不持拓扑/Session gate。恢复任务在独立锁释放后才可换 lease token。

通用 operation lease（SessionOperationLease）的字段集与状态闭集在
本模块冻结（design.md「通用lease」）；持久化实现（schema、非终态索引、
跨库「先 durable commit 再 terminal」顺序）位于 SessionControlStore。
lease 没有墙钟自动到期；恢复 owner 验证旧 holder 失效并 CAS 新 token
后才可继续或 settle。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import zlib
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Self

import portalocker

from app.core.identifier import validate_session_id
from app.core.key_lock_pool import KEY_LOCK_SHARDS


class SessionDeletionPendingError(RuntimeError):
    """catalog/fence 已进入删除流，新业务准入或可见性发布必须取消（2.3-D）。

    统一错误合同：catalog 节点 deleting 或 local fence deleting 时，新
    thread 创建/history/detail/mutation 准入一律返回本错误（fail closed，
    不得回退 active、不得扫盘恢复）。调用方按稳定 identity 收敛已准入
    operation 后终止；本错误不重试、不换 key 重放。
    """


__all__ = [
    "SESSION_OPERATION_LEASE_KINDS",
    "SESSION_OPERATION_LEASE_STATES",
    "SESSION_OPERATION_LEASE_TERMINAL_STATES",
    "NavigationMutationQueueOwnerGate",
    "NavigationTopologyGate",
    "OperationHolderGate",
    "SessionDeletionPendingError",
    "SessionLifecycleGate",
    "SessionOperationLease",
    "SessionReadGuard",
    "ThreadExecutionHolderGate",
]

# workspace 导航目录名（<workspace .bkyd>/navigation/）。
_NAVIGATION_DIRECTORY_NAME = "navigation"
# per-session gate 锁文件目录名（2.3-E 冻结路径）。
_SESSION_GATE_DIRECTORY_NAME = "session-lifecycle-gates"
# workspace 级 topology 锁文件名。
_TOPOLOGY_LOCK_FILE_NAME = "topology.lock"
_NAVIGATION_QUEUE_OWNER_LOCK_FILE_NAME = "mutation-queue-owner.lock"
_LOCK_RETRY_SECONDS = 0.05
# 仅登记正在等待的调用。通知只用于提前重试，锁资格始终由 OS 裁决。
_RELEASE_WAITERS: dict[tuple[asyncio.AbstractEventLoop, Path], set[asyncio.Event]] = {}

# 通用 operation lease 状态闭集（design.md §544）。
SESSION_OPERATION_LEASE_STATES = (
    "active",
    "settling",
    "completed",
    "cancelled",
    "failed",
)
# 终态闭集：进入终态后旧 fencing token 的 callback 一律失败。
SESSION_OPERATION_LEASE_TERMINAL_STATES = ("completed", "cancelled", "failed")

# operation kind 闭集（design.md §544 原文冻结，不得按名称猜测扩展）。
SESSION_OPERATION_LEASE_KINDS = (
    "thread_creation",
    "board_migration",
    "collaboration_fanout",
    "runtime_owner",
    "execution",
    "context_control",
    "communication_source",
    "communication_target",
    "federated_call",
    "remote_observation",
    "attachment",
    "fork_retention",
    "session_catalog_mutation",
)


@dataclass(frozen=True, slots=True)
class SessionOperationLease:
    """session_operation_leases 表行的不可变投影（2.3-E 通用 lease）。

    captured_lifecycle_generation 是准入时捕获的 fence generation；
    holder_generation / fencing_token 是每行单调递增的领取/CAS 令牌
    （仅恢复接管时 +1，旧 token callback 一律失败）；revision 是此
    lease 行的变更序号，成功状态转换与恢复接管均 +1。created_at 是
    lease owner 首次写入的 UTC 时刻；updated_at 初建时等于 created_at，
    此后记录最近一次成功状态转换或接管的 UTC 时刻。操作源创建时刻
    和过期期限由各自 owner 定义。
    state 闭集为
    active|settling|completed|cancelled|failed；lease 没有墙钟自动到期，
    recovery_ref 是可选的稳定恢复引用（不含物理路径或凭据）。
    """

    lease_id: str
    operation_kind: str
    operation_identity: str
    preimage_hash: str
    captured_lifecycle_generation: int
    holder_generation: int
    fencing_token: int
    state: str
    revision: int
    recovery_ref: str | None
    created_at: str
    updated_at: str


def _navigation_root(sessions_root: Path) -> Path:
    """由会话物理树根解析 workspace 导航目录。

    sessions_root 是 .bkyd/sessions/ 目录；其父目录即 workspace
    .bkyd/ 根（与会话目录权威索引、迁移 staging 的既有推导口径
    一致）。调用方必须显式传入受控运行时状态中的会话树根。
    """
    if not isinstance(sessions_root, Path):
        raise TypeError(f"sessions_root 必须是 Path: {sessions_root!r}")
    return sessions_root.expanduser().resolve().parent / _NAVIGATION_DIRECTORY_NAME


class _CrossProcessFileLock:
    """基于 portalocker 的跨平台跨进程文件锁。

    每次获取独立 open 一个 fd：同进程两次获取经两个不同 fd 同样按
    OS 语义互斥（不可重入，无双 gate）；进程退出时 OS 关闭全部 fd 并
    自动释放锁。锁文件只创建（O_CREAT），从不 unlink 或重建。
    """

    def __init__(self, path: Path, *, exclusive: bool, wait: bool = True) -> None:
        self._path = path
        self._exclusive = exclusive
        self._wait = wait
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        """锁文件绝对路径（诊断/测试用）。"""
        return self._path

    @property
    def acquired(self) -> bool:
        """非阻塞探测是否已取得 OS 锁；成功持锁才可证明旧 holder 停止。"""
        return self._fd is not None

    async def wait_for_release(self) -> None:
        loop = asyncio.get_running_loop()
        key = (loop, self._path)
        waiters = _RELEASE_WAITERS.setdefault(key, set())
        released = asyncio.Event()
        waiters.add(released)
        # 其他进程或线程释放时没有本地通知，仍按原间隔探测。
        retry = loop.call_later(_LOCK_RETRY_SECONDS, released.set)
        try:
            await released.wait()
        finally:
            retry.cancel()
            waiters.remove(released)
            if not waiters:
                del _RELEASE_WAITERS[key]

    async def __aenter__(self) -> Self:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        mode = portalocker.LOCK_EX if self._exclusive else portalocker.LOCK_SH
        try:
            while True:
                try:
                    portalocker.lock(fd, mode | portalocker.LOCK_NB)
                except portalocker.AlreadyLocked:
                    if not self._wait:
                        os.close(fd)
                        return self
                    await self.wait_for_release()
                else:
                    break
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                portalocker.unlock(fd)
            finally:
                os.close(fd)
            for released in _RELEASE_WAITERS.get((asyncio.get_running_loop(), self._path), ()):
                released.set()


class SessionReadGuard(_CrossProcessFileLock):
    """Session 共享读 guard（2.3-E；6.14 跨 Session copy 的 source guard）。

    LOCK_SH 覆盖 cold read / source snapshot 冻结的全部 handle 阶段；
    删除流对同一锁文件取 exclusive，因此必须等待全部 read guard 释放。
    guard 持有期间不得再取 topology exclusive 或另一个 Session gate
    （固定锁序）。
    """


class NavigationTopologyGate:
    """workspace 级跨进程导航拓扑 gate。

    exclusive() 临界区只包住 catalog 的单个 SQLite 事务与必要的预检；
    shared() 用于短时准入（fresh 校验 + 建立 lease/等价 record）。
    临界区必须短：不得在临界区内等待模型、网络或长时间 worker。
    锁序固定为 topology → Session gate → SQLite 写事务。
    """

    def __init__(self, sessions_root: Path) -> None:
        self._lock_path = _navigation_root(sessions_root) / _TOPOLOGY_LOCK_FILE_NAME

    @property
    def lock_path(self) -> Path:
        """topology 锁文件绝对路径（诊断/测试用）。"""
        return self._lock_path

    def exclusive(self) -> _CrossProcessFileLock:
        """以 exclusive 语义进入导航拓扑临界区（导航 create/move/delete）。"""
        return _CrossProcessFileLock(self._lock_path, exclusive=True)

    def shared(self) -> _CrossProcessFileLock:
        """以 shared 语义进入导航拓扑临界区（短时准入 fresh 校验）。"""
        return _CrossProcessFileLock(self._lock_path, exclusive=False)


class NavigationMutationQueueOwnerGate:
    """工作区 mutation queue 的跨进程 owner 锁，不持有 topology gate。

    owner 进程在 worker 生命周期内持锁；锁文件只创建、不删除或重建，进程退出
    后由 OS 释放。SQLite 中的 owner generation 才是 durable fencing 值，OS 锁只
    提供旧 owner 已停止的接管证据。
    """

    def __init__(self, sessions_root: Path) -> None:
        self._lock_path = (
            _navigation_root(sessions_root) / _NAVIGATION_QUEUE_OWNER_LOCK_FILE_NAME
        )

    @property
    def lock_path(self) -> Path:
        """owner 锁文件绝对路径（诊断/测试用）。"""
        return self._lock_path

    def exclusive(self) -> _CrossProcessFileLock:
        """取得 workspace 唯一 queue worker owner。"""
        return _CrossProcessFileLock(self._lock_path, exclusive=True)


class OperationHolderGate:
    """长操作 holder 的独立 OS 锁；不持有 Session gate 或业务状态。

    固定分片仅限制锁 inode 数量，SQLite lease token 仍是唯一 durable fencing。
    恢复方非阻塞取得同一分片 exclusive 后才可证明旧 holder 已停止；嵌套
    exclusive 运行面须使用不同 namespace。shared 只保护原操作的持有期，
    删除用同一分片 exclusive 等待全部持有者退出。锁文件只创建，不删除或重建。
    """

    def __init__(self, sessions_root: Path, *, namespace: str) -> None:
        if not namespace.isidentifier():
            raise ValueError(f"holder namespace 必须是标识符: {namespace!r}")
        self._root = _navigation_root(sessions_root) / "operation-holder-gates"
        self._namespace = namespace

    def lock_for(
        self, key: str, *, wait: bool = True, exclusive: bool = True,
    ) -> _CrossProcessFileLock:
        if not isinstance(key, str) or not key:
            raise ValueError(f"holder key 必须是非空字符串: {key!r}")
        shard = zlib.crc32(key.encode("utf-8")) % KEY_LOCK_SHARDS
        path = self._root / f"{self._namespace}-{shard:02d}.lock"
        return _CrossProcessFileLock(path, exclusive=exclusive, wait=wait)


class ThreadExecutionHolderGate:
    """每个精确 Thread 的长执行 holder；不持有 topology/Session gate。

    仅非阻塞取得，拿不到即旧执行者仍在；禁止按时间抢占。锁 inode 不删除，
    同 Thread 在原任务、受保护写入和终态结算完成后才释放，sibling 不共享锁。
    """

    def __init__(self, sessions_root: Path) -> None:
        self._root = _navigation_root(sessions_root) / "thread-execution-holders"

    def lock_for(self, session_id: str, thread_id: str) -> _CrossProcessFileLock:
        if not session_id or not thread_id:
            raise ValueError("execution holder 必须携带精确 Session/Thread identity")
        key = hashlib.sha256(f"{session_id}\0{thread_id}".encode()).hexdigest()
        return _CrossProcessFileLock(self._root / f"{key}.lock", exclusive=True, wait=False)


class SessionLifecycleGate:
    """per-session 跨进程生命周期 gate。

    锁文件为 navigation/session-lifecycle-gates/{session_id}.lock。
    exclusive() 是短时准入/删除临界区；shared() 返回 SessionReadGuard，
    覆盖 cold read 的全部 handle。锁文件按 session_id 一会话一把，
    目录内不使用任何非 canonical ID 命名。
    """

    def __init__(self, sessions_root: Path) -> None:
        self._gates_root = (
            _navigation_root(sessions_root) / _SESSION_GATE_DIRECTORY_NAME
        )

    @property
    def gates_root(self) -> Path:
        """session gate 锁文件目录（诊断/测试用）。"""
        return self._gates_root

    def _lock_path(self, session_id: str) -> Path:
        validate_session_id(session_id)
        return self._gates_root / f"{session_id}.lock"

    def exclusive(self, session_id: str) -> _CrossProcessFileLock:
        """以 exclusive 语义进入指定 session 的生命周期临界区。"""
        return _CrossProcessFileLock(self._lock_path(session_id), exclusive=True)

    def shared(self, session_id: str, *, wait: bool = True) -> SessionReadGuard:
        """以 shared 语义取得指定 session 的读 guard（删除等待其释放）。"""
        return SessionReadGuard(self._lock_path(session_id), exclusive=False, wait=wait)

    @asynccontextmanager
    async def admit(
        self, topology: NavigationTopologyGate, lifetime: AsyncExitStack, session_id: str, *, exclusive: bool,
        topology_exclusive: bool = False,
    ) -> AsyncIterator[None]:
        """在短拓扑锁内校验准入，Session 锁由调用者持有至自身操作完成。"""
        guard = _CrossProcessFileLock(self._lock_path(session_id), exclusive=exclusive, wait=False)
        lock_topology = topology.exclusive if topology_exclusive else topology.shared
        while True:
            async with lock_topology():
                await guard.__aenter__()
                if guard.acquired:
                    lifetime.push_async_exit(guard)
                    yield
                    return
            # 某个 Session 的读取仍在进行时，其排队 writer 不阻塞其它会话的拓扑操作。
            await guard.wait_for_release()
