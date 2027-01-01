from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.schemas.internal_v2.session_navigation.operations import validate_operation_id
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryRevisionDTO,
    WorkspaceFileMutationIntentDTO,
    WorkspaceFileURI,
)


class _WorkspaceMetadataDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkspaceDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    name: str
    project_type: str | None = None
    git: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)
    data_directory: str | None = Field(default=None, description="所属工作区在目标机器上的业务数据展示位置，不作资源定位")


class WorkspaceContextDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    project_type: str | None = None
    languages: list[str] = Field(default_factory=list)
    git: dict[str, Any] = Field(default_factory=dict)
    index_status: dict[str, Any] = Field(default_factory=dict)
    config: dict[str, Any] = Field(default_factory=dict)


class WorkspaceIndexStatusDTO(BaseModel):
    status: str
    indexed_files: int = 0
    last_updated: str | None = None


class WorkspaceIndexRebuildDTO(BaseModel):
    status: str
    job_id: str


WorkspaceFileScope = Literal["workspace", "filesystem"]
FileTreeShortcutSource = Literal["session", "workspace"]


class WorkspaceFileRootsDTO(BaseModel):
    workspace_uri: WorkspaceFileURI
    filesystem_uri: WorkspaceFileURI
    filesystem_label: str


WorkspaceGitComparison = Literal["staged", "unstaged", "untracked", "conflict", "baseline"]
WorkspaceGitLocalAction = Literal[
    "initialize", "stage", "unstage", "commit", "create_branch", "checkout", "stage_selection", "undo_commit",
    "discard", "create_worktree", "delete_worktree", "force_delete_worktree", "unstage_selection", "verify_revert_selection",
    "merge", "merge_abort", "merge_continue", "rebase", "rebase_abort", "rebase_continue",
    "cherry_pick", "cherry_pick_abort", "rename_branch", "delete_branch", "force_delete_branch",
    "create_tag", "delete_tag", "stash", "inspect_conflicts", "resolve_conflicts",
    "inspect_worktree_migration", "migrate_worktree", "move_file", "remove_file",
]


class WorkspaceGitChangeDTO(_WorkspaceMetadataDTO):
    path: WorkspaceFileURI
    staged: str
    unstaged: str
    untracked: bool
    conflicted: bool
    repository_path: str
    original_repository_path: str | None = None
    workspace_path: WorkspaceFileURI | None = None


class WorkspaceGitParentDTO(_WorkspaceMetadataDTO):
    repository_id: str
    native_root: str
    can_open: bool


class WorkspaceGitUnsafeRepositoryDTO(_WorkspaceMetadataDTO):
    repository_id: str
    native_root: str
    root_uri: WorkspaceFileURI


class WorkspaceGitRepositoryDTO(_WorkspaceMetadataDTO):
    repository_id: str
    root_uri: WorkspaceFileURI
    name: str
    changes: list[WorkspaceGitChangeDTO]
    rebasing: bool = False
    refs_revision: int
    linked_worktree: bool = False
    merging: bool = False
    cherry_picking: bool = False
    branch: str | None = None
    commit: str | None = None
    upstream: str | None = None
    ahead: int = 0
    behind: int = 0
    has_remotes: bool = False
    watch_native_root: str | None = None
    watch_configuration_entries: list[str] = Field(default_factory=list)
    watch_state: Literal["disabled", "starting", "ready", "stopping", "failed"] = "disabled"
    watch_error: str | None = None


class WorkspaceGitStatusDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repositories: list[WorkspaceGitRepositoryDTO]
    parent: WorkspaceGitParentDTO | None = None
    unsafe_repositories: list[WorkspaceGitUnsafeRepositoryDTO] = Field(default_factory=list)
    status_cursor: str | None = None
    partial: bool = False


class WorkspaceGitMergeDTO(_WorkspaceMetadataDTO):
    base: str | None = None
    current: str
    incoming: str


class WorkspaceGitComparisonDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    path: WorkspaceFileURI
    comparison: WorkspaceGitComparison | Literal["history"]
    original: str | None = None
    modified: str | None = None
    original_repository_path: str | None = None
    original_revision: str | None = None
    modified_revision: str | None = None
    merge: WorkspaceGitMergeDTO | None = None
    commit: str | None = None
    base_commit: str | None = None


class WorkspaceGitSelectionRequest(_WorkspaceMetadataDTO):
    base_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    modified_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: str | None = Field(default=None, max_length=256 * 1024)


class WorkspaceGitSelectionDTO(_WorkspaceMetadataDTO):
    content: str
    revision: str


class WorkspaceGitDiscardUntracked(_WorkspaceMetadataDTO):
    paths: list[str] = Field(max_length=12000, min_length=1)


class WorkspaceGitConflictOption(_WorkspaceMetadataDTO):
    path: str
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["AA", "DD", "AU", "UA", "UD", "DU", "UU"]
    needs_confirmation: bool


class WorkspaceGitConflictChoice(_WorkspaceMetadataDTO):
    path: str
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    delete: bool = False
    confirm_unresolved: bool = False


class WorkspaceGitConflictResolution(_WorkspaceMetadataDTO):
    choices: list[WorkspaceGitConflictChoice] = Field(min_length=1, max_length=12000)


class WorkspaceGitConflictOptions(_WorkspaceMetadataDTO):
    entries: list[WorkspaceGitConflictOption]


class WorkspaceGitCreateWorktree(_WorkspaceMetadataDTO):
    destination: WorkspaceFileURI
    reference: str = Field(pattern=r"^(?:HEAD|refs/(?:heads|remotes|tags)/.+)$", max_length=1024)
    expected_commit: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    new_branch: str | None = Field(default=None, min_length=1, max_length=1024)
    include_files: list[str] = Field(default_factory=list)
    symlink_folders: list[str] = Field(default_factory=list)


class WorkspaceGitWorktree(_WorkspaceMetadataDTO):
    repository_id: str
    name: str
    native_root: str
    root_uri: str
    main: bool
    branch: str | None = None
    commit: str | None = None
    subject: str | None = None


class WorkspaceGitWorktreesDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    worktrees: list[WorkspaceGitWorktree]


class WorkspaceGitSelectedRef(_WorkspaceMetadataDTO):
    id: str = Field(pattern=r"^(?:HEAD|refs/(?:heads|remotes|tags)/.+)$", max_length=1024)
    revision: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


WorkspaceGitCommitMode = Literal["index", "tracked", "all"]


class WorkspaceGitCommitOptions(_WorkspaceMetadataDTO):
    amend: bool = False
    allow_empty: bool = False
    signoff: bool = False
    sign: bool = False
    no_verify: bool = False
    editor_message: bool = False
    require_user_config: bool = True


class WorkspaceGitStashEntry(_WorkspaceMetadataDTO):
    index: int
    revision: str
    parents: list[str]
    description: str
    branch: str | None = None
    timestamp: int


class WorkspaceGitStashesDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    stashes: list[WorkspaceGitStashEntry]
    branch: str | None = None


class WorkspaceGitStashRequest(_WorkspaceMetadataDTO):
    mode: Literal["push", "push_staged", "push_untracked", "apply", "pop", "drop", "clear"]
    index: int | None = Field(default=None, ge=0)
    revision: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    confirmed_revisions: list[Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]] = Field(
        default_factory=list, max_length=12000,
    )

    @model_validator(mode="after")
    def validate_selection(self) -> WorkspaceGitStashRequest:
        selected = self.mode in {"apply", "pop", "drop"}
        if selected != (self.index is not None) or selected != (self.revision is not None):
            raise ValueError("应用、弹出和删除须绑定原储藏条目")
        if (self.mode == "clear") != bool(self.confirmed_revisions):
            raise ValueError("清除所有储藏条目须提交已确认的条目")
        return self


