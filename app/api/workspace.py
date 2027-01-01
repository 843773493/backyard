from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import aclosing
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import ValidationError

from app.api.deps import (
    get_file_tree_shortcut_store,
    get_workspace_file_watch_service,
    get_workspace_service,
    verify_local_token,
)
from app.api.errors import forbidden_http_error, state_conflict_http_error
from app.api.workspace_file_response import (
    WorkspaceFileResponse,
    file_operation_http_error,
)
from app.core.exceptions import ForbiddenError
from app.core.execution_identity import get_current_navigation_actor
from app.core.failures import failure_detail, file_access_error_detail, report_failure
from app.core.shielded_cleanup import run_sync_shielded
from app.protocol.codecs.workspace_events import (
    file_change_batch_to_json,
    file_change_batch_to_proto,
    sse_error_to_json,
    sse_error_to_proto,
)
from app.protocol.event_stream import (
    EVENT_HEARTBEAT_INTERVAL_SECONDS,
    EVENT_NO_CACHE_HEADERS,
    encode_event,
    stream_events_with_heartbeat,
)
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.internal_v2.sse import SseErrorDTO, event_responses
from app.schemas.internal_v2.workspace import (
    FileTreeShortcutDTO,
    FileTreeShortcutRequest,
    WorkspaceContextDTO,
    WorkspaceDTO,
    WorkspaceFileChangeBatchDTO,
    WorkspaceFileContentDTO,
    WorkspaceFileCopyRequest,
    WorkspaceFileCreateRequest,
    WorkspaceFilePasteRequest,
    WorkspaceFilePlacementPreview,
    WorkspaceFilePlacementRequest,
    WorkspaceFileReferencesDTO,
    WorkspaceFileReferencesRequest,
    WorkspaceFileReferenceTargetDTO,
    WorkspaceFileRelocationRequest,
    WorkspaceFileRevealDTO,
    WorkspaceFileRootsDTO,
    WorkspaceFileScope,
    WorkspaceFileUpdateRequest,
    WorkspaceFileWatchRequest,
    WorkspaceGitBlameDTO,
    WorkspaceGitBranchesDTO,
    WorkspaceGitCloneRequest,
    WorkspaceGitCommitMode,
    WorkspaceGitComparison,
    WorkspaceGitComparisonDTO,
    WorkspaceGitHeadDTO,
    WorkspaceGitHistoryAncestorDTO,
    WorkspaceGitHistoryChangesDTO,
    WorkspaceGitHistoryPageDTO,
    WorkspaceGitHistoryRefsDTO,
    WorkspaceGitLocalActionDTO,
    WorkspaceGitLocalActionRequest,
    WorkspaceGitNetworkDTO,
    WorkspaceGitNetworkOptionsDTO,
    WorkspaceGitNetworkRequest,
    WorkspaceGitNetworkStartedDTO,
    WorkspaceGitRemoteTagsDTO,
    WorkspaceGitStashesDTO,
    WorkspaceGitStatusDTO,
    WorkspaceGitTimelineDTO,
    WorkspaceGitWorktreesDTO,
    WorkspaceIndexRebuildDTO,
    WorkspaceIndexStatusDTO,
)
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryRevisionDTO,
    WorkspaceFileListDTO,
    WorkspaceFileOperationReceiptDTO,
    WorkspaceFileOperationStatusDTO,
    WorkspaceFileURI,
)
from app.services.business.session_navigation.operations_service import (
    local_navigation_scope,
)
from app.services.infrastructure.file_tree_shortcut_store import FileTreeShortcutStore
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.events import (
    file_events,
    file_operation_events,
    file_watch_roots,
)
from app.services.infrastructure.workspace_files.git_changes import (
    GitCommandFailed,
    GitCommandOutcomeUnknown,
    GitComparisonChanged,
    GitComparisonUnavailable,
)
from app.services.infrastructure.workspace_files.git_history import GitRefSort
from app.services.infrastructure.workspace_files.store import (
    WorkspaceFileOperationConflictError,
)
from app.services.infrastructure.workspace_service import (
    WorkspaceFileConflictError,
    WorkspaceService,
)

