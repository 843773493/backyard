"""每个测试文件单独限制录制容量。只在装具和用例全部结算后发布。"""

from __future__ import annotations

import json
import re
import time
from hashlib import sha256
from typing import Protocol
from uuid import uuid4

import portalocker
import pytest

from app.core.filesystem import atomic_write
from tests.harness.python.run_context import TestRunContext


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def _digest(value: object) -> str:
    return sha256(_encode(value)).hexdigest()


class ScenarioCache:
    """只存已由协议 owner 核验的合成输入资产，清单不保存指令和业务断言。"""

    def __init__(
        self, context: TestRunContext, *, nodes: tuple[str, ...], dependencies: frozenset[str],
        inputs: object, max_bytes: int = 256 * 1024 * 1024,
    ):
        if not nodes or not dependencies:
            raise ValueError("录制场景缺少节点或依赖")
        self.root = context.output_root / "upstream"
        self.index = self.root / "index.json"
        self.lock = portalocker.Lock(context.output_root / "runtime/upstream.lock", timeout=60)
        self.max_bytes = max_bytes
        self.dependencies = sorted(dependencies)
        self.key = _digest([nodes, self.dependencies])
        self.inputs = _digest(inputs)
        self.digest: str | None = None
        (context.output_root / "runtime").mkdir(parents=True, exist_ok=True)
        with self.lock:
            self._generation = self._entries().get(self.key, {}).get("generation")

    def _entries(self) -> dict:
        if not self.index.exists():
            return {}
        index = json.loads(self.index.read_bytes())
        if index.get("schema_version") != 1 or not isinstance(index.get("entries"), dict):
            raise ValueError("本机上游录制清单版本无效")
        return index["entries"]

    def _blob(self, digest: str):
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("上游录制摘要格式错误")
        return self.root / "objects" / digest

    def read(self) -> tuple[dict[str, bytes], int | None]:
        # 锁内按摘要读取完整快照，之后只消费独立内存或本次 runtime 的副本。
        with self.lock:
            entries = self._entries()
            selected = entries.get(self.key)
            if not selected:
                raise FileNotFoundError("未找到本机录制，请先显式 --upstream=record")
            manifest = selected["manifest"]
            if (_digest(manifest) != selected["digest"] or manifest.get("schema_version") != 1
                    or manifest["inputs"] != self.inputs or manifest["dependencies"] != self.dependencies
                    or manifest["key"] != self.key or not manifest["assets"]):
                raise ValueError("录制清单、当前指令、模板或依赖不匹配")
            result = {}
            for name, digest in manifest["assets"].items():
                data = self._blob(digest).read_bytes()
                if sha256(data).hexdigest() != digest:
                    raise ValueError("本机录制资产摘要不匹配")
                result[name] = data
            self.digest = selected["digest"]
            selected["used_at"] = time.time_ns()
            atomic_write(self.index, _encode({"schema_version": 1, "entries": entries}))
            return result, manifest["seed"]

    def publish(self, assets: dict[str, bytes], *, seed: int | None = None) -> str:
        if not assets or (seed is not None and type(seed) is not int):
            raise ValueError("录制资产不能为空，种子只允许整数")
        hashes = {name: sha256(data).hexdigest() for name, data in assets.items()}
        objects = {hashes[name]: data for name, data in assets.items()}
        manifest = {
            "schema_version": 1, "key": self.key, "dependencies": self.dependencies,
            "inputs": self.inputs, "seed": seed, "assets": hashes,
        }
        digest = _digest(manifest)
        with self.lock:
            entries = self._entries()
            if entries.get(self.key, {}).get("generation") != self._generation:
                raise RuntimeError("本场景已有新录制，拒绝过期发布")
            entries[self.key] = {
                "generation": uuid4().hex, "used_at": time.time_ns(), "manifest": manifest, "digest": digest,
            }
            # 先核算所有引用，不能为一份无法容纳的候选删除旧录制。
            while True:
                referenced = {value for entry in entries.values() for value in entry["manifest"]["assets"].values()}
                encoded = _encode({"schema_version": 1, "entries": entries})
                size = len(encoded) + sum(
                    len(objects[key]) if key in objects else self._blob(key).stat().st_size for key in referenced
                )
                if size <= self.max_bytes:
                    break
                if len(entries) == 1:
                    raise ValueError("本次录制超出测试文件容量限制")
                oldest = min(entries.keys() - {self.key}, key=lambda key: entries[key]["used_at"])
                del entries[oldest]
            for key, data in objects.items():
                path = self._blob(key)
                if path.is_file():
                    if sha256(path.read_bytes()).hexdigest() != key:
                        raise ValueError("已有录制对象损坏")
                else:
                    atomic_write(path, data)
            atomic_write(self.index, encoded)
            self.digest = digest
            for path in (self.root / "objects").iterdir():
                if re.fullmatch("[0-9a-f]{64}", path.name) and path.name not in referenced:
                    path.unlink()
        return digest


class Recording(Protocol):
    cache: ScenarioCache | None

    def receipt(self) -> dict: ...

    def publish(self, receipt: dict) -> None: ...


_RECORDINGS = pytest.StashKey[dict[tuple[str, ...], Recording]]()


def register_recording(config: pytest.Config, nodes: tuple[str, ...], recording: Recording) -> None:
    recordings = config.stash.setdefault(_RECORDINGS, {})
    if not nodes or any(set(nodes).intersection(existing) for existing in recordings):
        raise ValueError("同一场景必须由一个装具统一结算所有上游")
    recordings[nodes] = recording


def settle_recordings(session: pytest.Session, nodes: list) -> None:
    recordings = session.config.stash.get(_RECORDINGS, {})
    if not recordings or session.exitstatus not in {0, 1}:
        return
    by_id = {node.node_id: node for node in nodes}
    for selected, recording in recordings.items():
        passed = all(key in by_id and by_id[key].receipt["status"] == "passed" for key in selected)
        receipt = {}
        try:
            receipt = recording.receipt()
            if not passed:
                receipt.update(accepted=False, error="business_incomplete")
            elif receipt["accepted"] and receipt["mode"] == "record":
                recording.publish(receipt)
        except Exception as error:  # noqa: BLE001 — 暂存或发布失败不能重发，保留已经核实的发送事实。
            receipt.update(accepted=False, error=type(error).__name__)
        receipt["manifest"] = recording.cache.digest if recording.cache else None
        if passed and not receipt["accepted"]:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            reporter = session.config.pluginmanager.getplugin("terminalreporter")
            if reporter:
                reporter.write_line(f"上游录制验收失败 {selected}，请检查本次收据", red=True)
        for key in selected:
            if key not in by_id:
                continue
            node = by_id[key]
            node.receipt["upstream"] = receipt
            if passed and not receipt["accepted"]:
                node.receipt.update(status="failed", business_status="passed")
            node.save()