class WorkspaceGitLocalActionRequest(_WorkspaceMetadataDTO):
    action: WorkspaceGitLocalAction
    repository_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    repository_paths: list[str] = Field(default_factory=list, max_length=12000)
    branch: str | None = Field(default=None, max_length=1024)
    message: str | None = Field(default=None, max_length=65536)
    commit_mode: WorkspaceGitCommitMode = "index"
    update: bool = False
    expected_branch: str | None = Field(default=None, max_length=1024)
    selection: WorkspaceGitSelectionRequest | None = None
    expected_head: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})?$")
    discard_untracked: WorkspaceGitDiscardUntracked | None = None
    worktree: WorkspaceGitCreateWorktree | None = None
    worktree_repository_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    ref: WorkspaceGitSelectedRef | None = None
    commit_id: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{4,64}$")
    commit_options: WorkspaceGitCommitOptions | None = None
    detached: bool = False
    pull_before_checkout: bool = False
    tag: str | None = Field(default=None, min_length=1, max_length=1024)
    stash: WorkspaceGitStashRequest | None = None
    conflict_resolution: WorkspaceGitConflictResolution | None = None

    @model_validator(mode="after")
    def validate_action(self) -> WorkspaceGitLocalActionRequest:
        if (self.action == "initialize") != (self.repository_id is None):
            raise ValueError("除初始化外，操作必须绑定原 Git 工作树")
        if self.action in {"initialize", "create_branch", "rename_branch"} and not self.branch:
            raise ValueError("需要明确 Git 分支名")
        if self.commit_options is not None and self.action != "commit":
            raise ValueError("仅提交动作接受提交选项")
        amend = self.commit_options is not None and self.commit_options.amend
        if self.action == "commit" and not amend and not (self.message and self.message.strip()):
            raise ValueError("请输入 Git 提交说明")
        if self.action in {
            "commit", "create_branch", "checkout", "undo_commit", "merge", "merge_abort", "merge_continue",
            "rebase", "rebase_abort", "rebase_continue", "cherry_pick", "cherry_pick_abort",
            "rename_branch", "delete_branch", "force_delete_branch", "stash",
            "inspect_worktree_migration", "migrate_worktree",
        } and self.expected_branch is None:
            raise ValueError("需要发起操作时的分支（分离 HEAD 用空字符串）")
        if (self.action == "undo_commit" or amend) and not self.expected_head:
            raise ValueError("撤销或修正提交必须绑定已确认的 HEAD")
        if self.expected_head is not None and self.action not in {"commit", "undo_commit"}:
            raise ValueError("仅提交与撤销提交接受已确认的 HEAD")
        if self.commit_options and self.commit_options.editor_message and self.expected_head is None:
            raise ValueError("编辑器提交说明必须绑定打开编辑器时的 HEAD")
        if self.action == "stage" and not self.repository_paths:
            raise ValueError("暂存操作没有指定文件")
        if self.action in {"move_file", "remove_file"} and len(self.repository_paths) != (2 if self.action == "move_file" else 1):
            raise ValueError("Git 文件操作需要一个源文件，重命名还需要一个目标名称")
        if self.action == "inspect_conflicts" and not self.repository_paths:
            raise ValueError("未指定要暂存的冲突文件")
        if (self.action == "resolve_conflicts") != (self.conflict_resolution is not None):
            raise ValueError("暂存冲突需要已确认的路径和操作")
        if self.action == "resolve_conflicts" and self.repository_paths:
            raise ValueError("冲突暂存只能操作已确认的条目")
        if self.action == "discard":
            if not self.repository_paths and self.discard_untracked is None:
                raise ValueError("丢弃操作没有指定文件")
            if self.discard_untracked and set(self.repository_paths).intersection(self.discard_untracked.paths):
                raise ValueError("同一路径不能同时按已跟踪和未跟踪文件丢弃")
        elif self.discard_untracked is not None:
            raise ValueError("仅明确丢弃操作可以指定删除未跟踪文件")
        if (self.action in {"stage_selection", "unstage_selection", "verify_revert_selection"}) != (self.selection is not None):
            raise ValueError("选段内容只能用于明确的选段操作")
        if self.selection is not None:
            if len(self.repository_paths) != 1:
                raise ValueError("选段必须绑定原仓库中的一个文件")
            if (self.action != "verify_revert_selection") != (self.selection.content is not None):
                raise ValueError("暂存与取消暂存选段需要指定新 index 正文")
        if (self.action == "create_worktree") != (self.worktree is not None):
            raise ValueError("新建 worktree 必须指定目标与已选引用")
        worktree_actions = {"delete_worktree", "force_delete_worktree", "inspect_worktree_migration", "migrate_worktree"}
        if (self.action in worktree_actions) != (self.worktree_repository_id is not None):
            raise ValueError("删除或迁移 worktree 必须指定所选工作树的身份")
        if self.action in worktree_actions and self.repository_paths:
            raise ValueError("工作树操作不接受文件路径")
        deleting_branch = self.action in {"delete_branch", "force_delete_branch"}
        if self.action in {"merge", "rebase", "delete_tag"} or deleting_branch:
            if self.ref is None:
                raise ValueError("合并、变基和删除分支或标签须绑定已选引用")
        elif self.action not in {"create_branch", "create_tag", "checkout"} and self.ref is not None:
            raise ValueError("该 Git 操作不接受引用")
        if self.ref is not None and self.ref.id == "HEAD" and self.action not in {"create_branch", "create_tag"}:
            raise ValueError("只有创建分支或标签时可直接选择 HEAD")
        if self.detached and self.action != "checkout":
            raise ValueError("只有签出支持分离 HEAD")
        if self.pull_before_checkout and (
            self.action != "checkout" or self.detached or self.ref is None or not self.ref.id.startswith("refs/heads/")
        ):
            raise ValueError("签出前更新只适用于本地分支")
        if self.action == "checkout" and ((self.ref is None) == (self.commit_id is None)
                                          or (self.commit_id is not None and not self.detached)):
            raise ValueError("签出须绑定所选引用；直接签出提交须使用分离 HEAD")
        if deleting_branch and self.ref is not None and not self.ref.id.startswith("refs/heads/"):
            raise ValueError("删除本地分支须选择本地引用")
        if self.action == "rebase" and self.ref is not None and self.ref.id.startswith("refs/tags/"):
            raise ValueError("变基须选择本地或远端分支")
        if self.action == "cherry_pick" and self.commit_id is None:
            raise ValueError("拣选提交须指定 Git 对象 ID")
        if self.action == "create_branch" and self.commit_id is not None and (
            self.ref is not None or len(self.commit_id) not in (40, 64)
        ):
            raise ValueError("从历史创建分支须绑定唯一、完整的提交 ID")
        if self.commit_id is not None and self.action not in {"cherry_pick", "create_branch", "create_tag", "checkout"}:
            raise ValueError("该 Git 操作不接受提交 ID")
        if (self.action == "create_tag") != (self.tag is not None):
            raise ValueError("创建标签须明确其名称")
        if self.action == "create_tag" and (self.ref is None) == (self.commit_id is None):
            raise ValueError("创建标签须指定唯一的目标引用或提交")
        if self.action == "delete_tag" and self.ref is not None and not self.ref.id.startswith("refs/tags/"):
            raise ValueError("删除标签须选择标签引用")
        if (self.action == "stash") != (self.stash is not None):
            raise ValueError("储藏条目参数只能用于储藏操作")
        return self


class WorkspaceGitLocalActionDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str | None = None
    action: WorkspaceGitLocalAction
    outcome: Literal["succeeded", "unknown", "confirmation_required", "conflicts"]
    detail: str | None = None
    selection: WorkspaceGitSelectionDTO | None = None
    created_root_uri: WorkspaceFileURI | None = None
    conflict_options: WorkspaceGitConflictOptions | None = None


class WorkspaceGitBranchesDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    names: list[str]
    current: str | None = None


class WorkspaceGitHeadDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    branch: str | None = None
    commit: str | None = None
    parents: list[str]
    message: str | None = None
    commit_template: str | None = None


class WorkspaceGitHistoryRef(_WorkspaceMetadataDTO):
    id: str
    name: str
    revision: str | None = None
    author: str | None = None
    subject: str | None = None
    timestamp: int | None = None
    tag_object: str | None = None


class WorkspaceGitHistoryRefsDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    head: WorkspaceGitHistoryRef
    upstream: WorkspaceGitHistoryRef | None = None
    base: WorkspaceGitHistoryRef | None = None
    refs: list[WorkspaceGitHistoryRef]


class WorkspaceGitHistoryCommit(_WorkspaceMetadataDTO):
    id: str
    parents: list[str]
    subject: str
    message: str
    author: str
    email: str
    timestamp: int


class WorkspaceGitHistoryPageDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    commits: list[WorkspaceGitHistoryCommit]


class WorkspaceGitTimelineEntry(_WorkspaceMetadataDTO):
    commit: WorkspaceGitHistoryCommit
    committed_at: int
    path: WorkspaceFileURI | None = None
    previous_path: str | None = None
    previous_commit: str | None = None


class WorkspaceGitTimelineDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    entries: list[WorkspaceGitTimelineEntry]
    next_commit: str | None = None
    next_path: WorkspaceFileURI | None = None


class WorkspaceGitBlameRange(_WorkspaceMetadataDTO):
    start: int
    end: int
    commit: str
    author: str
    email: str
    timestamp: int
    subject: str


class WorkspaceGitBlameDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    path: WorkspaceFileURI
    committed: str | None = None
    index: str | None = None
    ranges: list[WorkspaceGitBlameRange]


class WorkspaceGitHistoryChange(_WorkspaceMetadataDTO):
    path: WorkspaceFileURI
    original_repository_path: str | None = None
    kind: str


class WorkspaceGitHistoryChangesDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    commit: str
    base_commit: str | None = None
    changes: list[WorkspaceGitHistoryChange]


class WorkspaceGitHistoryAncestorDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    commit: str | None = None


WorkspaceGitNetworkAction = Literal[
    "fetch", "pull", "push", "publish", "sync", "add_remote", "remove_remote", "delete_remote_branch", "delete_remote_tag",
]
WorkspaceGitNetworkPhase = Literal["fetch", "pull", "push", "clone", "add_remote", "remove_remote"]


class WorkspaceGitNetworkOptionsDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    branch: str | None = None
    upstream_remote: str | None = None
    upstream_ref: str | None = None
    remote_revisions: dict[str, str]


class WorkspaceGitRemoteTagsDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    remote: str
    tags: list[WorkspaceGitSelectedRef]


