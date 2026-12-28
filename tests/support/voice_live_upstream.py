"""真实语音工作台验收的隔离凭据和连接证据。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import patch

import httpx
import pytest
from dotenv import dotenv_values

from app.core.filesystem import atomic_write_private
from app.runtime.network_proxy import ProxyRoutes
from configs.network import EnvironmentProxy
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream import UpstreamSelection
from tests.harness.python.upstream_assets import ScenarioCache, register_recording
from tests.support.model_stream.config import (
    ModelStreamRecording,
    prepare_e2e_model_stream_config,
)
from tests.support.processes import gateway, workspace

_OPENAI = httpx.URL("https://api.openai.com/v1")
_PROXY_NAMES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
_CONNECT = re.compile(
    rb'\bconnect\(.*sa_family=AF_INET6?, sin6?_port=htons\((\d+)\).*?'
    rb'(?:inet_addr\("([^"]+)"\)|inet_pton\(AF_INET6, "([^"]+)")',
)


def voice_proxy(routes: ProxyRoutes, target: httpx.URL) -> httpx.Proxy:
    """服务端 WSS 附接和 HTTPS 请求共用原 HTTPS 路由。"""
    proxy = routes.proxy_for(target.copy_with(scheme="https"))
    if proxy is None:
        raise ValueError("真实语音验收需要有效的 HTTPS 代理，检查 HTTPS_PROXY、ALL_PROXY 与 NO_PROXY")
    return proxy


@contextmanager
def isolated_voice_credentials(
    source: Path, home: Path, *, upstream: httpx.URL = _OPENAI,
) -> Iterator[ProxyRoutes]:
    try:
        values = dotenv_values(source, interpolate=False) if source.is_file() else {}
    except (OSError, UnicodeError):
        raise ValueError("无法读取真实语音验收的环境文件") from None
    if not values.get("OPENAI_API_KEY"):
        raise ValueError("真实语音验收需要在仓库根 .env 配置 OPENAI_API_KEY")
    forwarded = {key: value for key, value in values.items() if value is not None and (
        key == "OPENAI_API_KEY" or key.casefold() in _PROXY_NAMES
    )}
    bypass = dict.fromkeys(
        target.strip() for key, value in forwarded.items() if key.casefold() == "no_proxy"
        for target in value.split(",") if target.strip()
    )
    bypass.update(dict.fromkeys(("localhost", "127.0.0.1", "::1")))
    forwarded.update(NO_PROXY=",".join(bypass), no_proxy=",".join(bypass))
    try:
        routes = ProxyRoutes.from_configuration(EnvironmentProxy(), environment=forwarded)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("真实语音验收的代理配置无效") from None
    voice_proxy(routes, upstream)
    if any("${" in value for value in forwarded.values()):
        raise ValueError("真实语音验收需要在 .env 提供密钥和代理的字面值")

    def entry(key: str, value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        return f"{key}='{escaped}'\n"

    destination = home / "config/.env"
    destination.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_private(
        destination, "".join(entry(key, value) for key, value in forwarded.items()),
        exclusive=True, sync_directory=False,
    )
    try:
        yield routes
    finally:
        destination.unlink()


@dataclass(frozen=True, slots=True)
class LiveVoiceUpstream:
    home: Path
    artifacts_dir: Path
    _routes: ProxyRoutes = field(repr=False)
    _strace: str | None

    def scenario(self, request: pytest.FixtureRequest, upstream: UpstreamSelection, *, operation: str,
                 phrase: str, answer: str, audio_sha256: str, model_source: Path | None = None,
                 inputs: object = None, seed: int | None = None) -> tuple[dict[str, str], int | None]:
        nodes = (request.node.nodeid,)
        context = TestRunContext.from_test_file(request.node.path)
        if upstream.dependencies != ({"voice", "model"} if model_source else {"voice"}):
            raise ValueError("语音场景依赖与模型模板不匹配")
        mode = upstream.mode_for("voice")
        model = None
        identity = {
            "generator": "flite-slt-wav-48000-v1", "operation": operation, "phrase": phrase,
            "audio_sha256": audio_sha256, "protocol": 1,
        }
        if model_source:
            model = ModelStreamRecording.from_template(model_source, mode=mode, artifacts_dir=self.artifacts_dir)
            identity.update(plan=upstream.model_plan, scenario=model.scenario_id, target=model.target)
        if inputs is not None or seed is not None:
            identity.update(inputs=inputs, seeded=seed is not None)
        cache = None if mode == "live" else ScenarioCache(
            context, nodes=nodes, dependencies=upstream.dependencies, inputs=identity,
        )
        assets = {}
        if mode == "replay":
            assets, saved = cache.read()
            if (saved is None) != (seed is None) or (saved is not None and type(saved) is not int):
                raise ValueError("场景录制与声明的合成种子不匹配")
            seed = saved
        asset = json.loads(assets["voice"]) if mode == "replay" else None
        if asset is not None and (asset["schema_version"] != 1 or bool(asset["frames"]) != (operation == "call")):
            raise ValueError("语音资产版本或协议不符")
        env = {"BACKYARD_TEST_VOICE_EXCHANGE": json.dumps({
            "mode": mode, "operation": operation, "artifacts": str(self.artifacts_dir), "phrase": phrase,
            "answer": answer, "audio_sha256": audio_sha256 if mode != "live" else None, "asset": asset,
        }), **({"OPENAI_API_KEY": "synthetic-voice"} if mode == "replay" else {})}
        if model:
            runtime = context.runtime_root_for_node(request.node.nodeid)
            env["BACKYARD_TEST_MODEL_STREAM_CONFIG"] = str(prepare_e2e_model_stream_config(
                model_source, runtime_root=runtime, artifacts_dir=self.artifacts_dir, upstream=upstream,
                recorded_fixture_root=model.replay_root(runtime, assets=assets),
            ))
        register_recording(request.config, nodes, VoiceScenario(self.artifacts_dir, cache, mode, model, seed))
        return env, seed

    @contextmanager
    def trace_start(self, owner: Literal["gateway", "workspace"] = "gateway") -> Iterator[None]:
        """包住原启动装具；Gateway 创建的受管 Workspace 会被同一次跟踪覆盖。"""
        if not self._strace:
            yield
            return
        original_popen = subprocess.Popen
        prefix = self.artifacts_dir / f"voice-connect-{owner}"

        def traced_popen(command, *args, **kwargs):
            return original_popen([
                self._strace, "-D", "-ff", "-ttt", "-e", "trace=connect", "-o", str(prefix), "--", *command,
            ], *args, **kwargs)

        launcher = gateway if owner == "gateway" else workspace
        traced = SimpleNamespace(**(vars(subprocess) | {"Popen": traced_popen}))
        with patch.object(launcher, "subprocess", traced):
            yield

    def egress_checkpoint(self) -> dict[Path, int]:
        return {path: path.stat().st_size for path in self.artifacts_dir.glob("voice-connect-*.*")}

    def verify_egress(self, checkpoint: Mapping[Path, int], operation: Literal["transcription", "call"]) -> None:
        if not self._routes.routes:
            return
        proxy = voice_proxy(self._routes, _OPENAI)
        host, port = proxy.url.host, proxy.url.port or (443 if proxy.url.scheme == "https" else 80)
        try:
            addresses = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(
                host, port, type=socket.SOCK_STREAM,
            )}
        except OSError:
            raise AssertionError("无法解析真实语音验收的代理地址") from None
        connections = []
        for path in self.artifacts_dir.glob("voice-connect-*.*"):
            with path.open("rb") as trace:
                trace.seek(checkpoint.get(path, 0))
                for match in _CONNECT.finditer(trace.read()):
                    address = ipaddress.ip_address((match[2] or match[3]).decode())
                    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
                        address = address.ipv4_mapped
                    connections.append((address, int(match[1])))
        proxied = [target for target in connections if target[0] in addresses and target[1] == port]
        other = [target for target in connections if target not in proxied and not target[0].is_loopback]
        minimum = 1 if operation == "transcription" else 2
        (self.artifacts_dir / f"voice-{operation}-egress.json").write_text(json.dumps({
            "boundary": "isolated product process connect syscalls, no request payloads",
            "required_proxy_connections": minimum,
            "proxy_connections": len(proxied),
            "other_external_connections": len(other),
        }) + "\n", encoding="utf-8")
        assert not other, "真实语音验收观察到未经过所选代理的外网连接"
        assert len(proxied) >= minimum, "缺少语音 HTTPS 或 WSS 对所选代理的实际连接证据"

    async def verify_loopback(self, url: str, *, headers: Mapping[str, str] | None = None) -> None:
        target = httpx.URL(url)
        assert target.scheme == "http" and target.host in {"127.0.0.1", "::1"}, "须使用明确的本机回环 HTTP 地址"
        assert self._routes.proxy_for(target) is None, "工作区本机回环控制连接应绕过代理"
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            assert (await client.get(target, headers=headers)).status_code == 200, "回环控制连接未返回 HTTP 200"


@dataclass
class VoiceScenario:
    artifacts: Path
    cache: ScenarioCache | None
    mode: str
    model: ModelStreamRecording | None = None
    seed: int | None = None

    def receipt(self) -> dict:
        receipt = json.loads((self.artifacts / "voice-receipt.json").read_bytes())
        model = self.model.receipt() if self.model else {
            "mode": "replay", "source": "handwritten", "sent": 0, "usage": None,
        }
        receipt.update(source="local" if self.mode == "replay" else "provider", model=model)
        steps = ["https", "wss"] if receipt["operation"] == "call" else ["https"]
        if (receipt["schema_version"] != 1 or receipt["dependency"] != "voice" or receipt["mode"] != self.mode
                or (self.model and not model["accepted"])
                or not receipt["accepted"] or receipt["steps"] != steps or receipt["denied"]
                or receipt["sent"] != (0 if self.mode == "replay" else len(steps))):
            receipt["accepted"] = False
        return receipt

    def publish(self, receipt: dict) -> None:
        assets = self.model.assets(receipt["model"]) if self.model else {}
        payload = (self.artifacts / "voice-asset.json").read_bytes()
        if sha256(payload).hexdigest() != receipt["asset_sha256"]:
            raise ValueError("语音录制暂存摘要不匹配")
        assets["voice"] = payload
        self.cache.publish(assets, seed=self.seed)


@pytest.fixture
def live_voice_upstream(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, upstream: UpstreamSelection,
) -> Iterator[LiveVoiceUpstream]:
    replay = upstream.mode_for("voice") == "replay"
    strace = None if replay else shutil.which("strace")
    if not replay and strace is None:
        pytest.fail("真实语音验收未满足前置条件：需要 Linux strace 采集连接证据", pytrace=False)
    context = TestRunContext.from_test_file(request.node.path).prepare()
    home = context.backyard_home_for_node(request.node.nodeid)
    with monkeypatch.context() as environment:
        environment.setenv("BACKYARD_INSTALL_DEVELOPMENT_ASSETS", "0")
        for name in tuple(os.environ):
            if name.casefold() in _PROXY_NAMES or name in {"OPENAI_API_KEY", "REQUEST_METHOD", "PYTHON_DOTENV_DISABLED"}:
                environment.delenv(name)
        if replay:
            yield LiveVoiceUpstream(home, context.artifacts_dir, ProxyRoutes(()), None)
            return
        upstream.require_real("voice")
        with isolated_voice_credentials(context.project_root / ".env", home) as routes:
            yield LiveVoiceUpstream(home, context.artifacts_dir, routes, strace)
