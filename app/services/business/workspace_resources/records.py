"""领域 owner 的保留与关联记录；不复制 PTY 或 Playwright 运行事实。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable, Iterator, KeysView
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Never

from pydantic import ConfigDict, StrictInt, TypeAdapter, ValidationError
from pydantic_core import to_json

from app.abstractions.workspace_resources import ResourceKind, RetentionScope
from app.core.failures import failure_detail
from app.core.identifier import validate_session_id, validate_thread_id
from app.core.resource_uri import ResourceUriGrammarError, parse_resource_uri
from app.core.shielded_cleanup import run_sync_shielded
from app.core.workspace_identity import validate_workspace_id


@dataclass(frozen=True, slots=True)
class ThreadRef:
    session_id: str
    thread_id: str

    def __post_init__(self) -> None:
        validate_session_id(self.session_id)
        validate_thread_id(self.thread_id)


@dataclass(slots=True)
class ForkAttachReceipt:
    """原 owner 的一次 fork attach 事实；不复制当前生命周期或外部实例。"""

    creation_key: str
    target_thread: ThreadRef
    expected_revision: StrictInt
    state: Literal["dispatching", "committed", "rejected"]
    lease_id: str | None = None
    committed_revision: StrictInt | None = None
    error: str | None = None

    def validate(self, key: str, revision: int) -> None:
        if not self.creation_key or self.creation_key != key or self.expected_revision < 1:
            raise ValueError("fork attach 回执缺少冻结 operation 身份或版本")
        if self.state not in {"dispatching", "committed", "rejected"}:
            raise ValueError("fork attach 回执状态无效")
        if self.state == "committed" and (
            self.committed_revision != self.expected_revision + 1 or self.committed_revision > revision
        ):
            raise ValueError("fork attach 提交回执版本与原 owner 不一致")
        if self.state != "committed" and self.committed_revision is not None:
            raise ValueError("未提交的 fork attach 不能携带提交版本")
        if self.state != "rejected" and not self.lease_id:
            raise ValueError("已派发的 fork attach 缺少精确 operation lease")


@dataclass(slots=True)
class OwnedResourceRecord:
    resource_id: str
    workspace_id: str
    # 资源创建时记录的来源 Thread，是起源事实，不随显式关联的增删而改变。
    source_thread: ThreadRef | None
    retention_scope: RetentionScope
    title: str
    created_at: str
    updated_at: str
    # 当前显式关联列表，可变且可空；Thread 级资源为空时，查询仍可按 source_thread 筛选。
    # 该列表只记录关联，不代表操作租约持有者或完整准入结果。
    thread_associations: list[ThreadRef] = field(default_factory=list)
    # owner 持久化的传输授权版本，用于版本校验，并与外部 transport_owner_revision 对账。
    owner_revision: StrictInt = 1
    # 生命周期状态；观察时来自外部运行快照，创建、停止或删除期间也可处于过渡状态。
    status: str = "creating"
    # 外部状态及前次操作结果的核实状态，与生命周期状态分开。
    reconciliation_status: str = "reconcile_required"
    unattached_since: str | None = None
    error: str | None = None
    fork_attachments: dict[str, ForkAttachReceipt] = field(default_factory=dict)
    # 仅记录 Terminal 创建 intent 的受管 cwd；占用仍由原 lease 账本保存。
    working_directory_uri: str | None = None
    browser_profile: Literal["isolated", "persistent"] | None = None
    # 原 Terminal 创建超时仍归这条 operation lease，普通运行快照不能代为结清。
    pending_creation_lease_id: str | None = None
    terminal_icon: str | None = None

    @property
    def uses_persistent_browser_profile(self) -> bool:
        # 旧记录的无来源浏览器是持久资料浏览器；新创建直接记录资料类型。
        return self.browser_profile == "persistent" if self.browser_profile is not None else self.source_thread is None

    def validate(self, workspace_id: str, kind: ResourceKind) -> None:
        if self.workspace_id != workspace_id:
            raise ValueError(f"资源 记录工作区冲突: resource_id={self.resource_id}")
        if self.working_directory_uri is not None:
            directory = parse_resource_uri(self.working_directory_uri)
            if (kind != "terminal" or directory.scope != "workspace" or directory.scope_id != workspace_id
                    or directory.kind != "attachments" or directory.gateway_authority is not None or len(directory.tail_segments) != 1):
                raise ValueError("Terminal 工作目录必须是同工作区附件目录根 URI")
        if not self.resource_id.startswith("term_" if kind == "terminal" else "browser_") or self.owner_revision < 1:
            raise ValueError(f"资源 记录身份或版本无效: {self.resource_id}")
        if self.retention_scope not in {"thread", "workspace"}:
            raise ValueError(f"资源 保留范围无效: {self.retention_scope}")
        if self.source_thread is None and self.retention_scope != "workspace":
            raise ValueError("临时资源必须有来源 Thread")
        if self.reconciliation_status not in {"verified", "unknown", "reconcile_required"}:
            raise ValueError(f"资源 恢复事实无效: {self.resource_id}")
        if len(set(self.thread_associations)) != len(self.thread_associations):
            raise ValueError(f"资源 Thread 关联重复: {self.resource_id}")
        if self.retention_scope == "thread" and any(
            item != self.source_thread for item in self.thread_associations
        ):
            raise ValueError(f"临时 资源 关联超出来源 Thread: {self.resource_id}")
        for value in (self.created_at, self.updated_at, self.unattached_since):
            if value is not None:
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo is None:
                    raise ValueError(f"资源 时间必须包含时区: {self.resource_id}")
        if self.unattached_since is not None and (
            self.retention_scope != "thread" or self.thread_associations
        ):
            raise ValueError(f"资源 孤儿期限与关联冲突: {self.resource_id}")
        for key, receipt in self.fork_attachments.items():
            receipt.validate(key, self.owner_revision)


_RESOURCE_RECORDS = TypeAdapter(list[OwnedResourceRecord], config=ConfigDict(extra="forbid"))


class ResourceRecordStore:
    """原 owner 的唯一持久快照；读取副本，写盘成功后才发布。"""

    def __init__(self, *, workspace_root: Path, workspace_id: str, kind: ResourceKind,
                 on_changed: Callable[[frozenset[str]], None] | None = None) -> None:
        self.kind = kind
        self.workspace_id = validate_workspace_id(workspace_id)
        self.path = workspace_root / ".boxteam" / f"{kind}-resources.json"
        self._records: dict[str, OwnedResourceRecord] = {}
        self._write_lock = asyncio.Lock()
        self._on_changed = on_changed
        try:
            with self._io("read"):
                if not self.path.exists():
                    return
                payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            self._raise_failure("decode", error)
        if not isinstance(payload, dict):
            self._raise_failure("validate", TypeError("记录根必须是对象"))
        if payload.get("schema_version") != 1 or payload.get("workspace_id") != workspace_id:
            self._raise_failure("validate", ValueError("持久格式或工作区不匹配"))
        if not isinstance(payload.get("records"), list):
            self._raise_failure("validate", TypeError("records 必须是数组"))
        try:
            # 结构直接取自现有 dataclass；Thread/回执/URI 的业务规则仍由原 owner 核对。
            candidate = {}
            for record in _RESOURCE_RECORDS.validate_python(payload["records"]):
                record.validate(workspace_id, kind)
                if record.resource_id in candidate:
                    raise ValueError(f"资源 owner 记录重复: {record.resource_id}")
                candidate[record.resource_id] = record
        except (ValueError, TypeError) as error:
            self._raise_failure("validate", error)
        self._records = candidate

    def _raise_failure(self, stage: str, error: OSError | ValueError | TypeError) -> Never:
        error.add_note(f"资源 owner 记录位置: {self.path}")
        detail = failure_detail(error, stage=stage,
            label=f"资源 owner 记录失败: workspace_id={self.workspace_id}, kind={self.kind}",
        )
        if isinstance(error, OSError):
            if (winerror := getattr(error, "winerror", None)) is not None:
                raise type(error)(error.errno, detail, None, winerror) from error
            raise type(error)(error.errno, detail) from error
        if isinstance(error, ResourceUriGrammarError):
            raise ResourceUriGrammarError(error.reason_code, detail) from error
        if isinstance(error, (ValidationError, UnicodeError, json.JSONDecodeError)):
            raise ValueError(detail) from error  # noqa: TRY004 — 拒绝持久正文或编码，不是调用参数类型。
        raise type(error)(detail) from error

    @contextmanager
    def _io(self, stage: str) -> Iterator[None]:
        """在唯一文件访问点报告身份与阶段，原始位置仅留诊断和原因链。"""
        try:
            yield
        except OSError as error:
            self._raise_failure(stage, error)

    def ids(self) -> KeysView[str]:
        return self._records.keys()

    def get(self, resource_id: str) -> OwnedResourceRecord | None:
        record = self._records.get(resource_id)
        return None if record is None else deepcopy(record)

    def all(self) -> tuple[OwnedResourceRecord, ...]:
        return tuple(deepcopy(record) for record in self._records.values())

    async def save(self, *records: OwnedResourceRecord) -> None:
        """原资源锁覆盖 worker 结算；所有资源共用同一原子文件写入顺序。"""
        if not records:
            return
        async with self._write_lock:
            # 相同观察已由原读写入口核验；不重复排队worker或重写整份快照。
            changed = frozenset(record.resource_id for record in records
                                if self._records.get(record.resource_id) != record)
            if not changed:
                return
            loop = asyncio.get_running_loop()

            def publish() -> None:
                candidate = {**self._records, **{record.resource_id: deepcopy(record) for record in records}}
                for record in candidate.values():
                    record.validate(self.workspace_id, self.kind)
                with self._io("write"):
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    pending = self.path.with_suffix(".tmp")
                    with pending.open("wb") as stream:
                        stream.write(to_json({
                            "schema_version": 1,
                            "workspace_id": self.workspace_id,
                            "records": list(candidate.values()),
                        }))
                        stream.flush()
                        os.fsync(stream.fileno())
                    pending.replace(self.path)
                self._records = candidate
                if self._on_changed is not None:
                    # 在提交点排回原事件循环；调用方取消也不能漏掉已提交的变更通知。
                    loop.call_soon_threadsafe(self._on_changed, changed)

            # TODO(5.4)：worker 不可抢占原生 I/O；同步冷加载、lease 写盘和整次关闭仍须分别核实。
            await run_sync_shielded(publish)
