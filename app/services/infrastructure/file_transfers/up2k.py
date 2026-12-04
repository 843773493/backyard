"""固定 up2k 协议和私有分片数据处理。"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.core.atomic_fs import native_io_path
from app.core.shielded_cleanup import run_sync_shielded
from app.services.infrastructure.file_transfers.content import (
    UploadIntegrityError,
    VerifiedFile,
)

PRIVATE_WIRE_NAME = "payload"
PRIVATE_PART_NAME = f".{PRIVATE_WIRE_NAME}.PARTIAL"
# 有界分片接收和全量核实可以使用较长的等待期限。
UPLOAD_LONG_REQUEST_SECONDS = 300.0


class UploadUpstreamError(RuntimeError):
    pass


def upload_chunk_size(size: int) -> int:
    # Copyparty 1.20.28 up2k_chunksize，传输入口与浏览器使用同一个上限。
    chunk, step = 1024 * 1024, 512 * 1024
    while True:
        for multiplier in (1, 2):
            count = (size + chunk - 1) // chunk
            if count <= 256 or (chunk >= 32 * 1024 * 1024 and count <= 4096):
                return chunk
            chunk += step
            step *= multiplier


def _wire_digest(value: bytes) -> str:
    return base64.urlsafe_b64encode(value[:33]).decode("ascii")


def wire_chunk_hash(raw: bytes) -> str:
    return _wire_digest(hashlib.sha512(raw).digest())


@dataclass(frozen=True)
class UploadPart:
    transfer_id: str
    directory: Path
    size: int
    hashes: Sequence[str]

    @property
    def path(self) -> Path:
        return self.directory / PRIVATE_WIRE_NAME

    @property
    def wire_directory(self) -> str:
        return f"/stage/{self.transfer_id}/parts/{self.directory.name}/"

    def verify(self) -> VerifiedFile:
        sha256 = hashlib.sha256()
        chunk_size = upload_chunk_size(self.size)
        # Windows 的文件同步要求可写描述符，校验和同步共用该文件身份。
        with native_io_path(self.path).open("r+b") as stream:
            before = os.fstat(stream.fileno())
            remaining = self.size
            for expected in self.hashes:
                width = min(chunk_size, remaining)
                digest = hashlib.sha512()
                while width:
                    raw = stream.read(min(256 * 1024, width))
                    if not raw:
                        raise UploadIntegrityError("已接收文件的分片内容被截断")
                    digest.update(raw)
                    sha256.update(raw)
                    width -= len(raw)
                    remaining -= len(raw)
                if _wire_digest(digest.digest()) != expected:
                    raise UploadIntegrityError("已接收文件的分片内容校验失败")
            after = os.fstat(stream.fileno())
            if remaining or stream.read(1) or before.st_size != self.size or before.st_mtime_ns != after.st_mtime_ns:
                raise UploadIntegrityError("已接收文件的长度或版本发生变化")
            os.fsync(stream.fileno())
        return VerifiedFile(self.path, self.size, sha256.hexdigest())


class Up2kEndpoint:
    def __init__(self, url: str, password: str, request_id: str) -> None:
        base = httpx.URL(url)
        if (base.scheme != "http" or base.host != "127.0.0.1" or base.port is None
                or base.path != "/" or base.userinfo or base.query or base.fragment):
            raise ValueError("私有文件接收地址不是预期的本机监听")
        self.base = base
        self.headers = {"PW": password, "X-Request-ID": request_id}

    async def _post(
        self, path: str, *, content=None, json=None, headers=None,
        query: bytes | None = None, allowed_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=55) as client:
                response = await client.post(self.base.copy_with(path=path, query=query), content=content, json=json,
                                             headers={**self.headers, **(headers or {})})
        except httpx.TransportError as error:
            raise UploadUpstreamError("私有文件接收连接中断") from error
        if not response.is_success and response.status_code not in allowed_status:
            raise UploadUpstreamError(f"私有文件接收拒绝请求 (HTTP {response.status_code})")
        return response

    async def handshake(self, part: UploadPart, *, recover_conflict: bool = True) -> tuple[str | None, list[str]]:
        native_io_path(part.directory).mkdir(parents=True, exist_ok=True)
        path = part.wire_directory
        response = await self._post(path, json={
            "name": PRIVATE_WIRE_NAME, "hash": list(part.hashes),
            "size": part.size, "lmod": 1, "replace": "skip",
        }, allowed_status=(409,))
        if response.status_code == 409:
            if not recover_conflict:
                raise UploadUpstreamError("新建的私有接收目录出现同名冲突")
            # 上游快照可能落后。只有此任务的定稿通过校验才可复用。
            await run_sync_shielded(part.verify)
            return None, []
        data = response.json()
        pending, handle = data.get("hash"), data.get("wark")
        if (data.get("purl") != path or data.get("name") != PRIVATE_WIRE_NAME
                or data.get("size") != part.size
                or not isinstance(handle, str) or re.fullmatch(r"#[A-Za-z0-9_-]{43}", handle) is None
                or not isinstance(pending, list) or any(item not in part.hashes for item in pending)):
            raise UploadUpstreamError("私有文件接收回执与已登记的清单或路径不一致")
        return handle, list(dict.fromkeys(pending))

    async def chunk(self, part: UploadPart, handle: str, chunk_hash: str, length: int, body: AsyncIterator[bytes]) -> None:
        chunk_size = upload_chunk_size(part.size)
        offset = part.hashes.index(chunk_hash) * chunk_size
        if length != min(chunk_size, part.size - offset):
            raise ValueError("分片长度与已登记清单不符")

        async def bounded_body() -> AsyncIterator[bytes]:
            remaining = length
            async for data in body:
                remaining -= len(data)
                if remaining < 0:
                    raise ValueError("分片正文超过已登记长度")
                yield data
            if remaining:
                raise ValueError("分片正文短于已登记长度")

        await self._post(part.wire_directory, content=bounded_body(),
                         headers={"Content-Type": "application/octet-stream", "Content-Length": str(length),
                                  "X-Up2k-Hash": chunk_hash, "X-Up2k-Wark": handle})

    async def unpost(self, part: UploadPart) -> None:
        # 最后一片可能已落盘但回执丢失，定稿由暂存持有方回收。
        if not native_io_path(part.directory / PRIVATE_PART_NAME).is_file():
            return
        path = part.wire_directory + PRIVATE_WIRE_NAME
        response = await self._post(path, json=[path.lstrip("/")], query=b"delete&unpost&lim=1", allowed_status=(400, 404))
        # 上游重启后可能没有恢复分片记录。明确的不存在回执允许回收残留。
        if response.is_success and response.text.startswith("deleted 1 files"):
            return
        if response.status_code in (400, 404) and "file not found" in response.text:
            return
        raise UploadUpstreamError("未确认私有接收端已撤销未完成文件")
