from __future__ import annotations

import asyncio
from unittest.mock import Mock
from uuid import uuid4

from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.workspace_file_operations import (
    WorkspaceFileMutationIntentDTO,
)
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChange,
    WorkspaceFileChangeBatch,
)
from app.services.infrastructure.workspace_files.events import file_events
from app.services.infrastructure.workspace_service import WorkspaceService


async def test_operation_staging_watch_events_are_hidden_after_cleanup(
    empty_workspace_scope,
):
    _, workspace = empty_workspace_scope
    target = workspace / "target"
    target.mkdir(parents=True)
    config = Mock(spec=ConfigService)
    config.get_workspace_file_default_limit.return_value = 500
    service = WorkspaceService(config_service=config, workspace_root=workspace)
    await service.start()
    owner = service.file_operations
    try:
        listing = await service.list_files(path="target")
        intent = WorkspaceFileMutationIntentDTO(
            client_operation_id="op_" + uuid4().hex,
            client_sequence=1,
            directory_key=listing.directory_key,
            expected_directory_revision=listing.directory_revision,
        )
        accepted = await owner.enqueue(
            kind="create",
            directory_path="target",
            scope="workspace",
            intent=intent,
            actor="local",
            data={"name": "created.txt", "kind": "file"},
        )
        for _ in range(300):
            receipt = owner.status([accepted.operation_id], actor="local").operations[0]
            if receipt.state == "committed" and not owner.store.cleanup_pending():
                break
            if owner.worker_state == "failed":
                raise RuntimeError(owner.worker_error)
            await asyncio.sleep(0.01)
        assert receipt.state == "committed"
        assert not owner.store.cleanup_pending()

        operation = owner.store.get(accepted.operation_id, "local")
        staging_root = owner._stage_root(operation, 0)
        changed_path = target / "external.txt"
        changed_path.write_text("external change", encoding="utf-8")
        watcher_batches = [
            WorkspaceFileChangeBatch(
                changes=(WorkspaceFileChange(kind=kind, path=str(path)),)
            )
            for kind, path in (
                ("create", staging_root),
                ("create", staging_root / "owner.json"),
                ("create", staging_root / "entry"),
                ("delete", staging_root),
            )
        ]
        watcher_batches.append(
            WorkspaceFileChangeBatch(
                changes=(WorkspaceFileChange(kind="create", path=str(changed_path)),)
            )
        )

        other = workspace / "other"
        other.mkdir()
        other_file = other / "other.txt"
        other_file.write_text("new", encoding="utf-8")
        shared_batch = WorkspaceFileChangeBatch(changes=(
            *watcher_batches[-1].changes, WorkspaceFileChange(kind="create", path=str(other_file)),
        ))
        watcher_batches[-1] = shared_batch

        class OneBatchWatcher:
            async def subscribe_roots(self, _roots, *, include_internal_paths=False, ready):
                assert include_internal_paths is False
                ready.set()
                for batch in watcher_batches:
                    yield batch
                await asyncio.Event().wait()

        stream = file_events(
            owner,
            OneBatchWatcher(),
            (workspace,),
            references={target: file_uri_child(owner.paths.workspace_uri, "target")},
        )
        second_stream = file_events(
            owner,
            OneBatchWatcher(),
            (workspace,),
            references={other: file_uri_child(owner.paths.workspace_uri, "other")},
        )
        try:
            ready_events = await asyncio.gather(anext(stream), anext(second_stream))
            assert all(event.ready for event in ready_events)
            watcher_events = await asyncio.gather(anext(stream), anext(second_stream))
        finally:
            await asyncio.gather(stream.aclose(), second_stream.aclose())

        assert [[change.path for change in event.changes] for event in watcher_events] == [
            [file_uri_child(owner.paths.workspace_uri, "target", "external.txt")],
            [file_uri_child(owner.paths.workspace_uri, "other", "other.txt")],
        ]
    finally:
        await service.stop()
        service.close()
