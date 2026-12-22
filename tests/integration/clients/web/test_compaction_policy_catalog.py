"""真实 Gateway／Backend／Workbench 的压缩策略目录主动采用验收。"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import shutil
import ssl
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import commentjson
import httpx
import pytest
from backyard_process_runtime import bounded_command_args
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from app.core.workspace_identity import read_workspace_id
from app.runtime.provider_model import compaction_endpoint
from app.services.infrastructure.compaction_policy import EndpointIdentity
from app.services.infrastructure.config_service import ConfigService
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 未提供固定资产时复用正式构建
)
from tests.support.developer_tools import (
    seed_developer_tools_package,
    wait_for_workspace_plugin_handoff,
)
from tests.support.http_server import running_http_server
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    GatewayProcess,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
)

BROWSER_MEMORY_LIMIT_KB = 4 * 1024 * 1024
BROWSER_TIMEOUT_SECONDS = 240
STATUS_WARM_P95_MS = 500
STATUS_WARM_MAX_MS = 1_500
STATUS_COLD_MAX_MS = 3_000


@pytest.fixture
def compaction_catalog_web_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BACKYARD_COMPACTION_CATALOG_WEB_ASSETS") or os.getenv(
        "BACKYARD_RESOURCE_WEB_ASSETS"
    )
    assets = source_workbench_assets(request, prepared)
    assert (assets / "out/main.js").is_file() and (assets / "version.json").is_file()
    return assets


def _write_workspace_config(
    path: Path,
    *,
    gateway_url: str,
    trusted_sources: list[dict[str, object]],
    explicit_apply_fraction: float | None,
) -> None:
    document = commentjson.loads(path.read_text(encoding="utf-8"))
    clear_test_provider_api_keys(document)
    workspace = document["settings"]["workspace"]
    workspace.setdefault("runtime", {}).setdefault("gateway", {}).setdefault(
        "connection", {}
    )["url"] = gateway_url
    workspace.setdefault("runtime", {}).setdefault("compaction", {})["catalog"] = {
        "trusted_sources": trusted_sources,
    }
    document["settings"]["network"] = {"proxy": {"mode": "direct"}}
    compaction = workspace.setdefault("context", {}).setdefault("compaction", {})
    if explicit_apply_fraction is None:
        compaction.pop("apply_fraction", None)
    else:
        compaction["apply_fraction"] = explicit_apply_fraction
    path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _configured_compaction_endpoint(project: Path, workspace: Path) -> EndpointIdentity:
    config = ConfigService(config_dir=project / "configs", workspace_root=workspace)
    try:
        config.validate_workspace_config()
        models = config.list_llm_models()
        model = next(
            item
            for item in models
            if item["provider_id"] == "primary" and item["model_id"] == "default"
        )
        endpoint = compaction_endpoint(model, invocation_purpose="compaction")
        assert endpoint is not None, model
        return endpoint
    finally:
        asyncio.run(config.close())


def _catalog(
    endpoint: EndpointIdentity,
    *,
    revision: str,
    matched: bool,
) -> bytes:
    selector = endpoint.model_dump(mode="json")
    if not matched:
        selector["provider_id"] = "catalog-unmatched-provider"
    document = {
        "format_version": 1,
        "policy_contract_version": "context-compaction-v1",
        "revision": revision,
        "defaults": {
            "prepare_fraction": 0.8,
            "apply_fraction": 0.9,
            "output_reservation_tokens": 16_384,
        },
        "entries": [
            {
                "entry_id": "verified-summary-endpoint",
                "match": selector,
                "policy": {
                    "prepare_fraction": 0.72,
                    "apply_fraction": 0.88,
                    "output_reservation_tokens": 32_768,
                },
            }
        ],
    }
    return (json.dumps(document, ensure_ascii=False) + "\n").encode()


def _create_tls_material(artifacts: Path) -> tuple[Path, Path, Path]:
    directory = artifacts / "tls"
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65_537, key_size=2_048)
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "Backyard catalog test CA")]
    )
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server_key = rsa.generate_private_key(public_exponent=65_537, key_size=2_048)
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    server = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_file = directory / "ca.pem"
    certificate_file = directory / "server.pem"
    key_file = directory / "server.key"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    certificate_file.write_bytes(server.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return ca_file, certificate_file, key_file


@contextmanager
def _catalog_server(
    *,
    port: int,
    artifacts: Path,
    payloads: dict[str, bytes],
) -> Iterator[tuple[str, Path, list[dict[str, object]]]]:
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "body_bytes": len(body),
                    "accept": self.headers.get("Accept"),
                    "header_names": sorted(name.casefold() for name in self.headers),
                    "authorization_present": "Authorization" in self.headers,
                    "cookie_present": "Cookie" in self.headers,
                }
            )
            payload = payloads.get(self.path)
            if payload is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *args: object) -> None:
            del args

    ca_file, certificate_file, key_file = _create_tls_material(artifacts)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate_file, key_file)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    with running_http_server(server):
        yield f"https://127.0.0.1:{server.server_port}", ca_file, requests


async def _wait_for_plugin_defaults(base_url: str, owner: dict[str, str]) -> None:
    async with httpx.AsyncClient(base_url=base_url, headers=LOCAL_TOKEN_HEADERS, trust_env=False) as client:
        await wait_for_workspace_plugin_handoff(
            client, gateway_id=owner["gateway_id"], workspace_id=owner["workspace_id"],
        )


def _wait_for_workspace(base_url: str) -> dict[str, str]:
    deadline = time.monotonic() + 90
    last = "Gateway 尚未返回工作区"
    with httpx.Client(
        base_url=base_url,
        headers=LOCAL_TOKEN_HEADERS,
        trust_env=False,
        timeout=10,
    ) as client:
        while time.monotonic() < deadline:
            try:
                response = client.get("/api/gateway/workspaces")
                if response.status_code != 200:
                    last = response.text
                    time.sleep(0.1)
                    continue
                owner = response.json()["data"]["active_workspace"]
                route = {
                    "X-Backyard-Target-Gateway-Id": owner["gateway_id"],
                    "X-Backyard-Workspace-Id": owner["workspace_id"],
                }
                workspace = client.get("/api/v1/workspace", headers=route)
                if workspace.status_code == 200:
                    assert (
                        workspace.headers["X-Request-ID"]
                        == workspace.json()["request_id"]
                    )
                    return {
                        "gateway_id": owner["gateway_id"],
                        "workspace_id": owner["workspace_id"],
                    }
                last = workspace.text
            except (httpx.HTTPError, KeyError, TypeError) as error:
                last = repr(error)
            time.sleep(0.1)
    raise AssertionError(f"Workspace 未在期限内就绪: {last}")


def _start_gateway(
    *,
    workspace: Path,
    home: Path,
    assets: Path,
    gateway_port: int,
    backend_port: int,
    artifacts: Path,
    extra_env: dict[str, str] | None = None,
) -> GatewayProcess:
    return start_gateway_process(
        workspace_root=workspace,
        default_backend_url=None,
        port=gateway_port,
        backyard_home=home,
        artifacts_dir=artifacts,
        extra_env={
            "BACKYARD_WEB_ASSETS": str(assets),
            "BACKYARD_DEFAULT_BACKEND_PORT": str(backend_port),
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
            **(extra_env or {}),
        },
    )


def _run_browser_phase(
    *,
    context: TestRunContext,
    node_id: str,
    executable: str,
    fixture: dict[str, object],
) -> dict[str, object]:
    phase = str(fixture["phase"])
    result_path = context.artifacts_dir / f"{phase}-result.json"
    fixture = {**fixture, "resultPath": str(result_path)}
    command = ["bun", "tests/integration/clients/web/compaction_policy_catalog.mjs"]
    supervised = [
        *bounded_command_args(context.project_root),
        "--memory-limit-kb",
        str(BROWSER_MEMORY_LIMIT_KB),
        "--timeout-seconds",
        str(BROWSER_TIMEOUT_SECONDS),
        "--",
        *command,
    ]
    runtime = context.runtime_root_for_node(node_id) / phase
    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary:
        completed = subprocess.run(
            supervised,
            cwd=context.project_root,
            env=os.environ
            | temporary
            | {
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                "BACKYARD_COMPACTION_CATALOG_FIXTURE": json.dumps(
                    fixture, ensure_ascii=False
                ),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=BROWSER_TIMEOUT_SECONDS + 15,
        )
    (context.artifacts_dir / f"{phase}.stdout.raw").write_text(
        completed.stdout, encoding="utf-8"
    )
    (context.artifacts_dir / f"{phase}.stderr.raw").write_text(
        completed.stderr, encoding="utf-8"
    )
    (context.artifacts_dir / f"{phase}-process.json").write_text(
        json.dumps(
            {
                "command": command,
                "supervised_command": supervised,
                "cwd": str(context.project_root),
                "exit_code": completed.returncode,
                "timeout_seconds": BROWSER_TIMEOUT_SECONDS,
                "memory_limit_kb": BROWSER_MEMORY_LIMIT_KB,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    details = (
        result_path.read_text(encoding="utf-8")
        if result_path.is_file()
        else "阶段报告未生成"
    )
    assert completed.returncode == 0, (
        f"{phase}: {completed.stdout}\n{completed.stderr}\n{details}"
    )
    return json.loads(details)


def _distribution(values: list[float]) -> dict[str, float | int]:
    ordered = sorted(values)
    assert ordered
    return {
        "sample_count": len(ordered),
        "p95_ms": ordered[math.ceil(len(ordered) * 0.95) - 1],
        "max_ms": ordered[-1],
    }


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def test_compaction_policy_catalog_real_workbench_flow(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    compaction_catalog_web_assets: Path,
    prepared_developer_tools_package: Path,
) -> None:
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    project = context.project_root
    offline_workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root / "offline",
        template_root=project / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    offline_config_path = install_test_workspace_config(
        workspace_root=offline_workspace,
        config_path=project / "configs/tests/workspace/default.jsonc",
        schema_path=project / "configs/workspace_schema.jsonc",
    )
    configured_workspace = prepare_default_test_workspace(
        workspace_root=context.workspace_root / "configured",
        template_root=project / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    configured_config_path = install_test_workspace_config(
        workspace_root=configured_workspace,
        config_path=project / "configs/tests/workspace/default.jsonc",
        schema_path=project / "configs/workspace_schema.jsonc",
    )
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which(
        "chromium"
    )
    assert executable, "压缩策略目录 Workbench 验收需要真实 Chromium"
    ports = integration_ports_for_file(Path(request.node.path))
    gateway_port = ports.port("gateway")
    backend_port = ports.port("backend")
    catalog_port = ports.port("catalog")
    unreachable_port = ports.port("unreachable-catalog")
    base_url = f"http://127.0.0.1:{gateway_port}"
    runtime_root = context.runtime_root_for_node(request.node.nodeid)
    offline_home = runtime_root / "offline-backyard-home"
    configured_home = runtime_root / "configured-backyard-home"
    seed_developer_tools_package(
        prepared_developer_tools_package,
        offline_home, workspace_defaults=True,
    )
    seed_developer_tools_package(
        prepared_developer_tools_package,
        configured_home, workspace_defaults=True,
    )

    _write_workspace_config(
        offline_config_path,
        gateway_url=base_url,
        trusted_sources=[],
        explicit_apply_fraction=None,
    )
    offline_gateway = _start_gateway(
        workspace=offline_workspace,
        home=offline_home,
        assets=compaction_catalog_web_assets,
        gateway_port=gateway_port,
        backend_port=backend_port,
        artifacts=context.artifacts_dir / "gateway-offline",
    )
    try:
        offline_owner = _wait_for_workspace(base_url)
        assert offline_owner["workspace_id"] == read_workspace_id(offline_workspace)
        offline = _run_browser_phase(
            context=context,
            node_id=request.node.nodeid,
            executable=executable,
            fixture={
                "phase": "offline",
                "baseUrl": base_url,
                "gatewayId": offline_owner["gateway_id"],
                "workspaceId": offline_owner["workspace_id"],
            },
        )
    finally:
        close_gateway_process(offline_gateway)

    endpoint = _configured_compaction_endpoint(project, configured_workspace)
    matching_revision = "catalog-match-2026-11"
    no_match_revision = "catalog-no-match-2026-11"
    payloads = {
        "/matching.json": _catalog(endpoint, revision=matching_revision, matched=True),
        "/no-match.json": _catalog(endpoint, revision=no_match_revision, matched=False),
        "/invalid.json": b'{"format_version":1,"entries":[}\n',
    }
    with _catalog_server(
        port=catalog_port, artifacts=context.artifacts_dir, payloads=payloads
    ) as (catalog_url, ca_file, catalog_requests):
        sources: list[dict[str, object]] = [
            {"source_id": "matching", "url": f"{catalog_url}/matching.json"},
            {"source_id": "no-match", "url": f"{catalog_url}/no-match.json"},
            {"source_id": "invalid", "url": f"{catalog_url}/invalid.json"},
            {
                "source_id": "unreachable",
                "url": f"https://127.0.0.1:{unreachable_port}/unreachable.json",
                "timeout_seconds": 2,
            },
        ]
        _write_workspace_config(
            configured_config_path,
            gateway_url=base_url,
            trusted_sources=sources,
            explicit_apply_fraction=0.93,
        )
        configured_gateway = _start_gateway(
            workspace=configured_workspace,
            home=configured_home,
            assets=compaction_catalog_web_assets,
            gateway_port=gateway_port,
            backend_port=backend_port,
            artifacts=context.artifacts_dir / "gateway-configured",
            extra_env={"SSL_CERT_FILE": str(ca_file)},
        )
        try:
            configured_owner = _wait_for_workspace(base_url)
            assert configured_owner["workspace_id"] == read_workspace_id(
                configured_workspace
            )
            assert configured_owner["workspace_id"] != offline_owner["workspace_id"]
            assert configured_owner["gateway_id"] != offline_owner["gateway_id"]
            asyncio.run(_wait_for_plugin_defaults(base_url, configured_owner))
            configured_source = configured_config_path.read_bytes()
            configured = _run_browser_phase(
                context=context,
                node_id=request.node.nodeid,
                executable=executable,
                fixture={
                    "phase": "configured",
                    "baseUrl": base_url,
                    "gatewayId": configured_owner["gateway_id"],
                    "workspaceId": configured_owner["workspace_id"],
                    "matchingRevision": matching_revision,
                    "noMatchRevision": no_match_revision,
                    "expectedProviderId": endpoint.provider_id,
                    "expectedModelId": endpoint.model_id,
                    "sourceIds": sorted(str(item["source_id"]) for item in sources),
                },
            )
        finally:
            close_gateway_process(configured_gateway)
        assert configured_config_path.read_bytes() == configured_source, (
            "目录获取、采用与恢复不得重写工作区配置正文"
        )

    assert offline["phase"] == "complete" and offline["pageErrors"] == []
    assert offline["offline"]["remoteUnavailable"] is True
    assert configured["phase"] == "complete" and configured["pageErrors"] == []
    assert configured["contexts"] == 2
    assert configured["finalStatus"]["state"]["source"] == "catalog"
    assert configured["finalStatus"]["state"]["revision"] == matching_revision
    assert configured["idle"]["businessHttpRequests"] == []
    assert configured["realtime"]["structuredConfigEvents"] >= 5

    samples = configured["statusSamples"]
    assert len(samples) == 21
    assert samples[0]["elapsedMs"] <= STATUS_COLD_MAX_MS, samples[0]
    warm = _distribution([sample["elapsedMs"] for sample in samples[1:]])
    assert warm["sample_count"] == 20
    assert warm["p95_ms"] <= STATUS_WARM_P95_MS, warm
    assert warm["max_ms"] <= STATUS_WARM_MAX_MS, warm
    assert all(sample["requestId"] for sample in samples)
    assert all(
        sample["body"]["request_id"] == sample["requestId"] for sample in samples
    )
    assert max(sample["bytes"] for sample in samples) <= 512 * 1024
    assert max(configured["uiReadyMs"]) <= STATUS_COLD_MAX_MS, configured["uiReadyMs"]

    paths = [entry["path"] for entry in catalog_requests]
    assert paths.count("/matching.json") == 2, paths
    assert paths.count("/no-match.json") == 1, paths
    assert paths.count("/invalid.json") == 1, paths
    assert all(
        entry["method"] == "GET" and entry["body_bytes"] == 0
        for entry in catalog_requests
    )
    assert all(
        not entry["authorization_present"] and not entry["cookie_present"]
        for entry in catalog_requests
    )
    assert all(entry["accept"] == "application/json" for entry in catalog_requests)
    allowed_headers = {
        "accept",
        "accept-encoding",
        "connection",
        "content-length",
        "host",
        "user-agent",
    }
    assert all(
        set(entry["header_names"]) <= allowed_headers for entry in catalog_requests
    )
    (context.artifacts_dir / "catalog-requests.json").write_text(
        json.dumps(catalog_requests, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (context.artifacts_dir / "measurements.json").write_text(
        json.dumps(
            {
                "boundary": "真实 Gateway／Backend／Workbench；状态读取计至完整 JSON 响应，UI 计至目录操作可用",
                "read_scope": "/api/v1/config/compaction/catalog 当前工作区状态，不扫描会话历史",
                "cold": samples[0],
                "warm": warm,
                "raw_samples": samples,
                "ui_ready_ms": configured["uiReadyMs"],
                "data_scale": {
                    "verifiable_endpoint_count": samples[-1]["body"]["data"][
                        "verifiable_endpoint_count"
                    ],
                    "trusted_source_count": len(sources),
                    "browser_contexts": configured["contexts"],
                },
                "budgets_ms": {
                    "cold_max": STATUS_COLD_MAX_MS,
                    "warm_p95": STATUS_WARM_P95_MS,
                    "warm_max": STATUS_WARM_MAX_MS,
                },
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    fingerprint_paths = [
        compaction_catalog_web_assets / "out/main.js",
        project / "src/clients/workbench/src/settings/models/compactionPolicyCatalog.tsx",
        project / "src/clients/web/src/api/compactionPolicy.ts",
        project / "app/services/business/compaction_policy_catalog_service.py",
        Path(request.node.path),
        project / "tests/integration/clients/web/compaction_policy_catalog.mjs",
    ]
    (context.artifacts_dir / "source-fingerprints.json").write_text(
        json.dumps(
            {str(path.resolve()): _sha256(path) for path in fingerprint_paths},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
