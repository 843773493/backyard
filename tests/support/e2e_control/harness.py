"""pytest 进程拥有的时钟、phase barrier 和端口租约；不写业务数据。"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import secrets
import select
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

import psutil

from tests.support.processes.workspace import ensure_local_port_available


def deterministic_uuid7(namespace: str, ordinal: int, epoch_ms: int) -> str:
    """namespace/ordinal 冻结随机域；版本与 variant 保持 canonical UUIDv7。"""
    random = int.from_bytes(hashlib.sha256(f"{namespace}\0{ordinal}".encode()).digest()[:10], "big")
    value = epoch_ms << 80 | 7 << 76 | (random >> 62 & 0xFFF) << 64 | 2 << 62 | (random & ((1 << 62) - 1))
    return UUID(int=value).hex


def _process_start_time(pid: int) -> float | None:
    """读取跨平台进程创建时间，避免 PID 重用继承旧租约。"""
    try:
        return psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return None


@dataclass(slots=True)
class E2EProcessLease:
    """声明当前进程的服务端口；Linux 同时保留绑定，避免自动客户端抢占。"""

    # JSON 租约文件；start_time 保存跨平台进程创建时间。
    path: Path
    # acquire/release 检查服务端口；随机选择与跨进程互斥统一归 ports.py。
    ports: tuple[int, ...]
    # release 用本次凭据和进程创建时间校验 owner，再删除本次记录。
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    _reservations: ExitStack = field(default_factory=ExitStack, init=False, repr=False)

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        owner_pid = os.getpid()
        owner_start_time = _process_start_time(owner_pid)
        if owner_start_time is None:
            raise RuntimeError(f"无法读取当前 E2E owner 的进程创建时间: pid={owner_pid}")
        record = {
            "pid": owner_pid,
            "start_time": owner_start_time,
            "token": self.token,
            "ports": self.ports,
        }
        if self.path.exists():
            previous = json.loads(self.path.read_text(encoding="utf-8"))
            previous_pid = previous["pid"]
            previous_start_time = _process_start_time(previous_pid)
            if previous_start_time is not None and previous_start_time == previous["start_time"]:
                raise RuntimeError(f"E2E 独占租约仍有效，禁止抢占: {previous}")
            self.path.unlink()
        with ExitStack() as reservations:
            for port in self.ports:
                if 8010 <= port <= 8016:
                    raise ValueError(f"正式 E2E 不得租用开发端口: {port}")
                ensure_local_port_available(port, service_name="E2E process lease owner")
                if sys.platform == "linux":
                    # 不监听、不启用 REUSEPORT；真实服务沿用 REUSEADDR 绑定后再监听。
                    # 自动分配源端口的客户端不会选用这个仍绑定的端口。
                    reservation = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    reservations.callback(reservation.close)
                    reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    reservation.bind(("127.0.0.1", port))
                # TODO：其它平台需单独验证端口移交语义，目前只声明并检查端口。
            with ExitStack() as cleanup:
                with self.path.open("x", encoding="utf-8") as stream:
                    cleanup.callback(self.path.unlink)
                    json.dump(record, stream)
                cleanup.pop_all()
            self._reservations = reservations.pop_all()

    def release(self) -> None:
        try:
            for port in self.ports:
                ensure_local_port_available(port, service_name="E2E process lease teardown")
            record = json.loads(self.path.read_text(encoding="utf-8"))
            owner_pid = os.getpid()
            owner_start_time = _process_start_time(owner_pid)
            if owner_start_time is None:
                raise RuntimeError(f"无法读取当前 E2E owner 的进程创建时间: pid={owner_pid}")
            record_owner = (record["pid"], record["start_time"], record["token"])
            current_owner = (owner_pid, owner_start_time, self.token)
            if record_owner != current_owner:
                raise RuntimeError("E2EProcessLease owner 变化，拒绝删除其它 owner 的租约")
            self.path.unlink()
        finally:
            self._reservations.close()


@dataclass(slots=True)
class _Barrier:
    acknowledged: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)
    event: dict[str, object] | None = None
    disconnect: bool = False


@dataclass(slots=True)
class _PhaseMatch:
    phase: str
    details: dict[str, object]
    barrier: _Barrier = field(default_factory=_Barrier)


class _ControlServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class E2ETestControlHarness:
    """所有控制状态位于 pytest 外进程；backend 只读取时钟/观察 phase。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._condition = threading.Condition()
        self._barriers: dict[tuple[str, str], _Barrier] = {}
        self._phase_matches: dict[str, _PhaseMatch] = {}
        self._counters: dict[str, int] = {}
        self._planned_origins: dict[str, list[tuple[str, int]]] = {}
        self._residency_seconds = 0.0
        self._wait_ns = 0
        self._wait_utc = datetime.now(UTC)
        self._id_epoch_ms = int(self._wait_utc.timestamp() * 1000)
        self._origin = "section8-" + secrets.token_hex(12)
        self._token = secrets.token_hex(24)
        self._stopped = False
        self._persistent_clients: set[socket.socket] = set()
        self.events: list[dict[str, object]] = []
        self._cassette_path: Path | None = None
        self._process_controls: dict[str, Callable[[str], object]] = {}
        self._trace_roots: dict[str, Path] = {}
        harness = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                try:
                    while not harness._stopped:
                        try:
                            line = self.rfile.readline()
                        except (ConnectionResetError, ConnectionAbortedError):
                            # 等待下一条命令时对端退出，Windows 也可能报告 WSAECONNABORTED。
                            return
                        if not line:
                            return
                        request = json.loads(line)
                        self._respond(request)
                        if request.get("action") not in ("identifier", "phase", "clock"):
                            return
                        with harness._condition:
                            harness._persistent_clients.add(self.request)
                finally:
                    with harness._condition:
                        harness._persistent_clients.discard(self.request)

            def _respond(self, request: dict[str, object]) -> None:
                if request.get("token") != harness._token:
                    raise PermissionError("test control token 无效")
                try:
                    def disconnected() -> bool:
                        readable, _, _ = select.select([self.request], [], [], 0)
                        return bool(readable) and self.request.recv(1, socket.MSG_PEEK) == b""
                    value = harness._dispatch(request, disconnected=disconnected)
                    if request["action"] == "phase" and value == "disconnect":
                        self.request.shutdown(socket.SHUT_RDWR)
                        return
                    result = {"value": value}
                except Exception as error:  # noqa: BLE001 —— 端口错误完整返回给调用方。
                    result = {"error": f"{type(error).__name__}: {error}"}
                self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")

        with ExitStack() as cleanup:
            self._server = _ControlServer(("127.0.0.1", 0), Handler)
            cleanup.callback(self._server.server_close)
            self._thread = threading.Thread(target=self._server.serve_forever, name="section8-test-control", daemon=True)
            self._cleanup = cleanup.pop_all()

    @property
    def environment(self) -> dict[str, str]:
        host, port = self._server.server_address
        return {"BACKYARD_E2E_TEST_CONTROL": json.dumps({"host": host, "port": port, "token": self._token})}

    def start(self) -> None:
        with self._cleanup as cleanup:
            self.root.mkdir(parents=True, exist_ok=True)
            cleanup.callback(self._save_events)
            self._thread.start()
            # 未启动的线程不能 shutdown；启动成功后才移交完整停机职责。
            cleanup.callback(self._join_thread)
            cleanup.callback(self._server.shutdown)
            self._cleanup = cleanup.pop_all()

    def close(self) -> None:
        with self._cleanup, self._condition, ExitStack() as clients:
            self._stopped = True
            for barrier in self._barriers.values():
                barrier.released.set()
            for match in self._phase_matches.values():
                match.barrier.released.set()
            self._condition.notify_all()
            for client in self._persistent_clients:
                clients.callback(self._stop_reader, client)

    @staticmethod
    def _stop_reader(client: socket.socket) -> None:
        try:
            client.shutdown(socket.SHUT_RD)
        except OSError as error:
            # 对端强退与停机并发时，已断开的读端无需再次唤醒。
            if error.errno != errno.ENOTCONN:
                raise

    def _join_thread(self) -> None:
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError("E2ETestControlHarness 未停止")

    def _save_events(self) -> None:
        (self.root / "events.json").write_text(json.dumps(self.events, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def arm(self, operation_id: str, phase: str) -> None:
        key = (operation_id, phase)
        with self._condition:
            if key in self._barriers and not self._barriers[key].released.is_set():
                raise RuntimeError(f"phase barrier 已存在: {key}")
            self._barriers[key] = _Barrier()

    def acknowledged(self, operation_id: str, phase: str, timeout: float = 30) -> None:
        if not self._barriers[operation_id, phase].acknowledged.wait(timeout):
            raise TimeoutError(f"业务 owner 未到达 phase: {operation_id}/{phase}")

    def release(self, operation_id: str, phase: str) -> None:
        self._barriers[operation_id, phase].released.set()

    def arm_match(self, barrier_id: str, phase: str, details: dict[str, object]) -> None:
        """浏览器随机 operation ID 在精确 owner phase 首次到达时绑定，不改变业务 identity。"""
        if not barrier_id or not phase or not details:
            raise ValueError("phase match 必须预注册非空 barrier、phase 和精确 owner details")
        with self._condition:
            if barrier_id in self._phase_matches:
                raise RuntimeError(f"phase match identity 已使用: {barrier_id}")
            self._phase_matches[barrier_id] = _PhaseMatch(phase, dict(details))

    def acknowledged_match(self, barrier_id: str) -> dict[str, object]:
        match = self._phase_matches[barrier_id]
        if not match.barrier.acknowledged.wait(30):
            raise TimeoutError(f"精确 owner 未到达 phase match: {barrier_id}")
        if match.barrier.event is None:
            raise RuntimeError(f"phase match ack 缺少实际 operation identity: {barrier_id}")
        return dict(match.barrier.event)

    def advance_residency(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("residency clock 不能回拨")
        with self._condition:
            self._residency_seconds += seconds
            self._condition.notify_all()

    def advance_wait(self, seconds: float, *, change_origin: bool = False) -> None:
        if seconds < 0:
            raise ValueError("wait clock 不能回拨")
        with self._condition:
            self._wait_ns += int(seconds * 1_000_000_000)
            self._wait_utc += timedelta(seconds=seconds)
            if change_origin:
                self._origin = "section8-" + secrets.token_hex(12)
                self._wait_ns = 0
            self._condition.notify_all()

    def set_identifier_date(self, moment: datetime) -> None:
        if moment.tzinfo is None:
            raise ValueError("identifier 时刻必须带时区")
        self._id_epoch_ms = int(moment.timestamp() * 1000)

    def bind_cassette(self, path: Path) -> None:
        self._cassette_path = path

    def plan_model_calls(
        self, session_id: str, thread_id: str, interactions: list[dict[str, object]], *,
        origins: list[str] | None = None,
    ) -> list[str]:
        """真实 API identity + factory 的未来 ID；不按请求先后分派响应。"""
        if self._cassette_path is None:
            raise RuntimeError("精确回放 asset 尚未绑定")
        namespace = f"model_call/{session_id}/{thread_id}"
        with self._condition:
            cassette = json.loads(self._cassette_path.read_text(encoding="utf-8"))
            ordinal = self._counters.get(namespace, 0)
            if origins is not None and (
                len(origins) != len(interactions) or any(origin not in ("turn", "internal") for origin in origins)
            ):
                raise ValueError("并发模型计划须逐条声明执行来源")
            ids = []
            for offset, interaction in enumerate(interactions):
                call_id = str(UUID(hex=deterministic_uuid7(namespace, ordinal + offset, self._id_epoch_ms)))
                entry = copy.deepcopy(interaction)
                entry.pop("replay", None)
                entry["identity"] = {"session_id": session_id, "thread_id": thread_id, "model_call_id": call_id}
                if any(existing.get("identity") == entry["identity"] for existing in cassette["interactions"]):
                    raise RuntimeError(f"model call 已有精确计划，禁止覆盖: {call_id}")
                cassette["interactions"].append(entry)
                ids.append(call_id)
            temporary = self._cassette_path.with_suffix(".writing")
            temporary.write_text(json.dumps(cassette, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self._cassette_path)
            if origins:
                # 同一 Thread 的后台派生和主回复可以任意先后申请身份，严格保留各自的计划。
                self._planned_origins[namespace] = [(origin, ordinal + i) for i, origin in enumerate(origins)]
            return ids

    def next_uuid(self, namespace: str, offset: int = 0) -> str:
        with self._condition:
            return deterministic_uuid7(namespace, self._counters.get(namespace, 0) + offset, self._id_epoch_ms)

    def bind_process_control(self, name: str, callback: Callable[[str], object]) -> None:
        """只有 pytest 注册本次拥有的进程；回调在控制锁外执行，允许 startup 请求 harness。"""
        if name in self._process_controls:
            raise RuntimeError(f"外置进程 control 已绑定: {name}")
        self._process_controls[name] = callback

    def unbind_process_control(self, name: str) -> None:
        del self._process_controls[name]

    def bind_trace_root(self, name: str, root: Path) -> None:
        """只读 trace 的根由 pytest 正式 fixture 绑定；调用方不能指定其它工作区。"""
        self._trace_roots[name] = root.resolve(strict=True)

    def unbind_trace_root(self, name: str) -> None:
        del self._trace_roots[name]

    def _dispatch(self, request: dict[str, object], *, disconnected: Callable[[], bool] | None = None) -> object:
        action = request["action"]
        if action == "arm":
            self.arm(cast(str, request["operation_id"]), cast(str, request["phase"]))
            return None
        if action == "arm_match":
            self.arm_match(cast(str, request["barrier_id"]), cast(str, request["phase"]), cast(dict[str, object], request["details"]))
            return None
        if action == "acknowledged_match":
            return self.acknowledged_match(cast(str, request["barrier_id"]))
        if action == "release_match":
            barrier = self._phase_matches[cast(str, request["barrier_id"])].barrier
            barrier.disconnect = request.get("disconnect") is True
            barrier.released.set()
            return None
        if action == "acknowledged":
            self.acknowledged(
                cast(str, request["operation_id"]), cast(str, request["phase"]),
                timeout=cast(float, request.get("timeout", 30)),
            )
            return None
        if action == "release":
            self.release(cast(str, request["operation_id"]), cast(str, request["phase"]))
            return None
        if action == "plan_responses":
            from app.testing.model_stream import build_cassette, responses_frames

            model = cast(str, request["model"])
            responses = cast(list[list[dict[str, object]]], request["outputs"])
            interactions = [build_cassette(
                asset_id="planned-responses", model=model, url=cast(str, request["url"]), protocol="openai_responses_sse",
                frames=responses_frames(response_id=f"resp-{index}", model=model, output=output),
            ).raw["interactions"][0] for index, output in enumerate(responses)]
            return self.plan_model_calls(
                cast(str, request["session_id"]), cast(str, request["thread_id"]),
                [{**interaction, "protocol": "openai_responses_sse"} for interaction in interactions],
            )
        if action == "plan_chat":
            from app.testing.model_stream import build_cassette, chat_completion_frames

            model = cast(str, request.get("model", "fixture-chat"))
            interactions = [build_cassette(
                asset_id="planned-chat", model=cast(str, response.get("model", model)),
                url=cast(str, request.get("url", "https://provider.invalid/v1/chat/completions")),
                status=cast(int, response.get("status", 200)),
                frames=chat_completion_frames(
                    response_id=cast(str, response["response_id"]), model=cast(str, response.get("model", model)),
                    deltas=cast(list[dict[str, object]], response["deltas"]),
                    finish_reason=cast(str, response["finish_reason"]),
                    usage=cast(dict[str, object] | None, response.get("usage")),
                ),
            ).raw["interactions"][0] for response in cast(list[dict[str, object]], request["responses"])]
            return self.plan_model_calls(
                cast(str, request["session_id"]), cast(str, request["thread_id"]), interactions,
                origins=cast(list[str] | None, request.get("origins")),
            )
        if action == "plan_model":
            return self.plan_model_calls(cast(str, request["session_id"]), cast(str, request["thread_id"]), cast(list[dict[str, object]], request["interactions"]))
        if action == "next_uuid":
            return self.next_uuid(cast(str, request["namespace"]), cast(int, request.get("offset", 0)))
        if action == "process":
            return self._process_controls[cast(str, request["name"])](cast(str, request["operation"]))
        if action == "events":
            with self._condition:
                return list(self.events)
        if action == "read_directory":
            root = self._trace_roots[cast(str, request["name"])]
            requested = root / cast(str, request["relative_path"])
            parent = requested.parent.resolve(strict=True)
            if not parent.is_relative_to(root):
                raise ValueError("只读目录路径不属于当前 pytest fixture")
            # 只允许已存在父目录下的叶目录未物化；断链、文件或损坏路径仍报错。
            with os.scandir(parent) as entries:
                if not any(entry.name == requested.name for entry in entries):
                    return None
            path = requested.resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_dir():
                raise ValueError("只读目录路径不属于当前 pytest fixture 的目录")
            return sorted(entry.name for entry in path.iterdir())
        if action in {"read_sql", "read_assemblies", "read_canonical_items"}:
            root = self._trace_roots[cast(str, request["name"])]
            path = (root / cast(str, request["relative_path"])).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError("只读 trace 路径不属于当前 pytest fixture")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.execute("PRAGMA query_only=ON")
                if action == "read_canonical_items":
                    item_ids = cast(list[str], request["item_ids"])
                    if len(set(item_ids)) != len(item_ids):
                        raise ValueError("canonical 原件读取不能重复 item_id")
                    if not item_ids:
                        return []
                    placeholders = ",".join("?" for _ in item_ids)
                    rows = connection.execute(
                        "SELECT item_id,jsonl_offset,jsonl_length FROM item_catalog "
                        f"WHERE item_id IN ({placeholders}) ORDER BY item_sequence", item_ids,
                    ).fetchall()
                    if len(rows) != len(item_ids):
                        raise LookupError("冻结 canonical item 不完整")
                    result: list[dict[str, object]] = []
                    with path.with_name("rollout.jsonl").open("rb") as stream:
                        for item_id, offset, length in rows:
                            stream.seek(offset)
                            value = stream.read(length)
                            if len(value) != length or json.loads(value)["item_id"] != item_id:
                                raise ValueError("canonical 原件 offset/identity 不一致")
                            result.append({"bytes": value.decode("utf-8")})
                    return result
                if action == "read_assemblies":
                    from app.services.infrastructure.rollout_context.assembly.content_store import (
                        load_snapshot,
                    )

                    # 同一只读快照展开冻结引用；浏览器不维护第二套DAG解码器。
                    connection.execute("BEGIN")
                    result = []
                    for call in cast(list[str], request["model_call_ids"]):
                        row = connection.execute(
                            "SELECT snapshot_json FROM context_assemblies "
                            "WHERE session_id=? AND thread_id=? AND model_call_id=? "
                            "AND status IN ('sealed','terminal')",
                            (request["session_id"], request["thread_id"], call),
                        ).fetchone()
                        if row is None:
                            raise LookupError(f"当前SessionThread缺少sealed assembly: {call}")
                        result.append({"call": call, "bytes": row[0].hex(), "snapshot": load_snapshot(connection, row[0])})
                    return result
                query = cast(str, request["query"])
                if not query.lstrip().upper().startswith(("SELECT ", "WITH ")):
                    raise ValueError("只读 trace 只接受 SELECT")
                connection.row_factory = sqlite3.Row
                return [dict(row) for row in connection.execute(query, cast(list[object], request.get("parameters", [])))]
        if action == "advance_residency":
            self.advance_residency(cast(float, request["seconds"]))
            return None
        if action == "advance_wait":
            self.advance_wait(cast(float, request["seconds"]), change_origin=bool(request.get("change_origin", False)))
            return None
        if action == "identifier_date":
            self.set_identifier_date(datetime.fromisoformat(cast(str, request["utc"])))
            return None
        if action == "phase":
            key = (cast(str, request["operation_id"]), cast(str, request["phase"]))
            with self._condition:
                event = {"operation_id": key[0], "phase": key[1], "pid": request["pid"], "at": time.monotonic()}
                if request.get("details") is not None:
                    event["details"] = request["details"]
                self.events.append(event)
                barrier = self._barriers.get(key)
                details = cast(dict[str, object], request.get("details") or {})
                matches = [match for match in self._phase_matches.values()
                           if match.phase == key[1] and not match.barrier.released.is_set()
                           and (match.barrier.event is None or match.barrier.event["operation_id"] == key[0])
                           and all(name in details and details[name] == value for name, value in match.details.items())]
                if len(matches) > 1 or (matches and barrier is not None):
                    raise RuntimeError(f"phase barrier 选择串扰: {key}")
                if matches:
                    barrier = matches[0].barrier
                    barrier.event = dict(event)
                if barrier is not None:
                    barrier.acknowledged.set()
            if barrier is not None and not barrier.released.wait(1200):
                raise TimeoutError(f"pytest 未释放 phase: {key}")
            return "disconnect" if barrier is not None and barrier.disconnect else None
        with self._condition:
            if action == "identifier":
                namespace = cast(str, request["namespace"])
                ordinal = self._counters.get(namespace, 0)
                if planned := self._planned_origins.get(namespace):
                    origin = request.get("origin")
                    index = next((i for i, (kind, _) in enumerate(planned) if kind == origin), None)
                    if index is None:
                        raise ValueError(f"未登记的并发模型调用来源: {origin}")
                    _, assigned = planned.pop(index)
                    if not planned:
                        del self._planned_origins[namespace]
                else:
                    assigned = ordinal
                self._counters[namespace] = ordinal + 1
                epoch = request.get("epoch_ms")
                return deterministic_uuid7(namespace, assigned, self._id_epoch_ms if epoch is None else cast(int, epoch))
            if action == "clock":
                return {"residency_seconds": self._residency_seconds, "wait_ns": self._wait_ns, "wait_utc": self._wait_utc.isoformat(), "origin": self._origin}
            if action == "deadline":
                deadline = cast(int, request["deadline_ns"])
                origin = request["origin"]
                while not self._stopped and origin == self._origin and self._wait_ns < deadline:
                    if disconnected is not None and disconnected():
                        return None
                    self._condition.wait(timeout=1)
                return None
        raise ValueError(f"未知外置控制操作: {action!r}")


class ControlConnection:
    """同步请求仍逐条往返，连接随创建它的线程或控制端口对象释放。"""

    def __init__(self, address: dict[str, object], timeout: int = 30) -> None:
        self.pid = os.getpid()
        self._address = address
        with ExitStack() as cleanup:
            self._socket = cleanup.enter_context(socket.create_connection(
                (cast(str, address["host"]), cast(int, address["port"])), timeout=timeout,
            ))
            self._reader = cleanup.enter_context(self._socket.makefile("rb"))
            self.close = weakref.finalize(self, cleanup.pop_all().close)

    def request(self, payload: dict[str, object]) -> object:
        self._socket.sendall(json.dumps({**payload, "token": self._address["token"], "pid": self.pid}).encode() + b"\n")
        result = json.loads(self._reader.readline())
        if "error" in result:
            raise RuntimeError(result["error"])
        return result["value"]


def control_request(address: dict[str, object], payload: dict[str, object]) -> object:
    timeout = 1200 if payload.get("action") in {"phase", "process"} else 30
    with closing(ControlConnection(address, timeout)) as connection:
        return connection.request(payload)
