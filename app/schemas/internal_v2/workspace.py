from __future__ import annotations

from typing import Any, Literal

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


WorkspaceGitComparison = Literal["staged", "unstaged", "untracked", "conflict"]


class WorkspaceGitChangeDTO(_WorkspaceMetadataDTO):
    path: WorkspaceFileURI
    staged: str
    unstaged: str
    untracked: bool
    conflicted: bool


class WorkspaceGitStatusDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    root_uri: WorkspaceFileURI
    repository_id: str | None = None
    changes: list[WorkspaceGitChangeDTO]


class WorkspaceGitComparisonDTO(_WorkspaceMetadataDTO):
    workspace_id: str
    repository_id: str
    path: WorkspaceFileURI
    comparison: WorkspaceGitComparison
    original: str | None = None
    modified: str | None = None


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


class WorkspaceFileCopyRequest(BaseModel):
    intent: WorkspaceFileMutationIntentDTO
    source_path: str = Field(min_length=1, max_length=4096)
    source_scope: WorkspaceFileScope = "workspace"


class WorkspaceFileRelocationRequest(BaseModel):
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


class WorkspaceFileWatchRequest(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=100)
    operation_ids: list[str] = Field(default_factory=list, max_length=100)
    expected_workspace_id: str = ""
    git_status: bool = False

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
    workspace_shortcuts: list[FileTreeShortcutDTO] = Field(default_factory=list)
    default_shortcuts: list[FileTreeShortcutDTO] = Field(default_factory=list)
    effective_shortcuts: list[FileTreeShortcutDTO] = Field(default_factory=list)
