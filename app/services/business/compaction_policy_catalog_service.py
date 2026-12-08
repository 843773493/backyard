"""压缩策略目录的工作区业务入口。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass

import httpx

from app.runtime.network_proxy import ProxyRoutes
from app.runtime.provider_model import compaction_endpoint
from app.schemas.internal_v2.compaction_policy import (
    CompactionCatalogAdoptRequest,
    CompactionCatalogFetchDTO,
    CompactionCatalogMatchDTO,
    CompactionCatalogMutationDTO,
    CompactionCatalogPreviewDTO,
    CompactionCatalogStateDTO,
    CompactionCatalogStatusDTO,
)
from app.services.infrastructure.compaction_policy import (
    CatalogConflictError,
    CatalogFetchError,
    CatalogPreview,
    CatalogState,
    CompactionPolicyOwner,
    EndpointIdentity,
)
from app.services.infrastructure.config import ConfigSnapshot
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.workspace_state_store import WorkspaceActivityService

CatalogClientFactory = Callable[
    [ProxyRoutes],
    AbstractAsyncContextManager[httpx.AsyncClient],
]


class CompactionCatalogSourceUnavailableError(ValueError):
    """当前发行或部署没有配置可主动获取的受信目录。"""


class CompactionCatalogRemoteError(RuntimeError):
    """受信目录的网络响应或目录正文无效。"""


@dataclass(frozen=True, slots=True)
class _CatalogInputs:
    snapshot: ConfigSnapshot
    endpoints: tuple[EndpointIdentity, ...]
    explicit_apply_fraction: float | None


@asynccontextmanager
async def _default_catalog_client(
    routes: ProxyRoutes,
) -> AsyncIterator[httpx.AsyncClient]:
    verify = httpx.create_ssl_context(trust_env=True)
    async with httpx.AsyncClient(
        timeout=None,
        trust_env=False,
        follow_redirects=False,
        verify=verify,
        transport=httpx.AsyncHTTPTransport(verify=verify, trust_env=False),
        mounts=routes.async_mounts(verify=verify),
    ) as client:
        yield client


class CompactionPolicyCatalogService:
    """组合配置快照、目录 owner、网络出口和配置变更 outbox。"""

    def __init__(
        self,
        *,
        owner: CompactionPolicyOwner,
        config_service: ConfigService,
        workspace_activity_service: WorkspaceActivityService,
        client_factory: CatalogClientFactory = _default_catalog_client,
    ) -> None:
        self._owner = owner
        self._config = config_service
        self._workspace_activity = workspace_activity_service
        self._client_factory = client_factory

    def _capture_inputs_locked(self) -> _CatalogInputs:
        snapshot = self._config.get_active_snapshot()
        with self._config.use_snapshot(snapshot):
            models = self._config.list_llm_models()
            explicit_apply = self._config.get_compaction_apply_override()
        identities: dict[str, EndpointIdentity] = {}
        for model in models:
            endpoint = compaction_endpoint(
                model,
                invocation_purpose="compaction",
            )
            if endpoint is not None:
                identities.setdefault(endpoint.stable_key, endpoint)
        return _CatalogInputs(
            snapshot=snapshot,
            endpoints=tuple(
                identities[key]
                for key in sorted(identities)
            ),
            explicit_apply_fraction=explicit_apply,
        )

    def _capture_inputs(self) -> _CatalogInputs:
        with self._config.publication_lock:
            return self._capture_inputs_locked()

    @staticmethod
    def _state_dto(state: CatalogState) -> CompactionCatalogStateDTO:
        return CompactionCatalogStateDTO.model_validate(
            state.model_dump(mode="python")
        )

    def _status_from_inputs(
        self,
        inputs: _CatalogInputs,
        *,
        state: CatalogState | None = None,
    ) -> CompactionCatalogStatusDTO:
        catalog_state = self._owner.catalog_state() if state is None else state
        return CompactionCatalogStatusDTO(
            state=self._state_dto(catalog_state),
            trusted_source_ids=list(self._owner.trusted_source_ids),
            remote_available=self._owner.trusted_catalog_available,
            explicit_apply_fraction=inputs.explicit_apply_fraction,
            verifiable_endpoint_count=len(inputs.endpoints),
        )

    def status(self) -> CompactionCatalogStatusDTO:
        return self._status_from_inputs(self._capture_inputs())

    async def fetch(self, source_id: str) -> CompactionCatalogFetchDTO:
        trusted = self._owner.trusted_source_ids
        if not trusted:
            raise CompactionCatalogSourceUnavailableError(
                "当前工作区未配置受信压缩策略目录；内置策略仍可用"
            )
        if source_id not in trusted:
            raise KeyError(f"压缩策略目录来源不受信: source_id={source_id}")
        inputs = self._capture_inputs()
        routes = await self._config.resolve_workspace_proxy_routes(
            snapshot=inputs.snapshot,
        )
        try:
            async with self._client_factory(routes) as client:
                result = await self._owner.fetch_catalog(source_id, client=client)
        except CatalogConflictError:
            raise
        except (CatalogFetchError, ValueError) as error:
            raise CompactionCatalogRemoteError(str(error)) from error
        return CompactionCatalogFetchDTO.model_validate(
            result.model_dump(mode="python")
        )

    @staticmethod
    def _preview_dto(
        preview: CatalogPreview,
        endpoints: tuple[EndpointIdentity, ...],
    ) -> CompactionCatalogPreviewDTO:
        endpoint_by_key = {endpoint.stable_key: endpoint for endpoint in endpoints}
        matches = []
        for match in preview.matches:
            try:
                endpoint = endpoint_by_key[match.endpoint_key]
            except KeyError as error:
                raise RuntimeError(
                    "目录预览返回了当前配置中不存在的端点身份"
                ) from error
            matches.append(
                CompactionCatalogMatchDTO(
                    provider_id=endpoint.provider_id,
                    model_id=endpoint.model_id,
                    protocol=endpoint.protocol,
                    deployment_id=endpoint.deployment_id,
                    entry_id=match.entry_id,
                    prepare_fraction=match.prepare_fraction,
                    catalog_apply_fraction=match.catalog_apply_fraction,
                    effective_apply_fraction=match.effective_apply_fraction,
                    output_reservation_tokens=match.output_reservation_tokens,
                )
            )
        return CompactionCatalogPreviewDTO(
            preview_id=preview.preview_id,
            source_id=preview.source_id,
            revision=preview.revision,
            content_hash=preview.content_hash,
            match_hash=preview.match_hash,
            explicit_apply_fraction=preview.explicit_apply_fraction,
            matches=matches,
            fetched_at=preview.fetched_at,
        )

    def preview(self, preview_id: str) -> CompactionCatalogPreviewDTO:
        with self._config.publication_lock:
            inputs = self._capture_inputs_locked()
            preview = self._owner.preview_catalog(
                preview_id,
                endpoints=inputs.endpoints,
                explicit_apply=inputs.explicit_apply_fraction,
            )
        return self._preview_dto(preview, inputs.endpoints)

    def adopt(
        self,
        request: CompactionCatalogAdoptRequest,
    ) -> CompactionCatalogMutationDTO:
        with self._config.publication_lock:
            inputs = self._capture_inputs_locked()
            current_preview = self._owner.preview_catalog(
                request.preview_id,
                endpoints=inputs.endpoints,
                explicit_apply=inputs.explicit_apply_fraction,
            )
            if (
                current_preview.revision != request.expected_revision
                or current_preview.content_hash != request.expected_content_hash
                or current_preview.match_hash != request.expected_match_hash
            ):
                raise CatalogConflictError(
                    "压缩策略目录预览已因当前模型端点或显式最晚比例变化而失效"
                )
            before = self._owner.catalog_state()
            state = self._owner.adopt_catalog(
                request.preview_id,
                expected_revision=request.expected_revision,
                expected_content_hash=request.expected_content_hash,
                expected_match_hash=request.expected_match_hash,
            )
            changed = state.generation != before.generation
            status = self._status_from_inputs(inputs, state=state)
        if changed:
            self._append_change_event(state.generation)
        return CompactionCatalogMutationDTO(status=status, changed=changed)

    def restore_builtin(self) -> CompactionCatalogMutationDTO:
        with self._config.publication_lock:
            inputs = self._capture_inputs_locked()
            before = self._owner.catalog_state()
            state = self._owner.restore_builtin()
            changed = state.generation != before.generation
            status = self._status_from_inputs(inputs, state=state)
        if changed:
            self._append_change_event(state.generation)
        return CompactionCatalogMutationDTO(status=status, changed=changed)

    def _append_change_event(self, generation: int) -> None:
        self._workspace_activity.store.append_config_event(
            event_id=f"config:compaction-policy-catalog:{generation}",
            config_domain="workspace",
            candidate_id=None,
            attempt_id=None,
            apply_id=None,
            idempotency_key=None,
            commit_revision=None,
            active_revision=None,
            pending_revision=None,
            source="compaction-policy-catalog",
            result="unchanged",
            activation_scope="next_job",
            changed_paths=("/context/compaction",),
        )


__all__ = [
    "CatalogClientFactory",
    "CompactionCatalogRemoteError",
    "CompactionCatalogSourceUnavailableError",
    "CompactionPolicyCatalogService",
]
