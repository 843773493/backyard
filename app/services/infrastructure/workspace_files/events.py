"""从文件 owner 的提交通知与共享 watcher 发布当前目录失效。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

from app.core.resource_uri import file_uri_child
from app.core.shielded_cleanup import run_sync_shielded
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceDirectoryRevisionDTO,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChange,
    WorkspaceFileChangeBatch,
    WorkspaceFileWatchService,
)
from app.services.infrastructure.workspace_files.operations import (
    DirectoryChange,
    WorkspaceFileOperations,
)


async def file_operation_events(
    owner: WorkspaceFileOperations, actor: str, operation_ids: list[str],
) -> AsyncGenerator[WorkspaceFileChangeBatch, None]:
    selected = set(operation_ids)
    async with aclosing(owner.operation_changes.subscribe()) as commits:
        await anext(commits)
        owner.require_ready()
        yield WorkspaceFileChangeBatch(ready=True)
        async for _, changes in commits:
            owner.require_ready()
            if changes is None:
                yield WorkspaceFileChangeBatch(overflow=True)
            elif changed := tuple(operation_id for identity, operation_id in changes
                                  if identity == actor and operation_id in selected):
                yield WorkspaceFileChangeBatch(operation_ids=changed)


def file_watch_roots(watcher: WorkspaceFileWatchService, references: dict[Path, str]) -> tuple[Path, ...]:
    paths: set[str] = set()
    for path in references:
        directory = path
        while not directory.is_dir():
            directory = directory.parent
        paths.add(str(directory))
    return watcher.resolve_watch_roots(paths, include_workspace=False)


async def file_events(
    owner: WorkspaceFileOperations,
    watcher: WorkspaceFileWatchService,
    roots: tuple[Path, ...],
    references: dict[Path, str],
) -> AsyncGenerator[WorkspaceFileChangeBatch, None]:
    def reference(path: Path) -> str | None:
        root = next((root for root in ordered_roots if path.is_relative_to(root)), None)
        if root is None:
            return None
        return file_uri_child(references[root], *path.relative_to(root).parts)

    def committed(changes: tuple[DirectoryChange, ...]) -> WorkspaceFileChangeBatch:
        directories = {}
        aliases = set()
        for key, revision, exists in changes:
            visible = reference(owner.paths.native(key.path, materialize=False))
            if visible == key.path:
                current = directories.get(key)
                if current is None or current.directory_revision < revision:
                    directories[key] = WorkspaceDirectoryRevisionDTO(
                        directory_key=key, directory_revision=revision, exists=exists,
                    )
            elif visible is not None:
                aliases.add(visible)
        return WorkspaceFileChangeBatch(directories=tuple(directories.values()), invalidated_roots=tuple(sorted(aliases)))

    def external(batch: WorkspaceFileChangeBatch) -> WorkspaceFileChangeBatch:
        changes = tuple(
            WorkspaceFileChange(kind=change.kind, path=uri)
            for change in batch.changes
            if (uri := reference(Path(change.path))) is not None and not owner.is_staging_change(Path(change.path))
        )
        invalidated = tuple(dict.fromkeys(
            uri for change in batch.changes if change.kind != "edit"
            for path, uri in references.items() if path != Path(change.path) and path.is_relative_to(change.path)
        ))
        return WorkspaceFileChangeBatch(changes=changes, invalidated_roots=invalidated)

    ordered_roots = sorted(references, key=lambda path: len(path.parts), reverse=True)
    scope = tuple(dict.fromkeys(references.values()))
    async with aclosing(owner.directory_changes.subscribe()) as commits:
        await anext(commits)
        pending_commit = asyncio.create_task(anext(commits))
        first = True
        try:
            while True:
                ready = asyncio.Event()
                async with aclosing(watcher.subscribe_roots(roots, ready=ready)) as filesystem:
                    pending_watch = asyncio.create_task(anext(filesystem))
                    pending_ready = asyncio.create_task(ready.wait())
                    try:
                        await asyncio.wait({pending_watch, pending_ready}, return_when=asyncio.FIRST_COMPLETED)
                        if pending_watch.done() and (batch := pending_watch.result()).error is not None:
                            replacement = await run_sync_shielded(file_watch_roots, watcher, references)
                            if replacement == roots:
                                yield batch
                                return
                            roots = replacement
                            continue
                        replacement = await run_sync_shielded(file_watch_roots, watcher, references)
                        if replacement != roots:
                            roots = replacement
                            continue
                        yield WorkspaceFileChangeBatch(ready=first, invalidated_roots=scope)
                        first = False
                        while True:
                            done, _ = await asyncio.wait({pending_watch, pending_commit}, return_when=asyncio.FIRST_COMPLETED)
                            if pending_commit in done:
                                owner.require_ready()
                                _, changes = pending_commit.result()
                                pending_commit = asyncio.create_task(anext(commits))
                                batch = (WorkspaceFileChangeBatch(overflow=True, invalidated_roots=scope)
                                         if changes is None else await run_sync_shielded(committed, changes))
                                if batch.directories or batch.invalidated_roots or batch.overflow:
                                    yield batch
                            if pending_watch in done:
                                batch = pending_watch.result()
                                if batch.error is None:
                                    pending_watch = asyncio.create_task(anext(filesystem))
                                projected = await run_sync_shielded(external, batch) if batch.changes else batch
                                if projected.changes or projected.invalidated_roots or batch.overflow:
                                    yield projected if not batch.overflow else WorkspaceFileChangeBatch(
                                        overflow=True, invalidated_roots=scope,
                                    )
                                if batch.error or batch.overflow or projected.invalidated_roots or any(
                                    change.kind != "edit" and Path(change.path) in (*roots, *references)
                                    for change in batch.changes
                                ):
                                    replacement = await run_sync_shielded(file_watch_roots, watcher, references)
                                    if replacement != roots:
                                        roots = replacement
                                        break
                                    if batch.error:
                                        yield batch
                                        return
                    finally:
                        for task in (pending_watch, pending_ready):
                            task.cancel()
                        await asyncio.gather(pending_watch, pending_ready, return_exceptions=True)
        except StopAsyncIteration:
            return
        finally:
            pending_commit.cancel()
            await asyncio.gather(pending_commit, return_exceptions=True)
