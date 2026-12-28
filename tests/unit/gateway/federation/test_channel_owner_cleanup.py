"""联邦 owner 在控制库清理失败时仍须收口已接管的 session。"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.sqlite_state import SQLiteStateDatabase
from app.gateway.credentials import FederationCredentialStore
from app.gateway.federation import RemoteGatewayConnection
from app.gateway.federation import channel_owner as channel_owner_module
from app.gateway.federation.channel import (
    ChannelHandshake,
    FederationChannelSession,
)
from app.gateway.federation.channel_owner import FederationChannelOwner
from app.gateway.federation.dialer import HubDialRequest
from app.gateway.federation.identity import FederationPeerIdentity, public_key_pem
from app.gateway.federation.policy import FederationPolicyStore
from app.gateway.federation.protocol import build_request_frame
from app.gateway.federation.rpc import FederationRpcService
from app.gateway.federation.store import (
    FederationControlStore,
    federation_control_database,
)
from app.gateway.federation.workspace_port import (
    WorkspaceSessionMainPort,
)
from app.gateway.registry import GatewayWorkspaceRegistry


class _IdleTransport:
    def __init__(self) -> None:
        self.receive_gate = asyncio.Event()
        self.closed = asyncio.Event()

    async def send_text(self, message: str) -> None:
        del message

    async def receive_text(self) -> str | None:
        await self.receive_gate.wait()
        return None

    async def close(self, *, code: int, reason: str) -> None:
        del code, reason
        self.closed.set()


class _RequestTransport(_IdleTransport):
    def __init__(self) -> None:
        super().__init__()
        self.frames: asyncio.Queue[str | None] = asyncio.Queue()

    async def receive_text(self) -> str | None:
        return await self.frames.get()


class _PendingRequestHandler:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release_cleanup = asyncio.Event()

    async def handle(
        self,
        *,
        method: str,
        request: dict[str, object],
        session: FederationChannelSession,
        deadline_at: float | None,
    ) -> dict[str, object]:
        del method, request, session, deadline_at
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            while not self.release_cleanup.is_set():
                try:
                    await self.release_cleanup.wait()
                except asyncio.CancelledError:
                    continue
            raise
        return {}


class _NoopHandler:
    async def handle(
        self,
        *,
        method: str,
        request: dict[str, object],
        session: FederationChannelSession,
        deadline_at: float | None,
    ) -> dict[str, object]:
        del method, request, session, deadline_at
        return {}


@dataclass(slots=True)
class _FederationCase:
    owner: FederationChannelOwner
    service: FederationRpcService
    control_store: FederationControlStore
    database: SQLiteStateDatabase
    request: HubDialRequest


@pytest.fixture
async def federation_case(tmp_path: Path) -> AsyncIterator[_FederationCase]:
    gateway_root = tmp_path / "gateway"
    database = federation_control_database(gateway_root=gateway_root)
    control_store = FederationControlStore(database=database)
    credential_store = FederationCredentialStore(
        storage_path=tmp_path / "credentials" / "federation.json"
    )
    http_client = httpx.AsyncClient(trust_env=False)
    service = FederationRpcService(
        gateway_id="gateway_local",
        policy_store=FederationPolicyStore(),
        control_store=control_store,
        signing_key=object(),
        session_main=WorkspaceSessionMainPort(http_client=http_client),
        credential_store=credential_store,
    )
    registry = GatewayWorkspaceRegistry(storage_path=tmp_path / "registry.json")
    registry.upsert_remote_gateway(RemoteGatewayConnection(
        connection_id="connection_test", name="远端", host="localhost", port=22, username="test",
        private_key_path=None, ssh_config_host=None, remote_gateway_port=8014,
        remote_gateway_id="gateway_peer", protocol_version=1, source_owner="manual",
    ))
    owner = FederationChannelOwner(
        registry=registry,
        credentials=credential_store,
        gateway_root=gateway_root,
        service=service,
        log_dir=tmp_path / "logs", health_request_timeout_seconds=2, health_poll_interval_seconds=0.5,
    )
    try:
        yield _FederationCase(
            owner=owner,
            service=service,
            control_store=control_store,
            database=database,
            request=HubDialRequest(
                gateway_url="http://127.0.0.1:1",
                credential_token="unused-test-token",
                expected_peer_gateway_id="gateway_peer",
                connection_id="connection_test",
            ),
        )
    finally:
        await http_client.aclose()
        control_store.close()
        registry.close()


def _session(
    transport: _IdleTransport,
    handler: _NoopHandler | _PendingRequestHandler | None = None,
) -> FederationChannelSession:
    return FederationChannelSession(
        transport=transport,
        handshake=ChannelHandshake(
            channel_instance_id="channel_test",
            channel_epoch=1,
            local_gateway_id="gateway_local",
            peer=FederationPeerIdentity(
                gateway_id="gateway_peer",
                connection_id="connection_test",
                public_key_pem=public_key_pem(Ed25519PrivateKey.generate()),
            ),
            credential_digest="0" * 64,
            local_role="hub",
        ),
        handler=handler or _NoopHandler(),
        heartbeat_interval_seconds=3600,
        heartbeat_timeout_seconds=3600,
    )


async def _run_channel(case: _FederationCase) -> None:
    generation = case.owner._registry.connection_generation(case.request.connection_id)
    async with asyncio.timeout(1) as attempt:
        await case.owner._keep_channel(case.request, channel_owner_module._Recovery(generation), (), attempt)


@pytest.mark.asyncio
async def test_cancelled_owner_closes_session_when_sqlite_unregister_denied(
    federation_case: _FederationCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = federation_case
    transport = _IdleTransport()
    session = _session(transport)
    dial_returned = asyncio.Event()

    async def dial(**_kwargs: object) -> FederationChannelSession:
        session.start()
        dial_returned.set()
        return session

    monkeypatch.setattr(channel_owner_module, "dial_spoke_channel", dial)
    owner_task = asyncio.create_task(_run_channel(case))
    owner_task.add_done_callback(case.owner._finished)
    await asyncio.wait_for(dial_returned.wait(), timeout=1)
    assert len(case.control_store.active_channels()) == 1
    session_tasks = tuple(session._tasks)

    original_connection = case.database.connection

    def connection_with_delete_authorizer() -> sqlite3.Connection:
        connection = original_connection()
        connection.set_authorizer(
            lambda action, _arg1, _arg2, _database, _trigger: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_DELETE
                else sqlite3.SQLITE_OK
            )
        )
        return connection

    monkeypatch.setattr(case.database, "connection", connection_with_delete_authorizer)
    owner_task.cancel()
    cancellation: asyncio.CancelledError | None = None
    cleanup_error: sqlite3.DatabaseError | None = None
    transport_closed = False
    session_tasks_done = False
    try:
        await owner_task
    except asyncio.CancelledError as error:
        cancellation = error
    except sqlite3.DatabaseError as error:
        cleanup_error = error
    finally:
        transport_closed = transport.closed.is_set()
        session_tasks_done = all(task.done() for task in session_tasks)
        for task in session_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*session_tasks, return_exceptions=True)

    assert transport_closed, (
        "SQLite authorizer denied FederationControlStore.unregister_channel DELETE; "
        f"session.close was skipped (owner error: {cleanup_error!r})"
    )
    assert session_tasks_done, "session.join was skipped"
    assert cancellation is not None, f"owner cancellation was replaced by {cleanup_error!r}"
    assert any("not authorized" in note for note in cancellation.__notes__)
    with pytest.raises(RuntimeError) as owner_failure:
        case.owner.assert_healthy()
    assert isinstance(owner_failure.value.__cause__, sqlite3.DatabaseError)


@pytest.mark.asyncio
async def test_owner_exposes_sqlite_cleanup_error_after_session_close_and_join(
    federation_case: _FederationCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = federation_case
    transport = _IdleTransport()
    session = _session(transport)
    dial_returned = asyncio.Event()

    async def dial(**_kwargs: object) -> FederationChannelSession:
        session.start()
        dial_returned.set()
        return session

    monkeypatch.setattr(channel_owner_module, "dial_spoke_channel", dial)
    owner_task = asyncio.create_task(_run_channel(case))
    owner_task.add_done_callback(case.owner._finished)
    await asyncio.wait_for(dial_returned.wait(), timeout=1)
    assert len(case.control_store.active_channels()) == 1
    session_tasks = tuple(session._tasks)

    original_connection = case.database.connection

    def connection_with_delete_authorizer() -> sqlite3.Connection:
        connection = original_connection()
        connection.set_authorizer(
            lambda action, _arg1, _arg2, _database, _trigger: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_DELETE
                else sqlite3.SQLITE_OK
            )
        )
        return connection

    monkeypatch.setattr(case.database, "connection", connection_with_delete_authorizer)
    transport.receive_gate.set()
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        await asyncio.wait_for(owner_task, timeout=1)
    await asyncio.sleep(0)

    assert transport.closed.is_set()
    assert all(task.done() for task in session_tasks)
    with pytest.raises(RuntimeError) as owner_failure:
        case.owner.assert_healthy()
    assert isinstance(owner_failure.value.__cause__, sqlite3.DatabaseError)


@pytest.mark.asyncio
async def test_successful_owner_cleanup_returns_to_recovery_owner(
    federation_case: _FederationCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = federation_case
    transport = _IdleTransport()
    session = _session(transport)
    dial_returned = asyncio.Event()
    session_joined = asyncio.Event()

    original_join = session.join

    async def observe_join() -> None:
        await original_join()
        session_joined.set()

    session.join = observe_join

    async def dial(**_kwargs: object) -> FederationChannelSession:
        session.start()
        dial_returned.set()
        return session

    monkeypatch.setattr(channel_owner_module, "dial_spoke_channel", dial)
    owner_task = asyncio.create_task(_run_channel(case))
    await asyncio.wait_for(dial_returned.wait(), timeout=1)
    session_tasks = tuple(session._tasks)
    transport.receive_gate.set()
    await asyncio.wait_for(session_joined.wait(), timeout=1)
    await asyncio.wait_for(
        asyncio.gather(*session_tasks, return_exceptions=True), timeout=1
    )

    assert not case.control_store.active_channels()
    assert all(task.done() for task in session_tasks)
    await asyncio.wait_for(owner_task, timeout=1)
    case.owner.assert_healthy()


@pytest.mark.asyncio
async def test_owner_cancellation_during_normal_session_close_stays_healthy(
    federation_case: _FederationCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = federation_case
    transport = _RequestTransport()
    handler = _PendingRequestHandler()
    session = _session(transport, handler)
    dial_returned = asyncio.Event()

    async def dial(**_kwargs: object) -> FederationChannelSession:
        session.start()
        dial_returned.set()
        return session

    monkeypatch.setattr(channel_owner_module, "dial_spoke_channel", dial)
    owner_task: asyncio.Task[None] | None = None
    session_tasks: tuple[asyncio.Task[None], ...] = ()
    observed_transport_closed = False
    observed_session_tasks_done = False
    cancellation_propagated = False
    health_failure: RuntimeError | None = None
    try:
        owner_task = asyncio.create_task(_run_channel(case))
        owner_task.add_done_callback(case.owner._finished)
        await asyncio.wait_for(dial_returned.wait(), timeout=1)
        await transport.frames.put(
            build_request_frame(
                correlation_id="cor_pending_cleanup",
                method="federation.status",
                request={},
            ).encode()
        )
        await asyncio.wait_for(handler.started.wait(), timeout=1)
        session_tasks = tuple(session._tasks)
        await transport.frames.put(None)
        await asyncio.wait_for(handler.cancelled.wait(), timeout=1)

        owner_task.cancel()
        completed_while_handler_cleanup_blocked, _ = await asyncio.wait(
            {owner_task}, timeout=0.05
        )
        owner_finished_before_pending_cleanup = bool(
            completed_while_handler_cleanup_blocked
        )
        handler.release_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner_task, timeout=1)
        cancellation_propagated = True

        observed_transport_closed = transport.closed.is_set()
        observed_session_tasks_done = all(task.done() for task in session_tasks)
        try:
            case.owner.assert_healthy()
        except RuntimeError as error:
            health_failure = error
    finally:
        handler.release_cleanup.set()
        cleanup_tasks = list(session_tasks)
        if owner_task is not None:
            if not owner_task.done():
                owner_task.cancel()
            cleanup_tasks.append(owner_task)
        for task in cleanup_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*cleanup_tasks, return_exceptions=True)

    assert observed_transport_closed
    assert observed_session_tasks_done, "session.join 未在测试兜底清理前结束"
    assert not owner_finished_before_pending_cleanup, (
        "owner cancellation interrupted session.join before the pending handler task finished"
    )
    assert cancellation_propagated
    assert health_failure is None, (
        "正常取消被误记为 owner 永久失败: "
        f"{health_failure.__cause__ if health_failure is not None else None!r}"
    )


async def test_recovery_clock_and_manual_waiters(
    federation_case: _FederationCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = federation_case.owner
    registry = owner._registry
    key = federation_case.request.connection_id
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    calls = []
    release = asyncio.Event()

    async def restore(identity: str, *, re_pair_revision: str | None = None):
        calls.append(identity)
        if len(calls) <= 7:
            raise OSError("测试连接中断")
        await release.wait()
        raise PermissionError("测试授权撤销")

    async def tick(seconds: float) -> None:
        nonlocal now
        now += seconds
        for _ in range(8):
            await asyncio.sleep(0)

    monkeypatch.setattr(owner, "_restore", restore)
    await owner.start()
    try:
        await tick(0)
        for index, delay in enumerate((1, 2, 4, 8, 16, 30, 30), start=1):
            assert len(calls) == index
            assert registry.connection_state(key).attempt == index
            await tick(delay - 0.5)
            assert len(calls) == index
            if index == 6:
                assert registry.connection_state(key).status == "offline"
            if index < 7:
                await tick(0.5)
        first = asyncio.create_task(owner.reconnect(key))
        second = asyncio.create_task(owner.reconnect(key))
        await tick(0)
        assert len(calls) == 8
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        with pytest.raises(PermissionError, match="撤销"):
            await second
        await tick(80)
        assert len(calls) == 8 and registry.connection_state(key).status == "blocked"
        registry.disable_remote_gateway(key, registry.remote_connection_revision(key))
        await tick(0)
        assert not owner._tasks and not owner._recoveries
    finally:
        await owner.stop()


def test_short_recovery_does_not_reset_backoff() -> None:
    state = channel_owner_module._Recovery(1, online_since=100, failures=3)
    state.disconnected(129.9)
    assert state.backoff() == 8
    state.online_since = 130
    state.disconnected(160)
    assert state.backoff() == 1


async def test_first_attempt_crosses_offline_threshold_and_stops(
    federation_case: _FederationCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, key = federation_case.owner, federation_case.request.connection_id
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def blocked_restore(identity: str, *, re_pair_revision: str | None = None):
        assert identity == key
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(owner, "_restore", blocked_restore)
    await owner.start()
    try:
        await started.wait()
        for elapsed, status in ((39.9, "connecting"), (0.2, "offline")):
            now += elapsed
            for _ in range(3):
                await asyncio.sleep(0)
            state = owner._registry.connection_state(key)
            assert state.attempt == 1 and state.status == status
    finally:
        await owner.stop()
    assert stopped.is_set() and not owner._tasks and not owner._recoveries


async def test_re_pair_coalesces_and_never_replays_authorization(
    federation_case: _FederationCase, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, key = federation_case.owner, federation_case.request.connection_id
    registry = owner._registry
    revision = registry.remote_connection_revision(key)
    attempts = []
    entered, release = asyncio.Event(), asyncio.Event()

    async def restore(identity: str, *, re_pair_revision: str | None = None):
        assert identity == key
        attempts.append(re_pair_revision)
        if re_pair_revision is None:
            raise channel_owner_module.RemotePairingRequired("原配对失效")
        entered.set()
        await release.wait()
        raise ConnectionError("SSH 回执丢失")

    monkeypatch.setattr(owner, "_restore", restore)
    await owner.start()
    try:
        async with asyncio.timeout(5):
            while registry.connection_state(key).status != "blocked":
                await asyncio.sleep(0)
            assert "re_pair" in registry.connection_state(key).actions
            with pytest.raises(ValueError, match="连接参数"):
                await owner.reconnect(key, re_pair_revision="stale")
            first = asyncio.create_task(owner.reconnect(key, re_pair_revision=revision))
            await entered.wait()
            second = asyncio.create_task(owner.reconnect(key, re_pair_revision=revision))
            await asyncio.sleep(0)
            release.set()
            for waiter in (first, second):
                with pytest.raises(ConnectionError):
                    await waiter
            while len(attempts) < 3:
                await asyncio.sleep(0.01)
            assert attempts == [None, revision, None]
    finally:
        await owner.stop()
