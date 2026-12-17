"""已经核实的字节来源与有界顺序接收。"""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.core.filesystem import native_io_path
from app.core.shielded_cleanup import run_sync_shielded


class UploadIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True)
class VerifiedFile:
    source: Path | BinaryIO
    size: int
    sha256: str

    @classmethod
    def inspect_source(cls, path: Path, *, limit: int) -> VerifiedFile:
        digest = hashlib.sha256()
        size = 0
        with native_io_path(path).open("rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > limit:
                raise ValueError(f"源文件超过字节上限：{limit}")
            while chunk := stream.read(256 * 1024):
                size += len(chunk)
                if size > limit:
                    raise ValueError(f"源文件超过字节上限：{limit}")
                digest.update(chunk)
            after = os.fstat(stream.fileno())
            if size != before.st_size or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise UploadIntegrityError("核实期间源文件发生变化")
        return cls(path, size, digest.hexdigest())


async def receive_stream(chunks: AsyncIterator[bytes], target: BinaryIO, *, limit: int) -> VerifiedFile:
    digest = hashlib.sha256()
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if size > limit:
            raise ValueError(f"文件超过 {limit // (1024 * 1024)} MiB 限制")
        digest.update(chunk)
        await run_sync_shielded(target.write, chunk)
    await run_sync_shielded(target.seek, 0)
    return VerifiedFile(target, size, digest.hexdigest())
