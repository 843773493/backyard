"""真实 Terminal owner 与租约账本，配合内存传输替身的测试装具。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.abstractions.terminal.resources import ManagedTerminalCommand
from app.core.resource_uri import resource_display_uri
from app.services.business.terminal_resources.owner import TerminalResourceOwner
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from tests.support.resource_owners.sessions import (
    SESSION_A,
    WORKSPACE_ID,
    ResourceOwnerSessionsFake,
)


class TerminalTransportFake:
    """只模拟传输记录和回执，不启动真实终端进程。"""

    request_timeout_seconds = 10.0

    def __init__(self, root: Path) -> None:
        self.root = root
        self.records: dict[str, dict[str, object]] = {}
        self.creates = 0
        self.deleted: list[str] = []
        self.revisions: dict[str, int] = {}
        self.grants: dict[str, tuple[str, int]] = {}
        self.fail_delete = False
        self.changed = asyncio.Event()

    async def changes(self) -> AsyncIterator[None]:
        yield None
        while True:
            await self.changed.wait()
            self.changed.clear()
            yield None

    async def create_terminal(
        self, *, terminal_id: str, owner_revision: int, title: str, agent_id: str | None,
        cwd: str, cols: int, rows: int, managed: ManagedTerminalCommand | None = None,
    ) -> dict[str, object]:
        if terminal_id in self.records:
            raise ValueError("Terminal身份已登记，不能再次创建")
        self.creates += 1
        self.revisions[terminal_id] = owner_revision
        self.records[terminal_id] = {
            "terminal_id": terminal_id, "workspace_id": WORKSPACE_ID,
            "status": "running", "reconciliation_status": "verified",
            "title": title, "cwd_relative": os.path.relpath(cwd, self.root),
            "cols": cols, "rows": rows, "buffer": "", "sequence": 0,
            "created_at": "2026-10-05T00:00:00Z", "updated_at": "2026-10-05T00:00:00Z",
            "transport_owner_revision": owner_revision,
        }
        return dict(self.records[terminal_id])

    def use_runtime(self) -> nullcontext[None]:
        return nullcontext()

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[dict[str, object]]:
        return [{key: value for key, value in record.items() if key not in {"buffer", "display_buffer"}}
                for resource_id, record in self.records.items() if resource_ids is None or resource_id in resource_ids]

    async def cancel_creation(self, resource_id: str, *, owner_revision: int) -> dict[str, object]:
        record = self.records.get(resource_id)
        if record is not None and record.get("release_reason") != "creation_cancelled":
            return {"resource_id": resource_id, "workspace_id": WORKSPACE_ID, "owner_revision": owner_revision,
                    "outcome": "present", "resource": dict(record)}
        self.records[resource_id] = {"terminal_id": resource_id, "workspace_id": WORKSPACE_ID,
            "transport_owner_revision": owner_revision, "status": "deleted", "reconciliation_status": "verified",
            "release_reason": "creation_cancelled", "cwd_relative": "", "title": "已取消的创建"}
        return {"resource_id": resource_id, "workspace_id": WORKSPACE_ID, "owner_revision": owner_revision,
                "outcome": "not_created"}

    async def get_resource(self, terminal_id: str) -> dict[str, object]:
        return dict(self.records[terminal_id])

    async def sync_owner_revision(self, terminal_id: str, owner_revision: int, *, for_stop: bool, for_delete: bool = False) -> None:
        self.revisions[terminal_id] = owner_revision
        self.records[terminal_id]["transport_owner_revision"] = owner_revision
        self.grants = {
            token: grant for token, grant in self.grants.items()
            if grant[0] != terminal_id or grant[1] == owner_revision
        }

    async def issue_transport_grant(
        self, terminal_id: str, *, owner_revision: int,
    ) -> dict[str, object]:
        token = f"grant-{terminal_id}-{owner_revision}"
        self.grants[token] = (terminal_id, owner_revision)
        return {
            "resource_id": terminal_id, "owner_revision": owner_revision,
            "grant_token": token, "expires_at": "2026-10-05T00:00:30Z",
        }

    async def stop_resource(self, terminal_id: str, *, reason: str | None = None) -> dict[str, object]:
        self.records[terminal_id]["status"] = "terminated"
        return {"killed": True, "terminal": dict(self.records[terminal_id])}

    async def delete_resource(self, terminal_id: str) -> dict[str, object]:
        if self.fail_delete:
            raise ConnectionError("删除请求发送后丢失回执")
        self.deleted.append(terminal_id)
        self.records[terminal_id]["status"] = "deleted"
        return {"deleted": True, "terminal": dict(self.records[terminal_id])}

    async def read_terminal(self, terminal_id: str, **kwargs) -> dict[str, object]:
        return {"terminal": dict(self.records[terminal_id]), "output": "", "sequence": 0, "decoder_state": "text"}

    async def write_terminal(self, *, terminal_id: str, data: str, source: str) -> dict[str, object]:
        self.records[terminal_id]["buffer"] = data
        return dict(self.records[terminal_id])


@dataclass
class TerminalOwnerFixture:
    # 本装具创建的工作区路径，不是模板目录或整个测试输出根。
    root: Path
    sessions: ResourceOwnerSessionsFake
    transport: TerminalTransportFake
    # 可由用例推进的owner时钟，不表示资源创建时间。
    now: datetime
    leases: ExternalResourceLeaseLedger = field(init=False)
    owner: TerminalResourceOwner = field(init=False)

    def restart(self) -> TerminalResourceOwner:
        self.leases = ExternalResourceLeaseLedger(state_path=self.root / ".bkyd" / "resources.sqlite")
        self.owner = TerminalResourceOwner(
            working_directories=None,
            file_paths=WorkspaceFilePaths(workspace=self.root, workspace_id=WORKSPACE_ID, bindings=None),
            sessions=self.sessions, threads=self.sessions, transport=self.transport,
            leases=self.leases, clock=lambda: self.now,
            thread_release_fence=self.sessions.accepts_release,
        )
        return self.owner

    async def create(self, scope: str = "thread", thread: str | None = None) -> dict[str, object]:
        return await self.owner.create_terminal(
            session_id=SESSION_A, thread_id=thread, retention_scope=scope,
            holder_id="request:owner-test", operation_id="request-owner-test",
        )

    async def command(self, resource_id: str, **arguments: object) -> dict[str, object]:
        return await self.owner.command(
            resource_id, holder_id="request:owner-command", operation_id="owner-command",
            **arguments,
        )


def build_terminal_owner_fixture(tmp_path: Path) -> TerminalOwnerFixture:
    root = tmp_path / "workspace"
    root.mkdir()
    result = TerminalOwnerFixture(
        root=root,
        sessions=ResourceOwnerSessionsFake(root),
        transport=TerminalTransportFake(root),
        now=datetime(2026, 10, 5, tzinfo=UTC),
    )
    result.restart()
    return result


@pytest.fixture
def terminal_owner(tmp_path: Path) -> TerminalOwnerFixture:
    return build_terminal_owner_fixture(tmp_path)


@pytest.fixture
def managed_directory(terminal_owner: TerminalOwnerFixture) -> str:
    """仅替换目录准入端口；Terminal owner、记录及持久 lease 均用真实实现。"""
    uri = resource_display_uri(scope="workspace", scope_id=WORKSPACE_ID, kind="attachments", tail_segments=("att_" + "a" * 32,))

    @asynccontextmanager
    async def admit(_target: Path) -> AsyncIterator[str | None]:
        yield uri

    async def settle(reference: str) -> None:
        assert reference == uri

    terminal_owner.owner._working_directories = SimpleNamespace(
        admit_working_directory=admit, settle_working_directory=settle,
    )
    return uri
