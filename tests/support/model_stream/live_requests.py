"""仅在显式选择的真实上游测试进程中核对 HTTPX 实收，保留摘要和判定，不保留正文或请求头。"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from time import monotonic_ns
from typing import Literal

import httpx

from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.serialization import normalize_wire_request
from app.testing.model_stream.context import current_model_call_identity

_ROOT = "BACKYARD_E2E_LIVE_REQUESTS"


def live_composition(
    artifacts_dir: Path, *, target: Literal["backend", "gateway", "oauth"] = "backend",
) -> tuple[str, dict[str, str]]:
    root = artifacts_dir / "live-requests"
    root.mkdir(parents=True, exist_ok=True)
    return f"{__name__}:create_{target}_app", {_ROOT: str(root.resolve())}


def read_live_requests(artifacts_dir: Path, model_call_id: str) -> list[dict]:
    paths = sorted((artifacts_dir / "live-requests").glob(f"{model_call_id}-*.json"))
    assert paths, f"模型调用 {model_call_id} 没有 HTTPX 实收证据"
    rows = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    assert all(row["identity"]["model_call_id"] == model_call_id for row in rows)
    return rows


def provider_inputs(body: Mapping[str, object]) -> dict[str, object]:
    """普通派发只从持久选集恢复输入和工具，不给未封存的可选参数补值。"""
    return {key: body[key] for key in ("messages", "input", "instructions", "system", "tools") if key in body}


def _has_provider_part_id(value: object) -> bool:
    if isinstance(value, dict):
        return "provider_part_id" in value or any(map(_has_provider_part_id, value.values()))
    return isinstance(value, list) and any(map(_has_provider_part_id, value))


def _receive(request: httpx.Request) -> None:
    if request.method != "POST":
        return
    identity = current_model_call_identity()
    body = json.loads(request.content)
    receipt = {
        "identity": identity.to_dict(),
        "wire_sha256": sha256_jcs(normalize_wire_request(body)),
        "inputs_sha256": sha256_jcs(provider_inputs(body)),
        "wire_bytes": len(request.content),
        "has_prompt_cache_key": "prompt_cache_key" in body,
        "has_provider_part_id": _has_provider_part_id(body),
        "session_header_matches": request.headers.get("session_id") == identity.session_id,
    }
    path = Path(os.environ[_ROOT]) / f"{identity.model_call_id}-{monotonic_ns():020}.json"
    with path.open("x", encoding="utf-8") as output:
        json.dump(receipt, output)


def create_backend_app():
    from app.agents.providers import provider_http_client as provider
    from app.main import app

    # 沿用实际 SDK 的同步和异步 HTTPX 发送钩子，保留原计量和代理路由。
    send, send_async = provider.observe_send, provider.observe_async_send

    def observe(request: httpx.Request) -> None:
        _receive(request)
        send(request)

    async def observe_async(request: httpx.Request) -> None:
        _receive(request)
        await send_async(request)

    provider.observe_send = observe
    provider.observe_async_send = observe_async
    return app


def create_oauth_app():
    from app.agents.providers import openai_responses

    app = create_backend_app()
    terminal = openai_responses.record_upstream_response

    def observe_terminal(response: object) -> None:
        # SDK 已解码的 terminal 交给产品前只核对缓存键，不把回显写入测试产物。
        identity = current_model_call_identity()
        key = (response.get("prompt_cache_key") if isinstance(response, dict)
               else getattr(response, "prompt_cache_key", None))
        path = Path(os.environ[_ROOT]) / f"{identity.model_call_id}.cache"
        path.write_text(json.dumps(key == identity.session_id), encoding="utf-8")
        terminal(response)

    openai_responses.record_upstream_response = observe_terminal
    return app


def create_gateway_app():
    from app.gateway.runtime import local_workspace
    from app.gateway.runtime.workspace_process import start_local_backend_process

    local_workspace.start_local_backend_process = partial(
        start_local_backend_process, asgi_app=f"{__name__}:create_backend_app",
    )
    from app.gateway.main import app

    return app
