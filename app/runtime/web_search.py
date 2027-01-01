"""按调用绑定搜索 SDK 的 HTTP 客户端，SDK 依赖仅在实际搜索时加载。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import AsyncExitStack
from functools import partial

import httpx
from anyio.from_thread import BlockingPortal

from app.runtime.network_proxy import ProxyRoutes


class WebSearchError(RuntimeError):
    """搜索服务未能返回结果。"""


class _SearchHTTPClient:
    """同步引擎的请求回到本次调用的事件循环，取消时一起关闭。"""

    def __init__(self, portal: BlockingPortal, http: httpx.AsyncClient) -> None:
        self.portal = portal
        self.http = http

    def request(self, *args, **kwargs) -> httpx.Response:
        return self.portal.call(partial(self.http.request, *args, **kwargs))

    @property
    def client(self) -> _SearchHTTPClient:
        return self

    def set_cookies(self, url: str, cookies: Mapping[str, str] | None) -> None:
        host = httpx.URL(url if "://" in url else "https://" + url).host
        for name, value in (cookies or {}).items():
            self.http.cookies.set(name, value, domain=host)


async def search_web(
    query: str, *, routes: ProxyRoutes, max_results: int, search_type: str,
    region: str, safesearch: str, time_range: str | None,
) -> list[dict[str, str]]:
    from ddgs.ddgs import DDGS
    from ddgs.engines import ENGINES
    from ddgs.engines.duckduckgo import Duckduckgo
    from ddgs.exceptions import DDGSException

    # TODO: ddgs 9.14.4 只有单代理参数且会读取全局环境；SDK 提供实例 client factory 后改用公开注入点。
    # 原引擎只依赖 request 的 status_code/content/text 和 client.set_cookies；HTTPX 保留这些真实接口。
    class WorkspaceSearch(DDGS):
        def _get_network_client(self) -> None:
            # 不采用 SDK 跨实例的可选远程结果缓存，避免借用其他 owner 的网络客户端。
            return None

    verify = await asyncio.to_thread(httpx.create_ssl_context, trust_env=True)
    async with AsyncExitStack() as stack, BlockingPortal() as portal:
        search = WorkspaceSearch()
        for engine_type in set(ENGINES[search_type].values()):
            duckduckgo_text = issubclass(engine_type, Duckduckgo)
            headers = engine_type.headers if duckduckgo_text else engine_type.headers_update
            client = await stack.enter_async_context(httpx.AsyncClient(
                trust_env=False, verify=verify, timeout=search._timeout,
                follow_redirects=not duckduckgo_text, headers=headers,
                mounts=routes.async_mounts(verify=verify),
            ))

            class BoundEngine(engine_type):
                def __init__(self, http_client: _SearchHTTPClient) -> None:
                    self.http_client = http_client
                    self.results = []

            search._engines_cache[engine_type] = BoundEngine(_SearchHTTPClient(portal, client))
        failure = None
        try:
            results = await asyncio.to_thread(
                search.text if search_type == "text" else search.news, query, region=region, safesearch=safesearch, timelimit=time_range, max_results=max_results,
            )
        except DDGSException as error:
            failure = error
    if failure is not None:
        raise WebSearchError(str(failure)) from failure
    return [{"title": result["title"], "url": result["href" if search_type == "text" else "url"],
             "snippet": result["body"],
             **({"date": result["date"], "source": result["source"]} if search_type == "news" else {})}
            for result in results]
