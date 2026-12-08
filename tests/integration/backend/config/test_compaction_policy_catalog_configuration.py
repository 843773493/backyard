from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.runtime.network_proxy import ProxyRoutes
from app.services.business.compaction_policy_catalog_service import (
    _default_catalog_client,
)
from configs.network import ExplicitProxy
from tests.harness.python.run_context import TestRunContext
from tests.integration.backend.config.test_provider_proxy_routing import (
    https_origin_and_proxy as provider_https_origin_and_proxy,  # noqa: F401 - 复用真实 TLS／显式代理 fixture
)
from tests.integration.backend.sessions.test_navigation_worker_lifespan import (
    _build_owned_container,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    prepare_test_workspace,
    render_test_workspace_config,
)


def test_app_container_freezes_configured_compaction_catalog_sources(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    config = json.loads(
        render_test_workspace_config(
            (Path.cwd() / "configs/tests/workspace/default.jsonc").read_text(
                encoding="utf-8"
            )
        )
    )
    clear_test_provider_api_keys(config)
    config["settings"]["workspace"]["runtime"]["compaction"] = {
        "catalog": {
            "trusted_sources": [
                {
                    "source_id": "release-catalog",
                    "url": "https://catalog.example.test/compaction/v1.json",
                }
            ]
        }
    }
    (context.workspace_root / ".boxteam").mkdir()
    (context.workspace_root / ".boxteam/workspace.jsonc").write_text(
        json.dumps(config, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOXTEAM_HOME", str(context.boxteam_home))

    container = _build_owned_container(context.workspace_root, monkeypatch, request)
    request.addfinalizer(
        lambda: asyncio.run(container.summarization_compactor.close())
    )

    owner = container.summarization_compactor.policy_owner
    assert owner is not None
    assert owner.trusted_source_ids == ("release-catalog",)
    status = container.compaction_policy_catalog_service.status()
    assert status.remote_available
    assert status.trusted_source_ids == ["release-catalog"]


@pytest.mark.asyncio
async def test_compaction_catalog_client_preserves_ssl_ca_and_explicit_proxy(
    provider_https_origin_and_proxy,  # noqa: F811 - pytest 按导入别名注入 fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin, proxy, ca_file, _ca_directory, upstream, connects = (
        provider_https_origin_and_proxy
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    routes = ProxyRoutes.from_configuration(ExplicitProxy(url=proxy))

    async with _default_catalog_client(routes) as client:
        response = await client.get(origin + "/models", timeout=5)

    assert response.json() == {"data": [{"id": "upstream-model"}]}
    assert upstream == ["/v1/models"]
    assert connects == [origin.removeprefix("https://").removesuffix("/v1")]
