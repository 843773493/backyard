from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from app.gateway.runtime import log_stream


@pytest.fixture
def observed_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "backend.log"
    path.write_text("初始\n", encoding="utf-8")
    changes: asyncio.Queue[None] = asyncio.Queue()
    started = asyncio.Event()
    counts = {"watchers": 0, "reads": 0, "stopped": 0}
    original_open = log_stream.open_runtime_log

    async def watch(*_args, stop_event, **_kwargs):
        counts["watchers"] += 1
        started.set()
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(changes.get(), 0.01)
            except TimeoutError:
                continue
            yield set()
        counts["stopped"] += 1

    @asynccontextmanager
    async def owner():
        async with log_stream.RuntimeLogStreams().lifespan() as streams:
            yield streams

    def read(log_path):
        counts["reads"] += 1
        return original_open(log_path)

    monkeypatch.setattr(log_stream, "awatch", watch)
    monkeypatch.setattr(log_stream, "open_runtime_log", read)
    return path, changes, started, counts, owner


async def test_two_clients_share_file_observation_and_close_independently(observed_log):
    path, changes, started, counts, owner = observed_log
    async with owner() as streams:
        first, second = streams.stream(path), streams.stream(path)
        assert (await anext(first)).text == "初始\n"
        assert (await anext(second)).text == "初始\n"
        await started.wait()
        assert counts == {"watchers": 1, "reads": 1, "stopped": 0}
        with path.open("a", encoding="utf-8") as file:
            file.write("新增\n")
        changes.put_nowait(None)
        frames = await asyncio.wait_for(asyncio.gather(anext(first), anext(second)), 2)
        assert [(frame.mode, frame.text) for frame in frames] == [("append", "新增\n")] * 2
        assert counts == {"watchers": 1, "reads": 2, "stopped": 0}
        await first.aclose()
        with path.open("a", encoding="utf-8") as file:
            file.write("单端继续\n")
        changes.put_nowait(None)
        assert (await asyncio.wait_for(anext(second), 2)).text == "单端继续\n"
        restored = streams.stream(path)
        assert (await anext(restored)).text == "初始\n新增\n单端继续\n"
        assert counts == {"watchers": 1, "reads": 3, "stopped": 0}
        await restored.aclose()
        await second.aclose()
        assert counts["stopped"] == 1
        assert not streams._sources


async def test_utf8_append_and_rotation_restore_bounded_snapshot(observed_log):
    path, changes, started, _, owner = observed_log
    async with owner() as streams:
        stream = streams.stream(path)
        await anext(stream)
        await started.wait()
        encoded = "😀".encode()
        with path.open("ab") as file:
            file.write(encoded[:2])
        changes.put_nowait(None)
        assert (await asyncio.wait_for(anext(stream), 2)).text == ""
        with path.open("ab") as file:
            file.write(encoded[2:] + b"\n")
        changes.put_nowait(None)
        assert (await asyncio.wait_for(anext(stream), 2)).text == "😀\n"
        path.rename(path.with_suffix(".old"))
        path.write_text("轮转后\n" * 400, encoding="utf-8")
        changes.put_nowait(None)
        rotated = await asyncio.wait_for(anext(stream), 2)
        assert rotated.mode == "snapshot"
        restored = streams.stream(path)
        snapshot = await anext(restored)
        assert snapshot.text == "轮转后\n" * 300
        assert snapshot.truncated
        await restored.aclose()
        await stream.aclose()


async def test_source_failure_reaches_slow_client_after_notification_overflow(observed_log):
    path, changes, started, _, owner = observed_log
    async with owner() as streams:
        slow, active = streams.stream(path), streams.stream(path)
        await anext(slow)
        await anext(active)
        await started.wait()
        # 活跃端逐条消费，慢端积满有界队列；真实文件读取失败必须传递给两端。
        for index in range(18):
            with path.open("a", encoding="utf-8") as file:
                file.write(f"{index}\n")
            changes.put_nowait(None)
            assert (await asyncio.wait_for(anext(active), 2)).mode == "append"
        path.unlink()
        changes.put_nowait(None)
        with pytest.raises(FileNotFoundError):
            await asyncio.wait_for(anext(active), 2)
        with pytest.raises(FileNotFoundError):
            await asyncio.wait_for(anext(slow), 2)
        assert not streams._sources
