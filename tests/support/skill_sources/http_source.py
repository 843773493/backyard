"""Skill 来源的 HTTP 响应、缓存观测及工作区配置重载。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests.support.http_server import running_http_server
from tests.support.ports import integration_ports_for_file
from tests.support.skill_sources.model_replay import FRONTMATTER


@dataclass
class HttpSkillServer:
    url: str
    body: bytes = (FRONTMATTER + "共享网络初始正文 Ω\n").encode()
    etag: str = '"initial"'
    variants: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    requests: list[dict[str, str]] = field(default_factory=list)


@pytest.fixture
def http_skill_server(request: pytest.FixtureRequest) -> Iterator[HttpSkillServer]:
    port = integration_ports_for_file(Path(request.node.fspath)).port(14)
    state = HttpSkillServer(f"http://127.0.0.1:{port}/private/SKILL.md")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            state.requests.append(dict(self.headers))
            body, etag = state.variants.get(self.path, (state.body, state.etag))
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", "Mon, 26 Oct 2026 10:00:00 GMT")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            pass  # 来源请求以结构化事实留在本测试收据中。

    with running_http_server(ThreadingHTTPServer(("127.0.0.1", port), Handler)):
        yield state


async def _reload(client: httpx.AsyncClient, path: Path, config: dict) -> dict:
    before = (await client.get("/api/v1/config/reload-status")).json()["data"]
    candidate = path.with_suffix(".candidate")
    candidate.write_text(json.dumps(config, ensure_ascii=False))
    candidate.replace(path)
    async with asyncio.timeout(10):
        while True:
            reply = await client.get("/api/v1/config/reload-status")
            assert reply.status_code == 200, reply.text
            assert reply.headers["X-Request-ID"] == reply.json()["request_id"]
            status = reply.json()["data"]
            if status["revision"] != before["revision"]:
                assert status["healthy"] and status["state"] == "active" and not status["restart_required"], status
                assert not status["deferred_paths"]
                return status
            await asyncio.sleep(0.05)
