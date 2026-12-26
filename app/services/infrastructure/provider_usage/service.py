"""单工作区计量队列。写盘与联网分别等待变化，交接延迟不阻塞本地结算。"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import deque
from itertools import islice
from pathlib import Path
from threading import Lock

import httpx
from backyard_plugin_sdk.lifecycle import LifetimeScope, run_cleanup_shielded

from app.core.shielded_cleanup import run_sync_shielded

from .models import UsageAttempt
from .store import UsageStore

logger = logging.getLogger(__name__)


class ProviderUsage:
    def __init__(self, root: Path, workspace_id: str):
        self.root = root
        self.workspace_id = workspace_id
        self._lock = Lock()
        self._rows: deque[UsageAttempt] = deque()
        self._gap_since: str | None = None
        self._changed = asyncio.Event()
        self._sync = asyncio.Event()
        self._closing = False
        self._close_lock = asyncio.Lock()
        self._store: UsageStore | None = None
        self._sender: asyncio.Future[object] | None = None
        self._writer: asyncio.Future[object] | None = None

    async def start(
        self,
        *,
        gateway_id: str,
        gateway_url: str | None,
        headers: dict[str, str],
        scope: LifetimeScope,
    ) -> None:
        if self._store is not None:
            raise RuntimeError("工作区计量收集已经启动")
        self._loop = asyncio.get_running_loop()
        self._store = UsageStore(self.root, self.workspace_id, gateway_id)
        try:
            if gateway_url:
                self._url = f"{gateway_url.rstrip('/')}/api/internal/provider-usage/workspaces/{self.workspace_id}/sync"
                self._headers = headers
                async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                    pending = await self._deliver_page(client, closed=False)
                self._sender = scope.start_task(
                    self._send_batches, label="provider-usage-sync"
                )
                if pending:
                    self._sync.set()
            self._writer = scope.start_task(
                self._write_batches, label="provider-usage-write"
            )
        except (httpx.HTTPError, ValueError, RuntimeError, sqlite3.Error) as error:
            if self._sender is not None:
                self._sender.cancel()
                await asyncio.gather(self._sender, return_exceptions=True)
                self._sender = None
            await run_sync_shielded(self.store.close)
            self._store = None
            raise RuntimeError(
                f"无法向所属 Gateway 确认工作区计量区间: {self.workspace_id}"
            ) from error

    @property
    def store(self) -> UsageStore:
        if self._store is None:
            raise RuntimeError("工作区计量库尚未就绪")
        return self._store

    @property
    def details(self):
        return self.store.details

    @property
    def model_tests(self):
        return self.store.model_tests

    def submit(self, row: UsageAttempt) -> None:
        with self._lock:
            if self._closing or self._store is None:
                logger.error(
                    "工作区计量区间未开放 workspace_id=%s attempt_id=%s",
                    self.workspace_id,
                    row.attempt_id,
                )
                return
            wake = not self._rows
            if len(self._rows) >= 4096:
                if not self._gap_since:
                    logger.error(
                        "工作区计量队列饱和，已标记缺报 workspace_id=%s",
                        self.workspace_id,
                    )
                    self._gap_since = row.started_at
                return
            self._rows.append(row)
        if wake:
            self._loop.call_soon_threadsafe(self._changed.set)

    def record_gap(self, since: str) -> None:
        with self._lock:
            self._gap_since = min(self._gap_since or since, since)
        self._loop.call_soon_threadsafe(self._changed.set)

    async def commit_test(self, rows: list[UsageAttempt]) -> None:
        if not rows:
            return
        try:
            await run_sync_shielded(self.store.commit, rows)
        except (sqlite3.Error, ValueError, RuntimeError):
            logger.exception("模型测试计量提交失败 workspace_id=%s", self.workspace_id)
            self.record_gap(rows[0].started_at)
        else:
            self._sync.set()

    async def _write_batches(self) -> bool:
        while True:
            await self._changed.wait()
            self._changed.clear()
            if not self._closing and len(self._rows) < 128:
                await asyncio.sleep(0.25)
            with self._lock:
                batch = list(islice(self._rows, 128))
                gap, self._gap_since = self._gap_since, None
            if batch or gap:
                try:
                    await run_sync_shielded(self.store.commit, batch, gap_since=gap)
                except (sqlite3.Error, ValueError, RuntimeError):
                    logger.exception(
                        "工作区计量批次提交失败 workspace_id=%s", self.workspace_id
                    )
                    if self._closing:
                        return False
                    since = min(
                        value
                        for value in (gap, batch[0].started_at if batch else None)
                        if value
                    )
                    with self._lock:
                        self._gap_since = min(since, self._gap_since or since)
                    await asyncio.sleep(1)
                else:
                    with self._lock:
                        for _ in batch:
                            self._rows.popleft()
                    self._sync.set()
            if self._rows or self._gap_since:
                self._changed.set()
            elif self._closing:
                return True

    async def _send_batches(self) -> None:
        delay = 1
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            while True:
                await self._sync.wait()
                self._sync.clear()
                if not self._closing:
                    await asyncio.sleep(1)
                try:
                    await self._deliver(client, closed=False)
                    delay = 1
                except (httpx.HTTPError, ValueError, RuntimeError, sqlite3.Error):
                    logger.exception(
                        "Gateway 计量交接失败，保留待同步修订 workspace_id=%s",
                        self.workspace_id,
                    )
                    if not self._closing:
                        try:
                            await asyncio.wait_for(self._sync.wait(), delay)
                        except TimeoutError:
                            self._sync.set()
                        delay = min(delay * 2, 60)
                if self._closing:
                    return

    async def _deliver_page(self, client: httpx.AsyncClient, *, closed: bool) -> bool:
        page = await run_sync_shielded(self.store.page, closed=closed)
        response = await client.post(self._url, json=page, headers=self._headers)
        response.raise_for_status()
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("gateway_id") != self.store.gateway_id
            or type(data.get("revision")) is not int
            or data["revision"] != page["revision"]
        ):
            raise ValueError("Gateway 计量确认身份或修订冲突")
        if page["revision"] != page["after_revision"]:
            await run_sync_shielded(self.store.acknowledge, data["revision"])
        return page["latest_revision"] != page["revision"]

    async def _deliver(self, client: httpx.AsyncClient, *, closed: bool) -> None:
        while await self._deliver_page(client, closed=closed):
            pass

    async def aclose(self) -> None:
        async with self._close_lock:
            await run_cleanup_shielded(self._close, propagate_cancel=True)

    async def _close(self) -> None:
        if self._store is None:
            return
        with self._lock:
            self._closing = True
        self._changed.set()
        clean = False
        try:
            clean = self._writer is not None and await self._writer is True
        finally:
            if self._sender is not None:
                self._sender.cancel()
                await asyncio.gather(self._sender, return_exceptions=True)
            try:
                if clean and self._sender is not None:
                    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                        await self._deliver(client, closed=True)
            except (httpx.HTTPError, ValueError, RuntimeError, sqlite3.Error):
                logger.exception(
                    "Gateway 未确认最终计量修订 workspace_id=%s", self.workspace_id
                )
            finally:
                try:
                    await run_sync_shielded(self.store.close, clean=clean)
                finally:
                    self._store = None
                    self._rows.clear()
        if not clean:
            raise RuntimeError(f"工作区计量批次未结清: {self.workspace_id}")