class WorkspaceGitNetworkRequest(_WorkspaceMetadataDTO):
    action: WorkspaceGitNetworkAction
    repository_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    remote: str | None = Field(default=None, min_length=1, max_length=1024)
    expected_branch: str | None = Field(default=None, max_length=1024)
    expected_upstream_remote: str | None = Field(default=None, max_length=1024)
    expected_upstream_ref: str | None = Field(default=None, max_length=2048)
    force_mode: Literal["force", "lease", "lease_if_includes"] | None = None
    fetch_all: bool = False
    prune: bool = False
    rebase: bool = False
    destination_ref: str | None = Field(default=None, max_length=2048, pattern=r"^refs/heads/.+$")
    tags: Literal["all", "follow"] | None = None
    remote_source: str | None = Field(default=None, min_length=1, max_length=8192)
    expected_remote_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_destination_commit: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    remote_tag: WorkspaceGitSelectedRef | None = None
    fetch_before_pull: bool = False
    pull_tags: bool = False
    auto_stash: bool = False
    replace_conflicting_tags: bool = False
    confirmed_conflicting_tags: list[WorkspaceGitSelectedRef] = Field(default_factory=list)
    skip_rebase_warning: bool = False

    @model_validator(mode="after")
    def validate_network_options(self) -> WorkspaceGitNetworkRequest:
        if self.force_mode is not None and self.action != "push":
            raise ValueError("强制推送模式只用于明确执行的 Push，不用于 Sync 或发布分支")
        if self.action == "fetch":
            if self.fetch_all and self.remote is not None:
                raise ValueError("Fetch 只能选择一个 remote 或全部 remote")
        elif self.remote is None or self.fetch_all or (self.prune and not self.fetch_before_pull):
            raise ValueError("仅 Fetch 可省略 remote 或选择全部，清理已删除引用需要执行 Fetch")
        if self.action not in {"pull", "sync"} and (
            self.rebase or self.fetch_before_pull or self.pull_tags or self.auto_stash or self.skip_rebase_warning
        ):
            raise ValueError("这些 Git 拉取选项仅适用于 Pull 和 Sync")
        if (self.replace_conflicting_tags or self.confirmed_conflicting_tags) and self.action not in {"pull", "sync"}:
            raise ValueError("标签冲突仅在 Pull 或 Sync 时处理")
        if (self.replace_conflicting_tags and self.confirmed_conflicting_tags) or any(
            not tag.id.startswith("refs/tags/") for tag in self.confirmed_conflicting_tags
        ):
            raise ValueError("本次替换仅接受明确确认的 Git 标签")
        deleting = self.action == "delete_remote_branch"
        if self.destination_ref is not None and (
            self.action not in {"fetch", "push", "pull", "delete_remote_branch"}
            or self.tags == "all" or self.action == "fetch" and self.remote in {None, "."}
        ):
            raise ValueError("该 Git 网络操作不接受目标分支")
        if deleting != (self.expected_destination_commit is not None) or (deleting and self.destination_ref is None):
            raise ValueError("删除远端分支须绑定所选分支和原提交")
        if (self.action == "delete_remote_tag") != (self.remote_tag is not None) or (
            self.remote_tag is not None and not self.remote_tag.id.startswith("refs/tags/")
        ):
            raise ValueError("删除远端标签须绑定所选标签和原对象")
        if self.tags is not None and (self.action not in {"push", "sync"} or self.action == "sync" and self.tags != "follow"):
            raise ValueError("仅 Push 支持全部标签，Push 和 Sync 支持附带可达标签")
        if self.tags == "all" and self.force_mode is not None:
            raise ValueError("不支持批量强制推送所有标签")
        if (self.action == "add_remote") != (self.remote_source is not None):
            raise ValueError("只有添加 remote 时可指定 URL")
        if (self.remote not in {None, "."} and self.action != "add_remote") != (self.expected_remote_revision is not None):
            raise ValueError("操作已选 Git remote 须绑定其配置版本")
        if self.action in {"add_remote", "remove_remote", "delete_remote_branch", "delete_remote_tag"} and self.remote == ".":
            raise ValueError("该操作需要具名 Git remote")
        return self


class WorkspaceGitCloneRequest(_WorkspaceMetadataDTO):
    source: str = Field(min_length=1, max_length=8192)
    parent: WorkspaceFileURI
    folder: str = Field(min_length=1, max_length=255)
    recursive: bool = False


class WorkspaceGitNetworkDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str | None = None
    action: WorkspaceGitNetworkAction | Literal["clone"]
    outcome: Literal["succeeded", "failed", "cancelled", "unknown"]
    completed: list[WorkspaceGitNetworkPhase]
    detail: str | None = None
    conflicting_tags: list[WorkspaceGitSelectedRef] = Field(default_factory=list)
    rebase_warning: bool = False
    root_uri: WorkspaceFileURI | None = None


class WorkspaceGitNetworkStartedDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str | None = None
    operation_id: str


class WorkspaceFileReferencesRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=100)


class WorkspaceFileReferencesDTO(BaseModel):
    uris: list[WorkspaceFileURI]


class WorkspaceFileContentDTO(BaseModel):
    root_path: WorkspaceFileURI
    path: WorkspaceFileURI
    name: str
    content: str
    language: str
    size: int
    modified_at: str | None = None
    revision: str


