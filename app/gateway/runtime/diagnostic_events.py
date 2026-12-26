"""由原进程监督者交付退出事实；只保存可定位日志的身份。"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from signal import Signals
from typing import Literal

from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.logging import runtime_log_path_identity
from backyard_plugin_sdk.logging_contract import load_runtime_log_contract
from pydantic import BaseModel, ConfigDict, Field

from app.core.shielded_cleanup import run_sync_shielded
from app.gateway.runtime.process_lifecycle import (
    AdoptedManagedProcess,
    ManagedProcess,
    ManagedProcessHandle,
)
from app.gateway.runtime.process_logs import ProcessLogFile

logger = logging.getLogger(__name__)
_RETENTION_MS = 90 * 86400_000
_LIMIT = 10_000
Kind = Literal["gateway", "backend", "plugin"]
LogIdentity = tuple[str, str]


class _GatewayExit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    instance_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    at_ms: int = Field(gt=0)
    reason: Literal["exit", "signal", "restart_failed"]
    exit_code: int | None
    signal: str | None = Field(pattern=r"^SIG[A-Z0-9]{1,16}$")
    device: str | None = Field(pattern=r"^[0-9]{1,24}$")
    inode: str | None = Field(pattern=r"^[0-9]{1,24}$")


class _Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    version: Literal[1]
    gateway_id: str = Field(pattern=r"^gateway_[0-9a-f]{32}$")
    events: list[_GatewayExit] = Field(max_length=_LIMIT)


def prune(db: sqlite3.Connection, now_ms: int) -> None:
    db.execute("""DELETE FROM diagnostic_events WHERE rowid IN (
        SELECT rowid FROM diagnostic_events WHERE at_ms <= ? ORDER BY at_ms LIMIT 256
    )""", (now_ms - _RETENTION_MS,))


def _identity(path: Path) -> tuple[str | None, str | None]:
    try:
        return runtime_log_path_identity(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        logger.exception("无法核验诊断日志身份")
        return None, None


def process_log_identity(process: ManagedProcessHandle | None) -> LogIdentity | None:
    if isinstance(process, ManagedProcess) and isinstance(process.log_file, ProcessLogFile):
        sink = process.log_file.sink
        return sink["device"], sink["inode"]
    if isinstance(process, AdoptedManagedProcess) and process.log_ownership is not None:
        return process.log_ownership.file_identity
    return None


def query(db: sqlite3.Connection, *, gateway_id: str, home: Path, now_ms: int, start_ms: int,
          end_ms: int, instance_id: str | None, limit: int, offset: int) -> dict[str, object]:
    where = "gateway_id = ? AND at_ms > ?"
    params: list[str | int] = [gateway_id, now_ms - _RETENTION_MS]
    if instance_id is not None:
        where += " AND instance_id = ?"
        params.append(instance_id)
    first = db.execute(f"SELECT min(at_ms) FROM diagnostic_events WHERE {where}", params).fetchone()[0]
    rows = db.execute(f"""SELECT at_ms, instance_id, kind, service, reason, exit_code, signal,
        recovered_ms, log_instance, device, inode FROM diagnostic_events
        WHERE {where} AND at_ms >= ? AND at_ms < ? ORDER BY at_ms DESC, rowid DESC LIMIT ? OFFSET ?""",
        (*params, start_ms, end_ms, limit + 1, offset)).fetchall()
    contract = load_runtime_log_contract()
    root = contract.root_for(home)
    files: dict[Path, tuple[str | None, str | None]] = {}
    items = []
    for row in rows[:limit]:
        item = dict(row)
        log_instance = item.pop("log_instance")
        device, inode = item.pop("device"), item.pop("inode")
        item.update(log_name=None, log_expired=False)
        if item["kind"] == "gateway" or log_instance is not None:
            role = "service-plugin" if item["kind"] == "plugin" else item["kind"]
            path = contract.path_for(root, role, log_instance)
            if path not in files:
                files[path] = _identity(path)
            item.update(log_name=path.name, log_expired=device is None or files[path] != (device, inode))
        items.append(item)
    return {"items": items, "has_more": len(rows) > limit, "coverage_start_ms": first}


@dataclass(frozen=True, slots=True)
class DiagnosticEvents:
    home: Path
    gateway_id: str
    changed: Callable[[], None]
    scope: LifetimeScope = field(default_factory=lambda: LifetimeScope("diagnostic-events"))

    async def _publish(self, operation: Callable[[], bool]) -> None:
        try:
            if await run_sync_shielded(operation):
                self.changed()
        except Exception:
            logger.exception("保存受管进程异常摘要失败")

    def _trim(self, db: sqlite3.Connection, now_ms: int) -> None:
        prune(db, now_ms)
        db.execute("""DELETE FROM diagnostic_events WHERE rowid IN (
            SELECT rowid FROM diagnostic_events WHERE gateway_id = ?
            ORDER BY at_ms DESC, rowid DESC LIMIT -1 OFFSET ?
        )""", (self.gateway_id, _LIMIT))

    async def record(
        self, kind: Kind, service: str, instance_id: str, *, exit_code: int | None = None,
        restart_failed: bool = False, log_instance: str | None = None, log_identity: LogIdentity | None = None,
    ) -> None:
        from app.gateway.runtime.diagnostic_history import open_history

        at = time.time_ns() // 1_000_000
        signal = None
        reason = "restart_failed" if restart_failed else "exit"
        if os.name == "posix" and exit_code is not None and exit_code < 0:
            number = -exit_code
            # 实时信号可能无标准名称，仍保留原信号编号。
            signal = Signals._value2member_map_.get(number)
            signal, exit_code = signal.name if signal is not None else str(number), None
            if not restart_failed:
                reason = "signal"

        def write() -> bool:
            device, inode = log_identity or (None, None)
            with open_history(self.home) as db:
                inserted = db.execute("""INSERT INTO diagnostic_events VALUES (?,?,?,?,?,?,?,?,NULL,?,?,?)
                    ON CONFLICT DO NOTHING""",
                    (self.gateway_id, kind, service, instance_id, at, reason, exit_code, signal,
                     log_instance, device, inode)).rowcount
                if inserted:
                    self._trim(db, at)
                return bool(inserted)

        await self._publish(write)

    async def recovered(self, kind: Kind, service: str) -> None:
        from app.gateway.runtime.diagnostic_history import history_path, open_history

        at = time.time_ns() // 1_000_000

        def settle() -> bool:
            if not history_path(self.home).exists():
                return False
            with open_history(self.home) as db:
                return bool(db.execute("""UPDATE diagnostic_events SET recovered_ms = ?
                    WHERE gateway_id = ? AND kind = ? AND service = ? AND recovered_ms IS NULL AND at_ms <= ?""",
                    (at, self.gateway_id, kind, service, at)).rowcount)

        await self._publish(settle)

    async def resume_gateway(self) -> None:
        """Launcher 只交接上次未结算的退出，事务提交后才删除交接文件。"""
        from app.gateway.runtime.diagnostic_history import open_history

        path = self.home / "state/gateway/diagnostic-handoff.json"
        claimed = path.with_suffix(".importing.json")

        def resume() -> bool:
            # 先冻结本批文件。Launcher 可以独立发布下一批，提交后只删除当前批。
            if not claimed.exists():
                try:
                    path.rename(claimed)
                except FileNotFoundError:
                    return False
            with claimed.open("rb") as stream:
                payload = stream.read(4 * 1024 * 1024 + 1)
            if len(payload) > 4 * 1024 * 1024:
                raise ValueError("Launcher 异常交接文件超过上限")
            receipt = _Handoff.model_validate_json(payload)
            if receipt.gateway_id != self.gateway_id:
                raise ValueError("Launcher 异常交接与当前 Gateway 身份不符")
            now = time.time_ns() // 1_000_000
            with open_history(self.home) as db:
                db.executemany("""INSERT INTO diagnostic_events VALUES (
                    ?, 'gateway', 'gateway', ?, ?, ?, ?, ?, ?, NULL, ?, ?) ON CONFLICT DO NOTHING""",
                    ((self.gateway_id, event.instance_id, event.at_ms, event.reason, event.exit_code,
                      event.signal, now, event.device, event.inode)
                     for event in receipt.events if now - _RETENTION_MS < event.at_ms <= now))
                self._trim(db, now)
            claimed.unlink()
            return True

        # 上次的提交可能已完成，但清理尚未完成；结清后也处理 Launcher 新发布的一批。
        def import_batches() -> bool:
            previous = claimed.exists() and resume()
            return resume() or previous

        await self._publish(import_batches)
