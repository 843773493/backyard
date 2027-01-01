"""捕获环境并准备 HTTPX 路由；连接和关闭仍由原客户端 owner 持有。"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from ssl import SSLContext
from types import MappingProxyType

import httpx
from httpx._utils import URLPattern

from configs.network import (
    DirectProxy,
    EnvironmentProxy,
    ExplicitProxy,
    proxy_bypass_patterns,
)


def _proxy_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """复用 urllib 的大小写／CGI 规则，但只接受传入快照，不读取系统设置。"""
    proxies = {}
    for key, value in environment.items():
        lowered = key.casefold()
        if value and lowered in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
            proxies[lowered.removesuffix("_proxy")] = value
    if "REQUEST_METHOD" in environment:
        proxies.pop("http", None)
    for key in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        if key in environment:
            if environment[key]:
                proxies[key.removesuffix("_proxy")] = environment[key]
            else:
                proxies.pop(key.removesuffix("_proxy"), None)
    return proxies


def capture_proxy_environment() -> Mapping[str, str]:
    """owner 准备配置时捕获标准代理变量，后续请求不重读进程或系统设置。"""
    return MappingProxyType({key: value for key, value in os.environ.items()
        if key.casefold() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"} or key == "REQUEST_METHOD"})


@dataclass(frozen=True, slots=True)
class ProxyRoutes:
    # HTTPX Proxy 的 repr 会隐藏密码；整组路由也不进入自动 dataclass repr。
    routes: tuple[tuple[str, httpx.Proxy | None], ...] = field(repr=False)

    @property
    def revision(self) -> str:
        """驻留客户端身份只使用摘要，不把代理认证放入代键或日志。"""
        values = [(pattern, str(proxy.url) if proxy is not None else None,
                   [part.decode() for part in proxy.raw_auth] if proxy is not None and proxy.raw_auth else None)
                  for pattern, proxy in self.routes]
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    @classmethod
    def from_configuration(
        cls,
        configuration: EnvironmentProxy | DirectProxy | ExplicitProxy,
        *,
        environment: Mapping[str, str] | None = None,
        password: str | None = None,
    ) -> ProxyRoutes:
        if isinstance(configuration, DirectProxy):
            return cls(())
        routes: dict[str, httpx.Proxy | None] = {}
        if isinstance(configuration, EnvironmentProxy):
            proxies = _proxy_environment(dict(os.environ) if environment is None else environment)
            for scheme in ("http", "https", "all"):
                value = proxies.get(scheme)
                if value:
                    url = value if "://" in value else "http://" + value
                    try:
                        parsed = httpx.URL(url)
                        if parsed.scheme not in {"http", "https"}:
                            raise ValueError("环境代理类型未支持；需要 HTTP／HTTPS 代理")
                        ExplicitProxy(url=str(parsed.copy_with(username=None, password=None)))
                        routes[f"{scheme}://"] = httpx.Proxy(parsed)
                    except (ValueError, httpx.InvalidURL):
                        raise ValueError("环境代理无效；需要 HTTP／HTTPS 代理地址") from None
            bypass = tuple(host.strip() for host in proxies.get("no", "").split(","))
        else:
            authentication = configuration.auth
            auth = None
            if authentication is not None:
                if password is None:
                    raise ValueError("代理所需命名密钥未准备")
                auth = (authentication.username, password)
            routes["all://"] = httpx.Proxy(configuration.url, auth=auth)
            bypass = configuration.bypass
        try:
            patterns = proxy_bypass_patterns(bypass)
        except (ValueError, httpx.InvalidURL):
            raise ValueError("代理绕过规则无效") from None
        if patterns == ("all://",):
            return cls(())
        routes.update((pattern, None) for pattern in patterns)
        return cls(tuple(routes.items()))

    def proxy_for(self, url: httpx.URL) -> httpx.Proxy | None:
        """与 HTTPX mounts 使用同一优先级，供同目标的 WebSocket 附接。"""
        for pattern, proxy in sorted(self.routes, key=lambda route: URLPattern(route[0])):
            if URLPattern(pattern).matches(url):
                return proxy
        return None

    def async_mounts(self, *, verify: SSLContext, http2: bool = False) -> dict[str, httpx.AsyncBaseTransport | None]:
        return {pattern: None if proxy is None else httpx.AsyncHTTPTransport(proxy=proxy, verify=verify, trust_env=False, http2=http2)
                for pattern, proxy in self.routes}

    def sync_mounts(self, *, verify: SSLContext) -> dict[str, httpx.BaseTransport | None]:
        return {pattern: None if proxy is None else httpx.HTTPTransport(proxy=proxy, verify=verify, trust_env=False)
                for pattern, proxy in self.routes}


def _browser_bypass(pattern: str) -> list[str]:
    """HTTPX 的 *domain 包含根域，但不匹配 suffixdomain；Chromium 需拆成两条。"""
    url = httpx.URL(pattern)
    host = url.raw_host.decode()
    suffix = host.removeprefix("*").removeprefix(".")
    if (url.scheme not in {"http", "https", "all"} or url.userinfo or url.path not in {"", "/"}
            or url.query or url.fragment or not suffix or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-.:_" for c in suffix)):
        raise ValueError("浏览器无法等价应用此绕过规则")
    prefix = "" if url.scheme == "all" else f"{url.scheme}://"
    port = "" if url.port is None else f":{url.port}"
    if ":" in suffix:
        suffix = f"[{suffix}]"
    rules = [] if host.startswith("*.") else [f"{prefix}{suffix}{port}"]
    if host.startswith("*"):
        rules.append(f"{prefix}*.{suffix}{port}")
    return rules


def browser_network_binding(profile: str, routes: ProxyRoutes) -> dict[str, object]:
    """仅传给本工作区浏览器宿主。恢复与复用以选择和实际 Chromium 选项共同识别。"""
    proxies = {pattern: proxy for pattern, proxy in routes.routes if proxy is not None}
    if any(proxy.raw_auth is not None for proxy in proxies.values()):
        raise ValueError("浏览器不支持带认证的代理")
    http = proxies.get("http://", proxies.get("all://"))
    https = proxies.get("https://", proxies.get("all://"))
    binding: dict[str, object] = {"version": 1, "profile": profile, "mode": "direct"}
    if http is not None or https is not None:
        if http is None or https is None or http.url != https.url:
            raise ValueError("浏览器不支持按协议使用不同的代理")
        server = ExplicitProxy(url=str(http.url)).url
        bypass = sorted({rule for pattern, proxy in routes.routes if proxy is None for rule in _browser_bypass(pattern)})
        binding.update(mode="explicit", server=server, bypass=bypass)
    values = [1, profile, binding["mode"], binding.get("server"), binding.get("bypass")]
    binding["revision"] = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
    return binding