class WorkspaceFileReferenceTargetDTO(BaseModel):
    path: WorkspaceFileURI
    kind: Literal["file", "directory"]
    root_label: str | None = None
    preview: WorkspaceFileContentDTO | None = None
    previewable: bool
    native_reveal: bool


class WorkspaceFileUpdateRequest(BaseModel):
    content: str
    expected_revision: str = Field(
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    )


class WorkspaceFileCreateRequest(BaseModel):
    intent: WorkspaceFileMutationIntentDTO
    name: str = Field(min_length=1, max_length=255)
    kind: Literal["file", "directory"]


class WorkspaceFilePasteRequest(BaseModel):
    intent: WorkspaceFileMutationIntentDTO
    source_paths: list[str] = Field(min_length=1, max_length=100)


class WorkspaceFilePlacement(BaseModel):
    source_path: WorkspaceFileURI
    directory_path: WorkspaceFileURI
    kind: Literal["copy", "move", "delete"]
    name: str = Field(min_length=1, max_length=255)
    expected_source_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class WorkspaceFilePlacementRequest(BaseModel):
    items: list[WorkspaceFilePlacement] = Field(min_length=1, max_length=100)


class WorkspaceFilePlacementResult(BaseModel):
    source_path: WorkspaceFileURI
    source_version: str
    conflict: Literal["file", "directory", "other", "batch"] | None = None
    available_name: str


class WorkspaceFilePlacementPreview(BaseModel):
    items: list[WorkspaceFilePlacementResult]


class WorkspaceFileCopyRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    expected_source_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    intent: WorkspaceFileMutationIntentDTO
    source_path: str = Field(min_length=1, max_length=4096)
    source_scope: WorkspaceFileScope = "workspace"


class WorkspaceFileRelocationRequest(BaseModel):
    expected_source_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    intent: WorkspaceFileMutationIntentDTO
    kind: Literal["delete", "move"]
    source_path: WorkspaceFileURI
    name: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_name(self) -> WorkspaceFileRelocationRequest:
        if (self.name is not None) != (self.kind == "move"):
            raise ValueError("移动和重命名必须提供目标名称；删除不能提供")
        if self.intent.created_by_operation_id is not None:
            raise ValueError("只操作已存在的目录")
        return self


class WorkspaceGitAutoFetch(_WorkspaceMetadataDTO):
    repository_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    mode: Literal["default", "all"]
    period_seconds: float = Field(ge=1, le=86400)
    prune: bool = False


class WorkspaceFileWatchRequest(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=100)
    operation_ids: list[str] = Field(default_factory=list, max_length=100)
    expected_workspace_id: str = ""
    git_status: bool = False
    git_autofetch: list[WorkspaceGitAutoFetch] = Field(default_factory=list, max_length=128)
    git_focused: bool = False

    @field_validator("operation_ids")
    @classmethod
    def validate_operation_ids(cls, values: list[str]) -> list[str]:
        for value in values:
            validate_operation_id(value)
        return values


class WorkspaceFileChangeDTO(BaseModel):
    kind: Literal["create", "edit", "delete"]
    path: WorkspaceFileURI = Field(min_length=1)


class WorkspaceFileChangeBatchDTO(BaseModel):
    changes: list[WorkspaceFileChangeDTO]
    overflow: bool
    directories: list[WorkspaceDirectoryRevisionDTO] = Field(default_factory=list)
    invalidated_roots: list[WorkspaceFileURI] = Field(default_factory=list)
    operation_ids: list[str] = Field(default_factory=list)


class WorkspaceFileRevealDTO(BaseModel):
    path: WorkspaceFileURI


class FileTreeShortcutRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    label: str | None = Field(default=None, min_length=1, max_length=200)


class FileTreeShortcutDTO(BaseModel):
    path: WorkspaceFileURI
    label: str
    source: FileTreeShortcutSource


class SessionFileTreeSettingsDTO(BaseModel):
    session_id: str
    session_shortcuts: list[FileTreeShortcutDTO] = Field(default_factory=list)
