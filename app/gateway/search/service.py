"""浏览器流与授权上下文 relay 共用同一范围、调度及输出准入。"""

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass

import httpx

from app.core.search_deadline import SearchDeadline
from app.gateway.control.catalog_search import GatewaySessionCatalogSearchService
from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.registry import GatewayWorkspaceRegistry
from app.gateway.search.output import SearchResponseEncoder
from app.gateway.search.scheduler import plan_search, search_events
from app.gateway.search.scope import SearchScopeError, resolve_search_scope
from app.gateway.search.transport import SearchTransport
from app.schemas.search_federation import (
    FederatedSearchEventDTO,
    FederatedSearchRequest,
)


@dataclass(frozen=True, slots=True)
class SearchExecution:
    events: AsyncGenerator[FederatedSearchEventDTO, None]
    encoder: SearchResponseEncoder


class GatewaySearchService:
    def __init__(self, registry: GatewayWorkspaceRegistry, navigation: WorkspaceNavigationStore, client: httpx.AsyncClient, *,
                 gateway_id: str, catalog_mirror: GatewaySessionCatalogSearchService | None = None) -> None:
        self.registry = registry
        self.navigation = navigation
        self.client = client
        self.gateway_id = gateway_id
        self.catalog_mirror = catalog_mirror

    def prepare(self, request: FederatedSearchRequest, *, request_id: str,
                encode: Callable[[FederatedSearchEventDTO], bytes], max_bytes: int | None = None,
                gateway_connection_id: str | None = None) -> SearchExecution:
        budget = SearchDeadline.create(request.deadline_at)
        scope = resolve_search_scope(self.registry, self.navigation, gateway_id=self.gateway_id, request=request.scope)
        if gateway_connection_id is not None:
            owners = scope.scope.owners if scope.scope is not None else ()
            if len(owners) != 1 or owners[0].gateway_id == self.gateway_id:
                raise SearchScopeError("route_scope_mismatch", "明确 Gateway 连接要求选择一个远端工作区")
        jobs = plan_search(request, scope)
        transport = SearchTransport(self.registry, self.client, gateway_id=self.gateway_id,
                                    request_id=request_id, catalog_mirror=self.catalog_mirror, gateway_connection_id=gateway_connection_id)
        jobs = [transport.bind(job, explicit=request.scope.mode in {"selected", "origin"}) for job in jobs]
        encoder = SearchResponseEncoder(jobs, scope, request_id, encode=encode, max_bytes=max_bytes)
        return SearchExecution(search_events(jobs, scope, request_id=request_id, query=transport.query,
                                            budget=budget, publish=encoder.publish, wait_for_route=transport.wait_for_route,
                                            check_delivery=transport.check_registration), encoder)
