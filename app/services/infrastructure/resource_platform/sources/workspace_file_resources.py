"""工作区文件来源 owner。

底层 watcher 只负责告诉 owner 哪些路径发生变化；本模块负责经
``SourceReconciler``/``StableSourceReader`` 稳定读取并发布内存快照。
业务 middleware 只读取快照，不在模型请求中直接访问磁盘，也不
直接调用 reader。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.core.failures import failure_detail
from app.core.phase_observer import observe_phase
from app.core.resource_uri import parse_resource_uri, skill_display_uri
from app.services.infrastructure.resource_platform.observation.resource_observation_channel import (
    ResourceObservation,
    ResourceObservationChannel,
    ResourceObservationSubscription,
)
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)
from app.services.infrastructure.resource_platform.sources.observed_source import (
    MAX_STABLE_READ_BYTES,
    STABLE_READ_ATTEMPTS,
    ObservedSourceDescriptor,
    ObservedSourceHandle,
    ObservedSourceRevision,
    SourceReconciler,
    is_source_rejection,
    mark_source_rejection,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    CODEX_WORKSPACE_SKILL_ROOT,
    CODEX_WORKSPACE_SKILL_URI_PREFIX,
)
from app.services.infrastructure.workspace_file_watch_service import (
    FILE_WATCH_QUEUE_SIZE,
    WorkspaceFileChange,
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)

MAX_WORKSPACE_RESOURCE_BYTES = MAX_STABLE_READ_BYTES


@dataclass(frozen=True, slots=True)
class WorkspaceFileResourceSnapshot:
    """来源 owner 发布的安全快照，不暴露给模型的物理 locator。"""

    uri: str
    revision: str | None
    content: str
    available: bool
    error: str | None = None
    exists: bool = True


@dataclass(frozen=True, slots=True)
class WorkspaceSkillDirectoryEntry:
    name: str
    path: Path
    uri: str
    source_id: str
    entry_identity: str
    distribution_id: str | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceSkillDirectorySnapshot:
    directory_id: str
    revision: str
    entries: tuple[WorkspaceSkillDirectoryEntry, ...]
    available: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class _SkillDirectoryHandle:
    root: Path
    scope: str
    scope_id: str | None
    declared_entries: tuple[str, ...] | None
    uri_prefix: str
    distribution_id: str | None


@dataclass(slots=True, eq=False)
class FileSourceObservation:
    """一次观察代次；候选只建立订阅，激活后才能更新原 registry 的事实。"""

    policy: SourceUpdatePolicy
    loop: asyncio.AbstractEventLoop
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    activated: asyncio.Event = field(default_factory=asyncio.Event)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    events: asyncio.Queue[WorkspaceFileChangeBatch] = field(default_factory=lambda: asyncio.Queue(maxsize=FILE_WATCH_QUEUE_SIZE))
    subscriptions: dict[tuple[Path, ...], asyncio.Task[None]] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    next_poll_at: float | None = None

    def check_running(self) -> None:
        if self.task is None:
            raise RuntimeError("文件来源观察任务尚未启动")
        if self.task.done():
            self.task.result()
            raise RuntimeError("文件来源观察任务意外退出")


def skill_entry_path(entry_dir: Path, *, reference: str, required: bool) -> Path | None:
    """预检发行组与运行期目录登记共用同一文件边界。"""
    if entry_dir.is_symlink():
        raise mark_source_rejection(RuntimeError(f"Skill entry 不允许 symlink: {reference}"))
    if not entry_dir.is_dir():
        if required:
            raise mark_source_rejection(RuntimeError(f"发行包内置 Skill 组目录不存在: {reference}"))
        return None
    path = entry_dir / "SKILL.md"
    if path.is_symlink():
        raise mark_source_rejection(RuntimeError(f"SKILL.md 不允许 symlink: {reference}"))
    if not path.is_file():
        if required:
            raise mark_source_rejection(RuntimeError(f"发行包内置 Skill 组缺少 SKILL.md: {reference}"))
        return None
    return path


class WorkspaceFileResourceRegistry:
    """共享工作区文件快照 registry。

    registry 只管理来源事实，不决定事实是否进入某个 thread 的上下文。
    稳定读取协议由 ``observed_source.SourceReconciler`` 承载；本类只负责
    登记 handle、发布轻量观察通知与提供权威内存快照。
    """

    def __init__(
        self,
        *,
        workspace_root: Path | None,
        watch_service: WorkspaceFileWatchService,
        project_root: Path | None = None,
        observation_channel: ResourceObservationChannel | None = None,
        gateway_skills_root: Path | None = None,
        gateway_instruction_home: Path | None = None,
        update_policy: SourceUpdatePolicy | None = None,
    ) -> None:
        if sum(root is not None for root in (workspace_root, gateway_skills_root, gateway_instruction_home)) != 1:
            raise ValueError("文件 owner 必须且只能绑定 Workspace 或 Gateway 配置域")
        self._workspace_root = workspace_root.resolve() if workspace_root is not None else None
        self._project_root = (project_root or Path.cwd()).resolve()
        self._watch_service = watch_service
        self._observation_channel = observation_channel or ResourceObservationChannel()
        self._gateway_skills_root = gateway_skills_root.absolute() if gateway_skills_root is not None else None
        self._gateway_instruction_home = gateway_instruction_home.absolute() if gateway_instruction_home is not None else None
        bundled_root = self._project_root / "resources" / "skills"
        self._bundled_skills_root = bundled_root.absolute()
        self._distribution_id: str | None = None
        self._reconciler = SourceReconciler()
        self._file_handles_by_uri: dict[str, ObservedSourceHandle] = {}
        self._entry_uris: dict[str, str] = {}
        self._snapshots: dict[str, WorkspaceFileResourceSnapshot] = {}
        self._skill_directories: dict[str, _SkillDirectoryHandle] = {}
        self._skill_directory_snapshots: dict[str, WorkspaceSkillDirectorySnapshot] = {}
        self._skill_entry_watch_roots: dict[str, tuple[Path, ...]] = {}
        self._initial_policy = update_policy or SourceUpdatePolicy()
        self._observation: FileSourceObservation | None = None
        self._observations: set[FileSourceObservation] = set()
        self._watch_filter = self._is_relevant_change
        self._watch_unavailable = False

    def register_file(
        self,
        *,
        uri: str,
        path: Path,
        source_id: str,
        entry_identity: str,
        optional: bool = False,
    ) -> WorkspaceFileResourceSnapshot:
        resource = parse_resource_uri(uri)
        # 可选指令绑定固定文件名，即使初次登记时不可读，也要观察原位的修复。
        if not path.is_absolute():
            path = path.absolute()
        if self._gateway_instruction_home is not None and (
            not optional or resource.scope != "gateway" or resource.kind != "agent-spec"
            or path != self._gateway_instruction_home / "AGENTS.md"
        ):
            raise mark_source_rejection(ValueError(f"Gateway 用户指令只允许登记 Home 下的 AGENTS.md: uri={uri}"))
        existing_handle = self._file_handles_by_uri.get(uri)
        if existing_handle is not None:
            descriptor = existing_handle.descriptor
            if (descriptor.source_id, descriptor.entry_identity) != (source_id, entry_identity):
                raise mark_source_rejection(ValueError(f"资源 URI identity 绑定冲突: uri={uri}"))
            if path != self._handle_path(existing_handle):
                raise mark_source_rejection(ValueError(f"资源 URI 绑定冲突: uri={uri}"))
            if existing_handle.allow_missing != optional:
                raise mark_source_rejection(ValueError(f"来源 handle 绑定冲突: source_id={source_id}"))
            snapshot = self._snapshots.get(uri)
            if snapshot is not None and snapshot.revision is not None:
                return snapshot
        snapshot = self._bind_file(
            uri=uri, path=path, source_id=source_id, entry_identity=entry_identity, optional=optional,
        )
        if existing_handle is None:
            self._watch_paths_changed()
        return snapshot

    def _bind_file(
        self, *, uri: str, path: Path, source_id: str, entry_identity: str, optional: bool = False,
    ) -> WorkspaceFileResourceSnapshot:
        """登记并稳定读取；Skill 文件由所属目录整批通知监听边界变化。"""
        if not optional:
            path = path.resolve()
            if not path.is_file() and path.exists():
                raise mark_source_rejection(RuntimeError(f"工作区资源路径不是文件: uri={uri}"))
        if self._entry_uris.get(entry_identity, uri) != uri:
            raise mark_source_rejection(ValueError(f"文件来源 entry_identity 冲突: entry_identity={entry_identity}"))
        allowed_root = self._gateway_instruction_home or self._allowed_root_for(path, reference=uri)
        handle = ObservedSourceHandle(
            descriptor=ObservedSourceDescriptor(
                source_id=source_id,
                source_kind="file",
                display_uri=uri,
                entry_identity=entry_identity,
            ),
            file_path=str(path),
            allowed_root=str(allowed_root),
            allow_missing=optional,
        )
        self._reconciler.bind_handle(handle)
        self._entry_uris[entry_identity] = uri
        self._file_handles_by_uri[uri] = handle
        snapshot = self._read_via_reconciler(uri)
        previous = self._snapshots.get(uri)
        self._snapshots[uri] = snapshot
        self._publish_observation(uri, previous, snapshot)
        return snapshot

    def source_descriptor_for_uri(self, uri: str) -> ObservedSourceDescriptor:
        """返回已登记 URI 对应的 owner identity，不从 locator 推导身份。"""
        try:
            return self._file_handles_by_uri[uri].descriptor
        except KeyError as error:
            raise KeyError(f"工作区资源尚未注册: uri={uri}") from error

    def source_id_for_uri(self, uri: str) -> str:
        return self.source_descriptor_for_uri(uri).source_id

    @property
    def workspace_root(self) -> Path:
        if self._workspace_root is None:
            raise RuntimeError("Gateway 文件 owner 没有 Workspace 根目录")
        return self._workspace_root

    @property
    def observation_channel(self) -> ResourceObservationChannel:
        """暴露唯一的轻量观察通道；registry 仍是快照事实的唯一发布者。"""
        return self._observation_channel

    def subscribe_observation(
        self,
        *,
        label: str,
    ) -> ResourceObservationSubscription:
        """订阅「已登记来源有新 revision」的轻量通知。

        通知只携带虚拟 URI、revision 和可用性，不携带正文；consumer 必须
        回到本 registry 的内存快照读取权威内容。
        """
        return self._observation_channel.subscribe(label=label)

    def unsubscribe_observation(
        self,
        subscription: ResourceObservationSubscription,
    ) -> bool:
        return self._observation_channel.unsubscribe(subscription)

    def snapshot(self, uri: str) -> WorkspaceFileResourceSnapshot:
        try:
            return self._snapshots[uri]
        except KeyError as error:
            raise KeyError(f"工作区资源尚未注册: uri={uri}") from error

    def has_inline_skill(self, uri: str, distribution_id: str) -> bool:
        snapshot = self._snapshots.get(uri)
        return self._distribution_id == distribution_id and snapshot is not None and snapshot.available and snapshot.exists

    def observed_revision(self, source_id: str) -> ObservedSourceRevision:
        """向语义图提供原 reconciler 的 accepted 值，不暴露读取 handle。"""
        return self._reconciler.observed_revision(source_id)

    def register_skill_directory(
        self, *, root: Path, scope: str, scope_id: str | None,
        declared_entries: tuple[str, ...] | None = None, distribution_id: str | None = None,
    ) -> WorkspaceSkillDirectorySnapshot:
        """登记固定一层边界；后续发现仅由共享 watcher 的 dirty 事件触发。"""
        expected_roots = (
            {"workspace": self._workspace_root / ".bkyd" / "skills", "inline": self._bundled_skills_root}
            if self._workspace_root is not None
            else {"gateway": self._gateway_skills_root}
        )
        root = root.absolute()
        codex = (
            scope == "workspace" and self._workspace_root is not None
            and root == self._workspace_root / CODEX_WORKSPACE_SKILL_ROOT
        )
        expected_root = expected_roots.get(scope)
        if not codex and (expected_root is None or root != expected_root.absolute()):
            raise ValueError(f"Skill 目录必须是已知固定根: scope={scope}")
        if scope == "inline":
            if self._distribution_id is not None and self._distribution_id != distribution_id:
                raise ValueError("运行期间发行身份变更，须重新加载内置 Skill")
            self._distribution_id = distribution_id
        uri_prefix = CODEX_WORKSPACE_SKILL_URI_PREFIX if codex else ""
        identity_fields = [scope, scope_id, declared_entries]
        if uri_prefix:
            identity_fields.append(uri_prefix)
        identity = json.dumps(identity_fields, ensure_ascii=False, separators=(",", ":"))
        directory_id = "skill-directory:" + hashlib.sha256(identity.encode()).hexdigest()
        handle = _SkillDirectoryHandle(root, scope, scope_id, declared_entries, uri_prefix, distribution_id)
        existing = self._skill_directories.get(directory_id)
        if existing is not None:
            if existing != handle:
                raise ValueError(f"Skill 目录绑定冲突: directory_id={directory_id}")
            return self.skill_directory_snapshot(directory_id)
        snapshot = self._reconcile_skill_directory(directory_id, handle)
        # 初次稳定读取完成后才让应用 loop 看见登记边界，避免 worker 编译窗口的半成品。
        self._skill_directories[directory_id] = handle
        self._watch_paths_changed()
        return snapshot

    def _watch_paths_changed(self) -> None:
        for observation in tuple(self._observations):
            observation.loop.call_soon_threadsafe(observation.changed.set)

    def skill_directory_snapshot(self, directory_id: str) -> WorkspaceSkillDirectorySnapshot:
        """只读取已接受的目录事实，不触碰文件系统。"""
        return self._skill_directory_snapshots[directory_id]

    def _reconcile_skill_directory(
        self, directory_id: str, handle: _SkillDirectoryHandle, *,
        changed: set[Path] | None = None, watch_ready: bool = False,
    ) -> WorkspaceSkillDirectorySnapshot:
        previous = self._skill_directory_snapshots.get(directory_id)
        entries: list[WorkspaceSkillDirectoryEntry] = []
        entry_watch_roots: list[Path] = []
        error = None
        try:
            root = handle.root
            reference = f"scope={handle.scope}, scope_id={handle.scope_id}"
            if root.is_symlink():
                raise mark_source_rejection(RuntimeError(f"Skill 根目录不允许 symlink: {reference}"))
            # 枚举前复用文件 owner 的域边界；中间段的内部链接可用，越界链接禁止跟随。
            allowed_root = self._allowed_root_for(root, reference=reference)
            if not root.resolve().is_relative_to(allowed_root):
                raise mark_source_rejection(ValueError(f"Skill 固定根越出已知允许根: {reference}"))
            if root.exists() and not root.is_dir():
                raise mark_source_rejection(RuntimeError(f"Skill 根路径不是目录: {reference}"))
            # 已知条目的变更只复核对应一级目录。根替换、溢出和错误恢复仍完整枚举。
            if changed is not None and previous is not None and previous.available:
                candidates = tuple(sorted(changed))
                entries.extend(entry for entry in previous.entries if entry.path.parent not in changed)
                entry_watch_roots.extend(path for path in self._skill_entry_watch_roots[directory_id] if path not in changed)
            elif handle.declared_entries is not None:
                if not root.is_dir():
                    raise mark_source_rejection(RuntimeError(f"发行包内置 Skill 根目录不存在: {reference}"))
                candidates = tuple(root / name for name in handle.declared_entries)
            else:
                candidates = tuple(sorted(root.iterdir())) if root.is_dir() else ()
            for entry_dir in candidates:
                entry_reference = f"{reference}, skill={entry_dir.name}"
                path = skill_entry_path(entry_dir, reference=entry_reference, required=handle.declared_entries is not None)
                if entry_dir.is_dir():
                    entry_watch_roots.append(entry_dir.absolute())
                if path is None:
                    continue
                if handle.scope_id is None:
                    raise mark_source_rejection(RuntimeError("gateway scope 的 scope_id 需要真实的 gateway_id，当前来源 owner 尚未绑定"))
                if handle.scope == "workspace" and not handle.uri_prefix and entry_dir.name.startswith(CODEX_WORKSPACE_SKILL_URI_PREFIX):
                    raise mark_source_rejection(ValueError(f"Skill URI 根名使用了保留前缀: {entry_reference}"))
                resource_name = handle.uri_prefix + entry_dir.name
                uri = skill_display_uri(scope=handle.scope, scope_id=handle.scope_id, skill_name=resource_name)
                source_id = f"skill-source:{handle.scope}:{resource_name}"
                entry_identity = f"skill-entry:{handle.scope}:{resource_name}"
                if uri in self._file_handles_by_uri:
                    descriptor = self.source_descriptor_for_uri(uri)
                    if (descriptor.source_id, descriptor.entry_identity) != (source_id, entry_identity):
                        raise mark_source_rejection(ValueError(f"Skill 文件来源 owner identity 绑定冲突: uri={uri}"))
                    self.refresh(uri, watch_ready=watch_ready)
                else:
                    self._bind_file(
                        uri=uri,
                        path=path,
                        source_id=source_id,
                        entry_identity=entry_identity,
                    )
                entries.append(WorkspaceSkillDirectoryEntry(
                    entry_dir.name, path, uri, source_id, entry_identity, handle.distribution_id,
                ))
            if changed is not None:
                if handle.declared_entries is None:
                    entries.sort(key=lambda entry: entry.path)
                    entry_watch_roots.sort()
                else:
                    order = {name: index for index, name in enumerate(handle.declared_entries)}
                    entries.sort(key=lambda entry: order[entry.name])
                    entry_watch_roots.sort(key=lambda path: order[path.name])
        except OSError as failure:
            error = failure_detail(
                failure, stage="skill-directory-read",
                label=f"Skill 固定目录读取失败: directory_id={directory_id}, scope={handle.scope}, scope_id={handle.scope_id}",
                include_reason=failure.filename is not None,
            )
        except (RuntimeError, ValueError) as failure:
            error = failure_detail(
                failure, stage="skill-directory-reconcile",
                label=f"Skill 固定目录对账失败: directory_id={directory_id}",
                include_reason=is_source_rejection(failure),
            )
        previous_roots = self._skill_entry_watch_roots.get(directory_id)
        self._skill_entry_watch_roots[directory_id] = tuple(entry_watch_roots)
        if error is None and previous is not None:
            current_uris = {entry.uri for entry in entries}
            for entry in previous.entries:
                if entry.uri not in current_uris:
                    self.refresh(entry.uri)
        revision = "sha256:" + hashlib.sha256(json.dumps(
            [(entry.name, entry.uri) for entry in entries], ensure_ascii=False,
            separators=(",", ":"),
        ).encode()).hexdigest()
        snapshot = WorkspaceSkillDirectorySnapshot(
            directory_id, revision, tuple(entries), error is None, error,
        )
        self._skill_directory_snapshots[directory_id] = snapshot
        if previous_roots is not None and previous_roots != self._skill_entry_watch_roots[directory_id]:
            self._watch_paths_changed()
        if snapshot != previous:
            self._observation_channel.notify(ResourceObservation(
                uri=None, directory_id=directory_id, revision=revision, available=snapshot.available,
            ))
        return snapshot


    def refresh(self, uri: str, *, watch_ready: bool = False) -> WorkspaceFileResourceSnapshot:
        if uri not in self._file_handles_by_uri:
            raise KeyError(f"工作区资源尚未注册: uri={uri}")
        snapshot = self._read_via_reconciler(uri, watch_ready=watch_ready)
        previous = self._snapshots.get(uri)
        self._snapshots[uri] = snapshot
        self._publish_observation(uri, previous, snapshot)
        return snapshot

    def _read_via_reconciler(self, uri: str, *, watch_ready: bool = False) -> WorkspaceFileResourceSnapshot:
        """消费原来源 owner 的已观察事实；可选缺失与空文件保持独立 revision。"""
        revision = self._reconciler.reconcile(self.source_id_for_uri(uri), watch_ready=watch_ready)
        return WorkspaceFileResourceSnapshot(
            uri=uri,
            revision=revision.revision or None,
            content=revision.content,
            available=revision.available,
            error=revision.error,
            exists=revision.exists,
        )

    def _allowed_root_candidates(self) -> tuple[Path, ...]:
        """当前配置域的允许根候选;按路径深度降序, deepest-match 优先。"""
        if self._workspace_root is not None:
            roots = {self._workspace_root, self._bundled_skills_root.resolve()}
        elif self._gateway_skills_root is not None:
            roots = {self._gateway_skills_root.resolve()}
        else:
            raise mark_source_rejection(RuntimeError("文件来源 owner 未绑定配置域"))
        return tuple(
            sorted(
                roots,
                key=lambda root: (len(root.parts), str(root)),
                reverse=True,
            )
        )

    def _allowed_root_for(self, resolved_path: Path, *, reference: str) -> Path:
        """解析来源所属的配置允许根;越出全部已知根的来源拒绝登记。

        允许根由配置域决定,不要求目录在 registry 构造时已存在。
        """
        for root in self._allowed_root_candidates():
            if resolved_path.is_relative_to(root):
                return root
        raise mark_source_rejection(ValueError(
            f"工作区文件来源必须位于已知允许根内: {reference}"
        ))

    def _publish_observation(
        self,
        uri: str,
        previous: WorkspaceFileResourceSnapshot | None,
        current: WorkspaceFileResourceSnapshot,
    ) -> None:
        """向观察通道发布轻量 change 通知，不携带正文。

        revision 或可用性发生变化才算一次新的事实；不可用时沿用上一个有效
        revision，保证 consumer 能识别「同一 revision 变为不可用」。
        """
        if previous is not None and (
            previous.revision,
            previous.available,
        ) == (current.revision, current.available):
            return
        self._observation_channel.notify(
            ResourceObservation(
                uri=uri,
                revision=current.revision,
                available=current.available,
            )
        )

    async def start(self) -> None:
        if self._observation is not None:
            raise RuntimeError("工作区文件来源 registry 不允许重复启动")
        observation = await self.prepare_update_policy(self._initial_policy)
        self.activate_update_policy(observation)

    async def prepare_update_policy(self, policy: SourceUpdatePolicy) -> FileSourceObservation:
        """候选订阅 ready 后才交付；失败只回收候选，不改变当前快照与任务。"""
        observation = FileSourceObservation(policy, asyncio.get_running_loop())
        self._observations.add(observation)
        task = asyncio.create_task(self._watch_loop(observation), name="backyard-workspace-file-resources")
        observation.task = task
        task.add_done_callback(lambda _task: observation.ready.set())
        try:
            await observation.ready.wait()
            observation.check_running()
        except BaseException:
            await self.close_observation(observation)
            raise
        return observation

    def activate_update_policy(self, observation: FileSourceObservation) -> None:
        if observation not in self._observations:
            raise RuntimeError("文件观察候选不属于当前 owner")
        observation.check_running()
        # 来源读取是同步的；与代次切换在同一事件循环步内完成，不接受旧代次迟到事件。
        self.reconcile(watch_ready=self._observation is None and observation.policy.uses_events)
        if self._observation is not None:
            self._observation.activated.clear()
        self._observation = observation
        interval = observation.policy.poll_seconds
        observation.next_poll_at = asyncio.get_running_loop().time() + interval if interval is not None else None
        observation.activated.set()

    def reconcile(self, *, watch_ready: bool = False) -> None:
        """监听、周期、初始和手动更新共用同一来源读取及发布链路。"""
        skill_uris = {entry.uri for directory in self._skill_directory_snapshots.values() for entry in directory.entries}
        for uri in tuple(self._file_handles_by_uri):
            if uri not in skill_uris:
                self.refresh(uri, watch_ready=watch_ready)
        for directory_id, handle in tuple(self._skill_directories.items()):
            self._reconcile_skill_directory(directory_id, handle, watch_ready=watch_ready)
        self._watch_unavailable = False

    def check_running(self) -> None:
        if self._observation is None:
            raise RuntimeError("文件来源观察任务尚未启动")
        self._observation.check_running()

    @property
    def observation(self) -> FileSourceObservation:
        self.check_running()
        assert self._observation is not None
        return self._observation

    def is_current_observation(self, observation: FileSourceObservation) -> bool:
        return self._observation is observation

    async def close_observation(self, observation: FileSourceObservation) -> None:
        task = observation.task
        try:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        finally:
            self._observations.discard(observation)
            if self._observation is observation:
                self._observation = None

    async def stop(self) -> None:
        results = await asyncio.gather(*(self.close_observation(item) for item in tuple(self._observations)), return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("文件观察任务关闭失败", errors)

    async def _watch_loop(self, observation: FileSourceObservation) -> None:
        try:
            await self._sync_watch_subscriptions(observation, publish=False)
            observation.ready.set()
            sync_roots = True
            while True:
                await observation.activated.wait()
                if observation is not self._observation:
                    continue
                if sync_roots:
                    await self._sync_watch_subscriptions(observation)
                sync_roots = True
                batch = await self._next_watch_event(observation)
                if observation is not self._observation:
                    continue
                if batch is None:
                    self.reconcile()
                else:
                    if batch.error is not None:
                        self._watch_unavailable = True
                        for uri, previous in tuple(self._snapshots.items()):
                            current = replace(previous, available=False, error=batch.error)
                            self._snapshots[uri] = current
                            self._publish_observation(uri, previous, current)
                        for directory_id, previous in tuple(self._skill_directory_snapshots.items()):
                            self._skill_directory_snapshots[directory_id] = replace(
                                previous, available=False, error=batch.error,
                            )
                            self._observation_channel.notify(ResourceObservation(
                                uri=None, directory_id=directory_id, revision=previous.revision, available=False,
                            ))
                    else:
                        changed_paths = {Path(change.path) for change in batch.changes}
                        reconcile_all_files = batch.overflow or self._watch_unavailable
                        dirty_directories: dict[str, set[Path] | None] = {}
                        for directory_id, handle in tuple(self._skill_directories.items()):
                            if reconcile_all_files or any(handle.root.is_relative_to(path) for path in changed_paths):
                                dirty_directories[directory_id] = None
                                continue
                            dirty = {
                                path if path.parent == handle.root else path.parent
                                for path in changed_paths
                                if path.parent == handle.root or (
                                    path.parent.parent == handle.root and path.name == "SKILL.md"
                                )
                            }
                            if handle.declared_entries is not None:
                                dirty.intersection_update(handle.root / name for name in handle.declared_entries)
                            if dirty:
                                dirty_directories[directory_id] = dirty
                        skill_uris = {
                            entry.uri for directory_id in dirty_directories
                            for entry in self.skill_directory_snapshot(directory_id).entries
                        }
                        for uri, handle in tuple(self._file_handles_by_uri.items()):
                            if uri in skill_uris:
                                continue
                            path = self._handle_path(handle)
                            if reconcile_all_files or any(
                                path.is_relative_to(changed) for changed in changed_paths
                            ):
                                self.refresh(uri)
                        for directory_id, changed in dirty_directories.items():
                            if observation is not self._observation:
                                break
                            directory = self._reconcile_skill_directory(
                                directory_id, self._skill_directories[directory_id], changed=changed,
                            )
                            for entry in directory.entries:
                                if changed is not None and entry.path.parent not in changed:
                                    continue
                                snapshot = self.snapshot(entry.uri)
                                await observe_phase(entry.uri, "workspace.source.watch.published", details={
                                    "revision": snapshot.revision, "available": snapshot.available,
                                    "registry_object_id": id(self),
                                    "subscriber_ids": self._observation_channel.subscriber_ids,
                                })
                        if observation is self._observation:
                            # 单文件编辑没有改变监听范围。目录登记变化另有 changed 通知。
                            sync_roots = (reconcile_all_files or not changed_paths
                                          or any(path.name != "SKILL.md" for path in changed_paths))
                            self._watch_unavailable = False
        finally:
            subscriptions = tuple(observation.subscriptions.values())
            observation.subscriptions.clear()
            for task in subscriptions:
                if not task.done():
                    task.cancel()
            if subscriptions:
                await asyncio.gather(*subscriptions, return_exceptions=True)

    async def _next_watch_event(self, observation: FileSourceObservation) -> WorkspaceFileChangeBatch | None:
        now = asyncio.get_running_loop().time()
        deadline = observation.next_poll_at
        timeout = max(0, deadline - now) if deadline is not None else None
        batch_task = asyncio.create_task(observation.events.get())
        config_task = asyncio.create_task(observation.changed.wait())
        try:
            done, _pending = await asyncio.wait(
                (batch_task, config_task), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
            )
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                interval = observation.policy.poll_seconds
                if interval is None:
                    raise RuntimeError("文件观察周期与策略不一致")
                observation.next_poll_at = asyncio.get_running_loop().time() + interval
                return None
            if config_task in done:
                if batch_task in done:
                    # 保留并发到达的登记通知，普通正文事件不会重建监听计划。
                    return batch_task.result()
                observation.changed.clear()
                return WorkspaceFileChangeBatch()
            return batch_task.result()
        finally:
            pending = tuple(task for task in (batch_task, config_task) if not task.done())
            for task in pending:
                task.cancel()
            await asyncio.gather(batch_task, config_task, return_exceptions=True)

    async def _sync_watch_subscriptions(self, observation: FileSourceObservation, *, publish: bool = True) -> None:
        """按当前安全边界增删监听；新增目录 ready 后立即重新对账。"""
        ready: set[Path] = set()
        while True:
            # 注册目录可能较深，逐段解析路径不能占用执行与观察共用的事件循环。
            desired = await asyncio.to_thread(self._desired_watch_roots) if observation.policy.uses_events else set()
            added = []
            for group in sorted(desired):
                task = observation.subscriptions.get(group)
                if task is not None and not task.done():
                    continue
                if task is not None:
                    task.result()
                observation.subscriptions[group] = asyncio.create_task(
                    self._pump_watch_roots(group, observation),
                    name=f"backyard-resource-watch:{group[0]}:{len(group)}",
                )
                added.append(group)
            for group in added:
                await self._watch_service.wait_until_ready(
                    group, change_filter=self._watch_filter, grouped=True,
                )
                task = observation.subscriptions[group]
                if task.done():
                    task.result()

            stale_keys = set(observation.subscriptions) - desired
            stale_tasks = [observation.subscriptions.pop(key) for key in stale_keys]
            for task in stale_tasks:
                if not task.done():
                    task.cancel()
            if stale_tasks:
                await asyncio.gather(*stale_tasks, return_exceptions=True)

            if not publish or observation is not self._observation:
                return
            if added:
                # 父目录启动期间编译线程可能刚登记子目录。等这些监听一起就绪，
                # 避免按父目录读一遍，随即又按同一批子目录重读。
                # 旧组关闭时可能有尚未送达的去抖事件。交接后用句柄元数据复核整个换组范围。
                ready.update(path for group in added for path in group)
                continue
            if not ready:
                return
            affected = tuple(
                (directory_id, handle)
                for directory_id, handle in tuple(self._skill_directories.items())
                if any(
                    root == handle.root
                    or root.is_relative_to(handle.root)
                    or handle.root.is_relative_to(root)
                    for root in ready
                )
            )
            # 目录对账已经覆盖其文件，包括在建立监听期间被删除的旧入口。
            skill_uris = {
                entry.uri for directory_id, _ in affected
                for entry in self.skill_directory_snapshot(directory_id).entries
            }
            for uri, handle in tuple(self._file_handles_by_uri.items()):
                if uri not in skill_uris and self._handle_path(handle).parent in ready:
                    self.refresh(uri, watch_ready=True)
            for directory_id, handle in affected:
                changed = None if any(handle.root.is_relative_to(root) for root in ready) else {
                    root for root in ready if root.parent == handle.root
                }
                self._reconcile_skill_directory(directory_id, handle, changed=changed, watch_ready=True)
            ready.clear()

    async def _pump_watch_roots(self, roots: tuple[Path, ...], observation: FileSourceObservation) -> None:
        # subscribe_roots 已在首次交付前等候 ready；整批就绪由订阅同步入口确认。
        async with aclosing(self._watch_service.subscribe_roots(roots, change_filter=self._watch_filter, grouped=True)) as batches:
            async for batch in batches:
                await observation.events.put(batch)

    def _desired_watch_roots(self) -> set[tuple[Path, ...]]:
        candidates: dict[Path, set[Path]] = {}

        def add_parents(directory: Path, boundary: Path) -> None:
            # 观察实际依赖及其替换／创建路径，不枚举任一父目录的子树。
            while directory.is_relative_to(boundary):
                boundaries = candidates.setdefault(directory, set())
                if boundary in boundaries:
                    break
                boundaries.add(boundary)
                directory = directory.parent

        for handle in tuple(self._file_handles_by_uri.values()):
            assert handle.allowed_root is not None  # 文件来源登记时固定。
            add_parents(self._handle_path(handle).parent, Path(handle.allowed_root))
        for directory_id, handle in tuple(self._skill_directories.items()):
            boundary = self.workspace_root if handle.scope == "workspace" else handle.root.parent.resolve()
            add_parents(handle.root, boundary)
            for entry_root in self._skill_entry_watch_roots.get(directory_id, ()):
                add_parents(entry_root, boundary)
        # 同一轮只解析一次共享祖先；下轮重新核验，不能沿用替换前的链接目标。
        roots: set[Path] = set()
        for path, boundaries in candidates.items():
            if path.is_dir():
                resolved = path.resolve()
                if any(resolved.is_relative_to(boundary) for boundary in boundaries):
                    roots.add(resolved)
        # 一个 Skill 根的一级目录共用原生浅监听，父目录独立保留以观察根替换。
        groups = set()
        for entries in tuple(self._skill_entry_watch_roots.values()):
            group = tuple(sorted(roots.intersection(entries)))
            if group:
                groups.add(group)
                roots.difference_update(group)
        groups.update((root,) for root in roots)
        return groups

    def _is_relevant_change(self, change: WorkspaceFileChange) -> bool:
        """在 watcher 入队/溢出判断前屏蔽与已登记来源无关的文件事件。"""
        changed = Path(change.path)
        # 编译线程可同时登记来源；先冻结 handle 集合，再执行可能跨线程交错的路径读取。
        if any(
            path == changed or path.is_relative_to(changed)
            for path in (self._handle_path(handle) for handle in tuple(self._file_handles_by_uri.values()))
        ):
            return True
        for handle in tuple(self._skill_directories.values()):
            root = handle.root
            if root == changed or root.is_relative_to(changed):
                return True
            if not changed.is_relative_to(root):
                continue
            depth = len(changed.relative_to(root).parts)
            if depth == 1 or (depth == 2 and changed.name == "SKILL.md"):
                return True
        return False

    @staticmethod
    def _handle_path(handle: ObservedSourceHandle) -> Path:
        if handle.file_path is None:
            raise mark_source_rejection(RuntimeError("文件来源 handle 缺少 file_path"))
        return Path(handle.file_path)


__all__ = [
    "MAX_WORKSPACE_RESOURCE_BYTES",
    "STABLE_READ_ATTEMPTS",
    "WorkspaceFileResourceRegistry",
    "WorkspaceFileResourceSnapshot",
]