router = APIRouter(prefix="/workspace", tags=["workspace"])


@router.get("/git/status", response_model=APIResponse[WorkspaceGitStatusDTO])
@http_operation("workspace", "read")
async def get_workspace_git_status(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    refresh: bool = False,
    parent_repository_id: Annotated[str | None, Query(pattern=r"^[0-9a-f]{64}$")] = None,
    scan_depth: Annotated[int, Query(ge=-1)] = 1,
    ignored_folder: Annotated[list[str] | None, Query(max_length=128)] = None,
    scan_path: Annotated[list[str] | None, Query(max_length=128)] = None,
    submodule_limit: Annotated[int, Query(ge=0)] = 10,
    worktree_limit: Annotated[int, Query(ge=0)] = 0,
    ignored_repository: Annotated[list[str] | None, Query(max_length=128)] = None,
    ignore_submodules: bool = False,
    similarity_threshold: Annotated[int, Query(ge=0, le=100)] = 50,
    status_limit: Annotated[int, Query(ge=0)] = 10000,
    since: Annotated[str | None, Query(pattern=r"^[0-9a-f]{32}:[0-9]{1,20}$")] = None,
    closed_repository_id: Annotated[list[Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")]] | None, Query(max_length=128)] = None,
):
    try:
        data = await workspace_service.git.status(refresh=refresh, parent_repository_id=parent_repository_id,
            scan_depth=scan_depth, ignored_folders=tuple(ignored_folder or ()), scan_paths=tuple(scan_path or ()),
            submodule_limit=submodule_limit, worktree_limit=worktree_limit,
            closed_repository_ids=frozenset(closed_repository_id or ()), ignored_repositories=tuple(ignored_repository or ()),
            ignore_submodules=ignore_submodules, similarity_threshold=similarity_threshold, status_limit=status_limit,
            since=since)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/comparison", response_model=APIResponse[WorkspaceGitComparisonDTO])
@http_operation("workspace", "read")
async def get_workspace_git_comparison(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    path: Annotated[str, Query(max_length=8192)],
    comparison: WorkspaceGitComparison,
    original_repository_path: Annotated[str | None, Query(max_length=8192)] = None,
    original_only: bool = False,
    repository_root: Annotated[str | None, Query(max_length=8192)] = None,
    similarity_threshold: Annotated[int, Query(ge=0, le=100)] = 50,
):
    try:
        result = await workspace_service.git.compare(
            repository_id, path, comparison, original_repository_path,
            original_only=original_only, repository_root=repository_root, similarity_threshold=similarity_threshold,
        )
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/git/merge-preview", response_model=APIResponse[str])
@http_operation("workspace", "read")
async def get_workspace_git_merge_preview(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    path: Annotated[str, Query(max_length=8192)],
    repository_root: Annotated[WorkspaceFileURI, Query(max_length=8192)],
    diff3: bool = False,
):
    try:
        result = await workspace_service.git.merge_preview(repository_id, path, repository_root, diff3=diff3)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/git/branches", response_model=APIResponse[WorkspaceGitBranchesDTO])
@http_operation("workspace", "read")
async def list_workspace_git_branches(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
):
    try:
        data = await workspace_service.git.branches(repository_id)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.post("/git/local-action", response_model=APIResponse[WorkspaceGitLocalActionDTO])
@http_operation("workspace", "write")
async def workspace_git_local_action(
    payload: WorkspaceGitLocalActionRequest,
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        data = await workspace_service.git.local_action(payload)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except (GitCommandFailed, GitComparisonUnavailable, ValueError) as error:
        raise HTTPException(422, detail=str(error)) from error
    except (OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/head", response_model=APIResponse[WorkspaceGitHeadDTO])
@http_operation("workspace", "read")
async def get_workspace_git_head(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    include_template: bool = False,
):
    try:
        data = await workspace_service.git.head(repository_id, include_template=include_template)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except (GitCommandFailed, GitComparisonUnavailable) as error:
        raise HTTPException(422, detail=str(error)) from error
    except (OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/commit-patch", response_model=APIResponse[str])
@http_operation("workspace", "read")
async def get_workspace_git_commit_patch(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    mode: WorkspaceGitCommitMode,
    expected_head: Annotated[str, Query(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})?$")],
    amend: bool = False,
):
    try:
        patch = await workspace_service.git.commit_patch(repository_id, mode, expected_head=expected_head, amend=amend)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    except (OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=patch, request_id=request_id)


@router.post("/git/trust-repository", response_model=APIResponse[bool])
@http_operation("workspace", "write")
async def trust_workspace_git_repository(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    repository_root: Annotated[WorkspaceFileURI, Query(max_length=8192)],
):
    try:
        await workspace_service.git.trust_repository(repository_id, repository_root)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitCommandFailed as error:
        raise HTTPException(422, detail=str(error)) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=True, request_id=request_id)


@router.get("/git/stashes", response_model=APIResponse[WorkspaceGitStashesDTO])
@http_operation("workspace", "read")
async def get_workspace_git_stashes(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
):
    try:
        data = await workspace_service.git.stashes(repository_id)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/worktrees", response_model=APIResponse[WorkspaceGitWorktreesDTO])
@http_operation("workspace", "read")
async def get_workspace_git_worktrees(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
):
    try:
        data = await workspace_service.git.worktrees(repository_id)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitCommandFailed as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/refs", response_model=APIResponse[WorkspaceGitHistoryRefsDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_refs(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    details: bool = False,
    sort: GitRefSort = "alphabetically",
    include_branch_base: bool = False,
):
    try:
        data = await workspace_service.git.history_refs(repository_id, details=details, sort=sort,
                                                       include_branch_base=include_branch_base)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/commits", response_model=APIResponse[WorkspaceGitHistoryPageDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_commits(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    revision: Annotated[list[str] | None, Query(max_length=128)] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
    search: Annotated[str, Query(max_length=512)] = "",
    exact: Annotated[str | None, Query(max_length=64)] = None,
):
    try:
        data = await workspace_service.git.history_page(repository_id, revisions=tuple(revision or ()),
                                                         skip=skip, limit=limit, search=search, exact=exact)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/timeline", response_model=APIResponse[WorkspaceGitTimelineDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_timeline(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    repository_root: Annotated[str, Query(max_length=8192)],
    path: Annotated[str | None, Query(max_length=8192)] = None,
    cursor: Annotated[str | None, Query(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] = None,
    cursor_path: Annotated[str | None, Query(max_length=8192)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    skip: Annotated[int, Query(ge=0)] = 0,
):
    try:
        data = await workspace_service.git.history_timeline(repository_id, repository_root=repository_root, path=path,
            cursor=cursor, cursor_path=cursor_path, limit=limit, skip=skip)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except (GitCommandFailed, ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/blame", response_model=APIResponse[WorkspaceGitBlameDTO])
@http_operation("workspace", "read")
async def get_workspace_git_blame(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    repository_root: Annotated[str, Query(max_length=8192)],
    path: Annotated[str, Query(max_length=8192)],
    commit: Annotated[str | None, Query(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")] = None,
    ignore_whitespace: bool = False,
):
    try:
        data = await workspace_service.git.file_blame(repository_id, path, repository_root, commit,
            ignore_whitespace=ignore_whitespace)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/changes", response_model=APIResponse[WorkspaceGitHistoryChangesDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_changes(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    commit: Annotated[str, Query(max_length=64)],
    base_commit: Annotated[str | None, Query(max_length=64)] = None,
    similarity_threshold: Annotated[int, Query(ge=0, le=100)] = 50,
):
    try:
        data = await workspace_service.git.history_changes(repository_id, commit, base_commit, similarity_threshold=similarity_threshold)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/ancestor", response_model=APIResponse[WorkspaceGitHistoryAncestorDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_ancestor(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    left: Annotated[str, Query(max_length=64)],
    right: Annotated[str, Query(max_length=64)],
):
    try:
        data = await workspace_service.git.history_ancestor(repository_id, left, right)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/history/file", response_model=APIResponse[WorkspaceGitComparisonDTO])
@http_operation("workspace", "read")
async def get_workspace_git_history_file(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    path: Annotated[str, Query(max_length=8192)],
    repository_root: Annotated[str, Query(max_length=8192)],
    commit: Annotated[str, Query(max_length=64)],
    base_commit: Annotated[str | None, Query(max_length=64)] = None,
    original_repository_path: Annotated[str | None, Query(max_length=8192)] = None,
):
    try:
        data = await workspace_service.git.history_file(repository_id, path, repository_root=repository_root,
            commit=commit, base_commit=base_commit, original_repository_path=original_repository_path)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitComparisonUnavailable as error:
        raise HTTPException(422, detail=str(error)) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/network-options", response_model=APIResponse[WorkspaceGitNetworkOptionsDTO])
@http_operation("workspace", "read")
async def workspace_git_network_options(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
):
    try:
        data = await workspace_service.git.network_options(repository_id)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/remote-tags", response_model=APIResponse[WorkspaceGitRemoteTagsDTO])
@http_operation("workspace", "read")
async def workspace_git_remote_tags(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    repository_id: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    remote: Annotated[str, Query(min_length=1, max_length=1024)],
    remote_revision: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
):
    try:
        data = await workspace_service.git.remote_tags(repository_id, remote, remote_revision)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except GitCommandOutcomeUnknown as error:
        raise HTTPException(504, detail=str(error)) from error
    except GitCommandFailed as error:
        raise HTTPException(502, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.post("/git/network-action", status_code=202, response_model=APIResponse[WorkspaceGitNetworkStartedDTO])
@http_operation("workspace", "write")
async def workspace_git_network_action(
    payload: WorkspaceGitNetworkRequest,
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        data = workspace_service.git.start_network_action(payload)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.post("/git/clone", status_code=202, response_model=APIResponse[WorkspaceGitNetworkStartedDTO])
@http_operation("workspace", "write")
async def clone_workspace_git_repository(
    payload: WorkspaceGitCloneRequest,
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    try:
        data = workspace_service.git.start_clone(payload)
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/git/network-action/{operation_id}", response_model=APIResponse[WorkspaceGitNetworkDTO])
@http_operation("workspace", "read")
async def workspace_git_network_result(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    operation_id: str,
):
    return await _workspace_git_network_response(
        workspace_service.git.wait_for_network_result(operation_id), request_id,
    )


@router.post("/git/network-action/{operation_id}/cancel", response_model=APIResponse[WorkspaceGitNetworkDTO])
@http_operation("workspace", "write")
async def cancel_workspace_git_network_action(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
    operation_id: str,
):
    return await _workspace_git_network_response(
        workspace_service.git.cancel_network_and_wait(operation_id), request_id,
    )


async def _workspace_git_network_response(
    result: Awaitable[WorkspaceGitNetworkDTO], request_id: str,
) -> APIResponse[WorkspaceGitNetworkDTO]:
    try:
        data = await result
    except KeyError as error:
        raise HTTPException(404, detail="没有该 Git 网络操作的结算信息，请核对仓库，不自动重试") from error
    except GitComparisonChanged as error:
        raise HTTPException(409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error
    return APIResponse(data=data, request_id=request_id)


@router.get("/files/roots", response_model=APIResponse[WorkspaceFileRootsDTO])
@http_operation("workspace", "read")
async def get_workspace_file_roots(
    _: Annotated[str, Depends(verify_local_token)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    request_id: Annotated[str, Depends(get_request_id)],
):
    return APIResponse(data=await workspace_service.file_roots(), request_id=request_id)


@router.get("/files/display-path", response_model=APIResponse[str], summary="复制目标主机上的文件路径")
@http_operation("workspace", "read")
async def get_workspace_file_display_path(
    uri: Annotated[str, Query(min_length=1, max_length=8192, pattern=r"^backyard://")],
    relative: bool,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        path = await workspace_service.file_display_path(uri, relative=relative)
        return APIResponse(data=path, request_id=request_id)
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error


@router.post("/files/references", response_model=APIResponse[WorkspaceFileReferencesDTO])
@http_operation("workspace", "read", reread=True)
async def resolve_workspace_file_references(
    payload: WorkspaceFileReferencesRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        return APIResponse(data=await workspace_service.file_references(payload.paths), request_id=request_id)
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error


@router.get("/files/reference-target", response_model=APIResponse[WorkspaceFileReferenceTargetDTO])
@http_operation("workspace", "read")
async def get_workspace_file_reference_target(
    path: Annotated[str, Query(min_length=1, max_length=8192)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    preview_text: bool = True,
):
    try:
        result = await workspace_service.file_reference_target(path, preview_text=preview_text)
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/events",
    response_class=StreamingResponse,
    summary="订阅工作区和快捷路径文件变更",
    responses=event_responses(
        "文件变更事件流",
        {
            "ready": WorkspaceFileChangeBatchDTO,
            "changes": WorkspaceFileChangeBatchDTO,
            "error": SseErrorDTO,
        },
    ),
)
@http_operation("workspace", "subscribe")
async def stream_workspace_file_events(
    payload: WorkspaceFileWatchRequest,
    _: str = Depends(verify_local_token),
    watch_service: WorkspaceFileWatchService = Depends(
        get_workspace_file_watch_service
    ),
    *,
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        source = await asyncio.to_thread(open_workspace_file_events, payload, watch_service, workspace_service)
    except (OSError, RuntimeError) as error:
        detail = report_failure(error, detail=failure_detail(error, stage="workspace-files-open", label="文件订阅失败"))
        raise HTTPException(500, detail=detail) from error
    return StreamingResponse(
        source,
        media_type="application/x-ndjson",
        headers=EVENT_NO_CACHE_HEADERS,
    )


def open_workspace_file_events(
    payload: WorkspaceFileWatchRequest,
    watch_service: WorkspaceFileWatchService,
    workspace_service: WorkspaceService,
) -> AsyncIterator[str]:
    if payload.git_autofetch:
        if payload.paths or payload.operation_ids or payload.git_status or payload.expected_workspace_id != workspace_service.workspace_id:
            raise HTTPException(409, "Git Auto Fetch 必须独立指定固定工作区")
        source = workspace_service.git.autofetch_events(payload.git_autofetch, focused=payload.git_focused)
    elif payload.git_status:
        if payload.paths or payload.operation_ids or payload.expected_workspace_id != workspace_service.workspace_id:
            raise HTTPException(409, "Git 观察必须独立指定固定工作区")
        source = workspace_service.git.events()
    elif payload.operation_ids:
        if payload.paths or payload.expected_workspace_id != workspace_service.workspace_id:
            raise HTTPException(409, "文件操作观察必须指定原工作区及操作 ID")
        source = file_operation_events(
            workspace_service.file_operations, _file_operation_actor(workspace_service),
            payload.operation_ids,
        )
    else:
        source = _directory_event_source(payload.paths, watch_service, workspace_service)
    return _encode_file_event_source(source)


def _file_operation_actor(workspace_service: WorkspaceService) -> str:
    return get_current_navigation_actor() or local_navigation_scope(workspace_service.workspace_id).actor


def _directory_event_source(
    paths: list[str], watch_service: WorkspaceFileWatchService, workspace_service: WorkspaceService,
) -> AsyncIterator[WorkspaceFileChangeBatch]:
    try:
        references = dict(workspace_service.file_paths.resolve(value, allow_empty=True, materialize=False)
                          for value in paths or [""])
        roots = file_watch_roots(watch_service, references)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except (NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return file_events(workspace_service.file_operations, watch_service, roots, references)


def _encode_file_event_source(source: AsyncIterator[WorkspaceFileChangeBatch]) -> AsyncIterator[str]:
    def encode_changes(batch: WorkspaceFileChangeBatch) -> str:
        data = file_change_batch_to_json(
            file_change_batch_to_proto(
                {
                    "overflow": batch.overflow,
                    "directories": [item.model_dump() for item in batch.directories],
                    "invalidated_roots": list(batch.invalidated_roots),
                    "operation_ids": list(batch.operation_ids),
                    "changes": [
                        {"kind": change.kind, "path": change.path}
                        for change in batch.changes
                    ],
                }
            )
        )
        return encode_event("ready" if batch.ready else "changes", data)

    async def generate():
        try:
            async with aclosing(
                stream_events_with_heartbeat(
                    source,
                    heartbeat_interval_seconds=EVENT_HEARTBEAT_INTERVAL_SECONDS,
                    close_source_on_exit=True,
                )
            ) as stream:
                async for batch in stream:
                    if isinstance(batch, str):
                        yield batch
                        continue
                    if batch.error is not None:
                        data = sse_error_to_json(sse_error_to_proto(batch.error))
                        yield encode_event("error", data)
                        return
                    yield await run_sync_shielded(encode_changes, batch)
        except (OSError, RuntimeError) as error:
            message = report_failure(error, detail=failure_detail(error, stage="workspace-files-stream", label="文件订阅失败"))
            data = sse_error_to_json(sse_error_to_proto(message))
            yield encode_event("error", data)

    return generate()


@router.get("", response_model=APIResponse[WorkspaceDTO], summary="获取当前工作区信息")
@http_operation("workspace", "read")
async def get_workspace(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/context",
    response_model=APIResponse[WorkspaceContextDTO],
    summary="获取工作区上下文",
)
@http_operation("workspace", "read")
async def get_workspace_context(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get_context()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/index",
    response_model=APIResponse[WorkspaceIndexStatusDTO],
    summary="获取工作区索引状态",
)
@http_operation("workspace", "read")
async def get_workspace_index(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.get_index_status()
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/index/rebuild",
    response_model=APIResponse[WorkspaceIndexRebuildDTO],
    summary="重建工作区索引",
)
@http_operation("workspace", "write")
async def rebuild_workspace_index(
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    result = await workspace_service.rebuild_index()
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/files",
    response_model=APIResponse[WorkspaceFileListDTO],
    summary="获取工作区文件树目录",
)
@http_operation("workspace", "read")
async def list_workspace_files(
    path: str = Query(default="", description="相对工作区根目录的目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    limit: int | None = Query(
        default=None,
        ge=1,
        le=1000,
        description="单个目录最多返回的子项数量",
    ),
    cursor: str | None = Query(
        default=None,
        min_length=1,
        max_length=2048,
        description="继续读取同一目录下一页的游标",
    ),
    complete: bool = Query(default=False, description="完整读取单层目录；不能与 limit 或 cursor 同时使用"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.list_files(
            path=path,
            scope=scope,
            limit=limit,
            cursor=cursor,
            complete=complete,
        )
    except WorkspaceFileOperationConflictError as error:
        raise state_conflict_http_error(error) from error
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except (NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/files/directory-revision", response_model=APIResponse[WorkspaceDirectoryRevisionDTO])
@http_operation("workspace", "read")
async def get_workspace_directory_revision(
    path: str, scope: WorkspaceFileScope,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        result = await workspace_service.file_directory_revision(path, scope)
    except WorkspaceFileOperationConflictError as error:
        raise state_conflict_http_error(error) from error
    except (ValueError, OSError, ForbiddenError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get(
    "/files/content",
    response_model=APIResponse[WorkspaceFileContentDTO],
    summary="获取工作区文件预览内容",
)
@http_operation("workspace", "read")
async def get_workspace_file_content(
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.get_file_content(path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.head(
    "/files/raw",
    response_class=FileResponse,
    summary="读取工作区原始文件响应头，不传输正文",
)
@router.get(
    "/files/raw",
    response_class=FileResponse,
    summary="获取工作区原始文件",
    description="完整 GET 允许私有缓存但每次复用前校验 ETag；未修改返回空正文304。Range及失败响应禁止缓存。",
    responses={304: {"description": "当前授权及目标校验通过，stat弱ETag未变，无响应正文"}},
)
@http_operation("workspace", "read")
async def get_workspace_raw_file(
    request: Request,
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        if request.method == "HEAD" and scope == "workspace":
            length = await asyncio.to_thread(workspace_service.file_paths.released_preview_length, path)
            if length is not None:
                return Response(media_type="image/webp", headers={
                    "Content-Length": str(length), "Content-Disposition": 'inline; filename="512.webp"',
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                })
        download = await asyncio.to_thread(workspace_service.prepare_file_download,
            path=path,
            scope=scope,
            archive_directory=False,
        )
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return WorkspaceFileResponse(download, disposition="inline", preview_owner=workspace_service.workspace_id)


@router.get(
    "/files/download",
    response_class=FileResponse,
    summary="下载工作区文件或目录",
)
@http_operation("workspace", "read")
async def download_workspace_file_entry(
    path: str = Query(description="需要下载的文件或目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    check_only: bool = Query(default=False, include_in_schema=False),
    _: str = Depends(verify_local_token),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        if check_only:
            await asyncio.to_thread(workspace_service.check_file_download, path=path, scope=scope)
            return Response(status_code=204)
        download = await asyncio.to_thread(workspace_service.prepare_file_download, path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return WorkspaceFileResponse(download, disposition="attachment")


@router.put(
    "/files/content",
    response_model=APIResponse[WorkspaceFileContentDTO],
    summary="保存工作区文本文件",
)
@http_operation("workspace", "write")
async def update_workspace_file_content(
    payload: WorkspaceFileUpdateRequest,
    path: str = Query(description="相对工作区根目录或绝对文件系统文件路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.update_file_content(
            path=path,
            content=payload.content,
            expected_revision=payload.expected_revision,
            scope=scope,
        )
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except WorkspaceFileConflictError as error:
        raise state_conflict_http_error(error) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except (IsADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/entries",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="在目录中创建文件或文件夹",
)
@http_operation("workspace", "write")
async def create_workspace_file_entry(
    payload: WorkspaceFileCreateRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.create_file_entry(
            directory_path=path,
            scope=scope,
            name=payload.name,
            kind=payload.kind,
            intent=payload.intent,
            actor=_file_operation_actor(workspace_service),
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/paste",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="把剪贴板路径对应的文件或目录复制到目标目录",
)
@http_operation("workspace", "write")
async def paste_workspace_file_entries(
    payload: WorkspaceFilePasteRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.paste_file_entries(
            directory_path=path,
            scope=scope,
            source_paths=payload.source_paths,
            intent=payload.intent,
            actor=_file_operation_actor(workspace_service),
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/copy",
    response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
    status_code=202,
    summary="在工作区主机内复制文件或目录",
)
@http_operation("workspace", "write")
async def copy_workspace_file_entry(
    payload: WorkspaceFileCopyRequest,
    path: str = Query(default="", description="目标目录路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await workspace_service.copy_file_entry(
            directory_path=path,
            scope=scope,
            source_path=payload.source_path,
            source_scope=payload.source_scope, name=payload.name, expected_source_version=payload.expected_source_version,
            intent=payload.intent,
            actor=_file_operation_actor(workspace_service),
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.post("/files/placements/preview", response_model=APIResponse[WorkspaceFilePlacementPreview],
             summary="核对来源版本、目标目录和批内重名")
@http_operation("workspace", "read")
async def preview_file_placement(
    payload: WorkspaceFilePlacementRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    try:
        result = await run_sync_shielded(workspace_service.file_operations.preview_placement, payload.items)
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=WorkspaceFilePlacementPreview(items=result), request_id=request_id)


@router.post("/files/relocations", response_model=APIResponse[WorkspaceFileOperationReceiptDTO],
             status_code=202, summary="移动、重命名或删除普通文件条目")
@http_operation("workspace", "write")
async def relocate_workspace_file_entry(
    payload: WorkspaceFileRelocationRequest,
    path: Annotated[WorkspaceFileURI, Query()],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
    scope: WorkspaceFileScope = "workspace",
):
    try:
        result = await workspace_service.file_operations.enqueue(
            kind=payload.kind, directory_path=path, scope=scope, intent=payload.intent,
            actor=_file_operation_actor(workspace_service), data=payload.model_dump(exclude={"intent", "kind"}, exclude_unset=True) | {"name": payload.name},
        )
    except (ForbiddenError, OSError, ValueError, WorkspaceFileOperationConflictError) as error:
        raise file_operation_http_error(error) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/files/operations", response_model=APIResponse[WorkspaceFileOperationStatusDTO], summary="查询原文件操作的持久受理和逐项效果")
@http_operation("workspace", "receipt")
async def get_workspace_file_operations(
    operation_id: Annotated[list[str], Query(min_length=1, max_length=100)],
    expected_workspace_id: Annotated[str, Query(min_length=1)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    workspace_service: Annotated[WorkspaceService, Depends(get_workspace_service)],
):
    if expected_workspace_id != workspace_service.workspace_id:
        raise HTTPException(status_code=409, detail="原文件 operation 的工作区 owner 与当前 route 不一致，禁止改投")
    try:
        result = workspace_service.file_operations.status(operation_id, actor=_file_operation_actor(workspace_service))
    except ValidationError:
        raise
    except KeyError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=report_failure(error, detail=file_access_error_detail(error))) from error
    return APIResponse(data=result, request_id=request_id)


@router.get("/files/shortcuts", response_model=APIResponse[list[FileTreeShortcutDTO]])
@http_operation("workspace", "read")
async def list_workspace_file_shortcuts(
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    result = await asyncio.to_thread(shortcut_store.read_workspace_shortcuts)
    return APIResponse(data=result, request_id=request_id)


@router.post("/files/shortcuts", response_model=APIResponse[list[FileTreeShortcutDTO]])
@http_operation("workspace", "write")
async def add_workspace_file_shortcut(
    payload: FileTreeShortcutRequest,
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    try:
        result = await asyncio.to_thread(shortcut_store.add_workspace_shortcut, path=payload.path, label=payload.label)
    except (FileNotFoundError, NotADirectoryError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.delete("/files/shortcuts", response_model=APIResponse[list[FileTreeShortcutDTO]])
@http_operation("workspace", "write")
async def remove_workspace_file_shortcut(
    path: Annotated[str, Query(min_length=1, max_length=4096)],
    _: Annotated[str, Depends(verify_local_token)],
    request_id: Annotated[str, Depends(get_request_id)],
    shortcut_store: Annotated[FileTreeShortcutStore, Depends(get_file_tree_shortcut_store)],
):
    try:
        result = await asyncio.to_thread(shortcut_store.remove_workspace_shortcut, path=path)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return APIResponse(data=result, request_id=request_id)


@router.post(
    "/files/reveal",
    response_model=APIResponse[WorkspaceFileRevealDTO],
    summary="在工作区主机的系统文件管理器中显示路径",
)
@http_operation("workspace", "write")
async def reveal_workspace_file_entry(
    path: str = Query(default="", description="需要显示的路径"),
    scope: WorkspaceFileScope = Query(default="workspace"),
    _: str = Depends(verify_local_token),
    request_id: str = Depends(get_request_id),
    workspace_service: WorkspaceService = Depends(get_workspace_service),
):
    try:
        result = await asyncio.to_thread(workspace_service.reveal_file_entry, path=path, scope=scope)
    except ValidationError:
        raise
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=file_access_error_detail(error)) from error
    except PermissionError as error:
        raise HTTPException(status_code=403, detail=file_access_error_detail(error)) from error
    except ForbiddenError as error:
        raise forbidden_http_error(error) from error
    except ValueError as error:
        # 路径形态非法来自查询参数，属于客户端输入错误。
        raise HTTPException(status_code=400, detail=file_access_error_detail(error)) from error
    except (RuntimeError, OSError) as error:
        # 缺少系统文件管理器或 Popen 失败属于本机环境故障。
        raise HTTPException(status_code=500, detail=file_access_error_detail(error)) from error
    return APIResponse(
        data=WorkspaceFileRevealDTO(path=str(result)),
        request_id=request_id,
    )
