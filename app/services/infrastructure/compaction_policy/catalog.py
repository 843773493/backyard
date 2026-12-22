"""压缩策略目录的同合同解析与无凭据主动获取。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

import httpx

from .models import CatalogDocument, TrustedCatalogSource, stable_digest


class CatalogFetchError(RuntimeError):
    """受信目录获取失败；不携带响应正文或请求凭据。"""


@dataclass(frozen=True, slots=True)
class LoadedCatalog:
    document: CatalogDocument
    content_hash: str
    canonical_json: str


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"压缩策略目录包含重复字段: {key}")
        result[key] = value
    return result


def load_catalog_bytes(content: bytes) -> LoadedCatalog:
    try:
        decoded = content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("压缩策略目录必须是 UTF-8 JSON") from error
    try:
        json.loads(decoded, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as error:
        raise ValueError("压缩策略目录不是有效 JSON") from error
    # JSON 数组是 tuple 字段的合法 wire 表达；model_validate_json 保留这项
    # JSON 语义，避免 strict Python 校验把它误当成非法 list。
    document = CatalogDocument.model_validate_json(decoded, strict=True)
    canonical = json.dumps(
        document.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return LoadedCatalog(
        document=document,
        content_hash=stable_digest(
            "backyard.compaction.catalog-content.v1",
            json.loads(canonical),
        ),
        canonical_json=canonical,
    )


def load_builtin_catalog() -> LoadedCatalog:
    content = files(__package__).joinpath("builtin_catalog.json").read_bytes()
    return load_catalog_bytes(content)


async def fetch_catalog(
    source: TrustedCatalogSource,
    *,
    client: httpx.AsyncClient,
) -> LoadedCatalog:
    """使用调用方现有网络 client 的 transport，发送不继承凭据的单次 GET。"""

    request = httpx.Request(
        "GET",
        source.url,
        headers={"Accept": "application/json"},
        extensions={"timeout": httpx.Timeout(source.timeout_seconds).as_dict()},
    )
    response: httpx.Response | None = None
    try:
        async with asyncio.timeout(source.timeout_seconds):
            response = await client.send(
                request,
                stream=True,
                auth=None,
                follow_redirects=False,
            )
            if response.status_code != 200:
                raise CatalogFetchError(
                    "压缩策略目录只接受完整 HTTP 200: "
                    f"source_id={source.source_id}, status={response.status_code}"
                )
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > source.max_bytes:
                    raise CatalogFetchError(
                        "压缩策略目录正文超过来源字节上限: "
                        f"source_id={source.source_id}, max_bytes={source.max_bytes}"
                    )
                content.extend(chunk)
    except TimeoutError as error:
        raise CatalogFetchError(
            f"压缩策略目录获取超时: source_id={source.source_id}"
        ) from error
    except httpx.HTTPError as error:
        raise CatalogFetchError(
            "压缩策略目录网络失败: "
            f"source_id={source.source_id}, error={type(error).__name__}"
        ) from error
    finally:
        if response is not None:
            await response.aclose()
    return load_catalog_bytes(bytes(content))


__all__ = [
    "CatalogFetchError",
    "LoadedCatalog",
    "fetch_catalog",
    "load_builtin_catalog",
    "load_catalog_bytes",
]
