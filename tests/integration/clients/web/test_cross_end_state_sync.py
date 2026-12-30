"""A/C 经真实 SSH 访问 B 同一工作区；独立浏览器与统一模型回放。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import psutil
import pytest
from backyard_process_runtime import bounded_command_args

from app.gateway.federation.ports import principal_ref_for_gateway
from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.performance.report import distribution
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    source_workbench_assets,
)
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.gateway_recovery_search import (
    assert_recovery_dispatch,
    prepare_search,
)
from tests.support.communication.federation import open_communication_triad
from tests.support.model_stream.config import model_stream_replay
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import close_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_test_workspace,
)


def _prepare_workspace(context: TestRunContext, model_port: int, gateway_port: int) -> Path:
    # 本场景只需要会话身份与模型回放，不复制通信场景的文件和工具配置。
    workspace = prepare_test_workspace(
        workspace_root=context.workspace_root,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(".bkyd/workspace-identity.json",),
    )
    config_path = install_test_workspace_config(
        workspace_root=workspace, config_path=Path.cwd() / "configs/tests/workspace/default.jsonc",
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    config = commentjson.loads(config_path.read_text(encoding="utf-8"))
    workspace_settings = config["settings"]["workspace"]
    workspace_settings.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = f"http://127.0.0.1:{gateway_port}"
    provider = workspace_settings["llm"]["providers"]["primary"]
    config["profiles"]["provider.primary"]["settings"]["model_options"].update(
        {"endpoint": f"http://127.0.0.1:{model_port}/v1", "api_key": "${BACKYARD_TEST_MODEL_API_KEY}"})
    provider["models"]["default"]["model"] = "e2e-stub-model"
    workspace_settings["llm"]["model_plans"]["default"].update(primary={"provider_id": "primary", "model_id": "default"}, fallbacks=[])
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return workspace


@pytest.fixture
def state_sync_web_assets(request: pytest.FixtureRequest) -> Path:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file() and (assets / "out/main.js").is_file(), assets
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    with (assets / "out/main.js").open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    (context.artifacts_dir / "assets.json").write_text(json.dumps({
        "path": str(assets), "prepared": bool(prepared), "main_sha256": digest,
    }, indent=2) + "\n", encoding="utf-8")
    return assets


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["connection_recovery", "goal_catalog", "messages", "transcript", "queue_configuration", "archive", "archive_route", "file_route", "thread_availability", "composer_notices"])
async def test_cross_end_state_sync_through_two_gateways(
    request: pytest.FixtureRequest, state_sync_web_assets: Path, scope: str,
    integration_service_ports: TestFilePorts,
) -> None:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    assert chromium, "跨端状态同步验收需要真实 Chromium"
    with model_stream_replay(
        context.artifacts_dir, runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion="two-gateways-workbench-goal-message-catalog-sync",
    ) as replay:
        recovery = scope == "connection_recovery"
        trace = context.artifacts_dir / "background.jsonl"
        async with open_communication_triad(
            context, _prepare_workspace, entry_nodes=("a",) if recovery else ("a", "c"),
            gateway_asgi_apps={"a": "tests.integration.clients.web.gateway_recovery_search:app"} if recovery else None,
            backend_asgi_app="tests.support.e2e_control.backend_app:app",
            backend_environment={**replay.environment, "LITELLM_LOCAL_MODEL_COST_MAP": "true", "BACKYARD_TEST_MODEL_API_KEY": "e2e-local-model-key"},
            gateway_environment={"BACKYARD_WEB_ASSETS": str(state_sync_web_assets), "BACKYARD_TEST_RECOVERY_TRACE": str(trace)},
        ) as nodes:
            source, target, secondary = nodes["a"], nodes["b"], nodes["c"]
            assert source.gateway is not None and target.gateway is not None and secondary.gateway is not None
            if recovery:
                (source.workspace / "local-health.txt").write_text("LOCAL_WORKBENCH_READY\n", encoding="utf-8")
                remote = psutil.Process(target.gateway.process.pid)

                loop = asyncio.get_running_loop()
                background, resume = await prepare_search(nodes, trace)

                def control_gateway(operation: str) -> dict[str, object]:
                    if operation in {"background", "continuation"}:
                        check = background if operation == "background" else resume
                        return asyncio.run_coroutine_threadsafe(check(), loop).result(timeout=90)
                    if operation == "restart":
                        previous = source.gateway
                        assert previous and source.gateway_start and previous.process.poll() is None
                        close_gateway_process(previous, force=True)
                        source.gateway = source.gateway_start()
                        return {"before": previous.process.pid, "after": source.gateway.process.pid}
                    assert operation in {"suspend", "resume"} and target.gateway.process.poll() is None
                    if operation == "suspend":
                        remote.suspend()
                    else:
                        remote.resume()
                    return {"pid": remote.pid}

                replay.control.bind_process_control("gateway", control_gateway)
            if scope == "file_route":
                def interrupt_file_route(operation: str) -> dict[str, str]:
                    assert operation == "interrupt"
                    source.interrupt_tunnel_to(target)
                    return {"route": "a->b"}

                replay.control.bind_process_control("file-route", interrupt_file_route)
            if scope in {"transcript", "thread_availability"}:
                replay.control.bind_process_control("b", target.restart_backend)
            configuration = commentjson.loads((target.workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))
            endpoint = configuration["profiles"]["provider.primary"]["settings"]["model_options"]["endpoint"]
            interactions = build_cassette(
                asset_id="cross-end-state-sync", model="e2e-stub-model", url=endpoint + "/chat/completions",
                frames=chat_completion_frames(
                    response_id="cross-end-sync", model="e2e-stub-model",
                    deltas=[{"role": "assistant", "content": "原身份消息只执行一次。"}], finish_reason="stop",
                ),
            ).raw["interactions"]
            environment = {
                **os.environ, **replay.environment,
                "BACKYARD_SYNC_MODEL_INTERACTIONS": json.dumps(interactions),
                "BACKYARD_SYNC_MODEL_ENDPOINT": endpoint,
                "BACKYARD_SYNC_SCOPE": scope,
                "BACKYARD_SYNC_BASE_URL": f"http://127.0.0.1:{source.gateway.port}",
                "BACKYARD_SYNC_SECONDARY_URL": f"http://127.0.0.1:{secondary.gateway.port}",
                "BACKYARD_SYNC_TARGET_GATEWAY": target.gateway_id,
                "BACKYARD_SYNC_LOCAL_GATEWAY": source.gateway_id,
                "BACKYARD_SYNC_LOCAL_WORKSPACE": source.workspace_id,
                "BACKYARD_SYNC_WORKSPACE": target.workspace_id,
                "BACKYARD_SYNC_WORKSPACE_PATH": str(target.workspace),
                "BACKYARD_SYNC_ARTIFACTS": str(context.artifacts_dir),
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
            }
            if recovery:
                environment["BACKYARD_SYNC_SECONDARY_URL"] = environment["BACKYARD_SYNC_BASE_URL"]
                environment["BACKYARD_SYNC_TARGET_GATEWAY"] = source.gateway_id
                environment["BACKYARD_SYNC_WORKSPACE"] = source.workspace_id
            if recovery or scope == "archive_route" and os.getenv("BACKYARD_TEST_ARCHIVE_THEME_CONTRAST") == "1":
                environment["BACKYARD_SYNC_CHROMIUM_CDP_PORT"] = str(integration_service_ports.port("archive-theme-cdp"))
            if scope == "composer_notices":
                environment["BACKYARD_SYNC_NATIVE_URL"] = f"http://127.0.0.1:{target.gateway.port}"
                environment["BACKYARD_SYNC_ENTRY_PRINCIPAL"] = principal_ref_for_gateway(source.gateway_id)
            command = [
                *bounded_command_args(context.project_root),
                "--memory-limit-kb", "4194304", "--timeout-seconds", "360" if scope in {"archive", "file_route", "transcript", "connection_recovery"} else "240", "--",
                "bun", "tests/integration/clients/web/cross_end_state_sync.mjs",
            ]
            log = context.artifacts_dir / "browser.log"
            with chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium") as temporary:
                environment.update(temporary)
                with log.open("x", encoding="utf-8") as output:
                    try:
                        completed = await asyncio.to_thread(
                            subprocess.run, command, cwd=context.project_root, env=environment,
                            stdout=output, stderr=subprocess.STDOUT, check=False,
                        )
                    finally:
                        if recovery and remote.is_running() and remote.status() == psutil.STATUS_STOPPED:
                            remote.resume()
            (context.artifacts_dir / "browser-process.json").write_text(json.dumps({
                "command": command, "exit_code": completed.returncode,
                "boundary": ("two Workbench contexts on A, A→B/C over localhost SSH, suspended B, first page EOF on A"
                             if recovery else "real Workbench, A/C→B, localhost SSH, B owns the observed Workspace/Backend, model_stream replay"),
            }, indent=2) + "\n", encoding="utf-8")
            assert completed.returncode == 0, log.read_text(encoding="utf-8")
            result = json.loads((context.artifacts_dir / "state-sync.json").read_text(encoding="utf-8"))
            assert result["status"] == "passed", result
            if recovery:
                assert_recovery_dispatch(context.artifacts_dir, result["background"])
                assert result["background"]["runId"] == result["continuation"]["runId"]
                timings = {}
                for phase in ("baseline", "degraded"):
                    first, *warm = result[phase]
                    assert len(warm) == 20
                    timings[phase] = {metric: distribution([sample[metric] for sample in warm])
                                      for metric in ("directoryMs", "composerMs", "fileMs")}
                    for hop in range(3):
                        path = first["hops"][hop]["path"]
                        timings[phase][path] = distribution([sample["hops"][hop]["ms"] for sample in warm])
                backend = (context.artifacts_dir / "backend-a/c3-backend.stderr.log").read_text(encoding="utf-8").splitlines()
                windows = [result["dualIdle"], result["idle"]]
                for window in windows:
                    window["backend"] = [line for line in backend if "uvicorn.access" in line
                                         and window["startedAt"] <= line[:24] <= window["finishedAt"]]
                (context.artifacts_dir / "connection-latency.json").write_text(
                    json.dumps({"timings": timings, "idle": windows}, indent=2) + "\n", encoding="utf-8",
                )
                for phase, metrics in timings.items():
                    first, *warm = result[phase]
                    assert all(hop["ms"] <= 3000 for hop in first["hops"])
                    assert len({hop["requestId"] for sample in warm for hop in sample["hops"]}) == 60
                    assert max(hop["bytes"] for sample in warm for hop in sample["hops"]) <= 512 * 1024
                    for name, measured in metrics.items():
                        if name.startswith("/"):
                            assert measured["p95_ms"] <= 500 and measured["max_ms"] <= 1500, metrics
                        else:
                            assert measured["max_ms"] <= 2000, metrics
                    assert metrics["directoryMs"]["p95_ms"] <= 1000, metrics
            if scope == "composer_notices":
                evidence = result["composerNotices"]
                assert evidence["confirmedRequestId"] and evidence["archivedAndRestored"]
                assert evidence["revokedRead"] == evidence["revokedWrite"] == 403
                assert evidence["revokedObservation"] and evidence["survivingObservation"]
                assert evidence["recoveredWithoutReopeningDetail"]
            if scope == "archive_route":
                evidence = result["archiveRoutes"]
                assert all(evidence[key] for key in (
                    "ambiguousRejected", "reopened", "appliedAfterSelectionChanged", "selectedRouteRevoked", "latePageIgnored",
                )), evidence
                catalog_request = result["explicitCatalogRequestId"]
                target_log = (context.artifacts_dir / "gateway-b/gateway.stderr.log").read_text(encoding="utf-8")
                assert any(f'request_id="{catalog_request}"' in line and "GET /api/v1/session-catalog/roots" in line
                           and "uvicorn.access" in line for line in target_log.splitlines()), catalog_request
                samples = result["archiveSamples"]["warm"]
                measured = distribution([sample["ms"] for sample in samples])
                assert len(samples) == 20 and all(sample["requestId"] for sample in samples)
                (context.artifacts_dir / "archive-latency.json").write_text(
                    json.dumps({**result["archiveSamples"], "distribution": measured}, indent=2) + "\n",
                    encoding="utf-8",
                )
                assert measured["p95_ms"] <= 500 and measured["max_ms"] <= 1500, measured
            if scope == "transcript":
                assert result["offlineComposer"]["postedOnce"] is True
                assert result["offlineComposer"]["requestId"]
                reads = result["threadControlReads"]
                warm = reads["warm"]
                measured = distribution([sample["ms"] for sample in warm])
                (context.artifacts_dir / "thread-control-latency.json").write_text(
                    json.dumps({**reads, "distribution": measured}, indent=2) + "\n", encoding="utf-8",
                )
                assert len(warm) == 20
                assert len({sample["requestId"] for sample in [reads["first"], *warm]}) == 21
                assert max(sample["bytes"] for sample in warm) <= 512 * 1024
                assert measured["p95_ms"] <= 500 and measured["max_ms"] <= 1500, measured
            if scope == "thread_availability":
                evidence = result["availability"]
                assert all(evidence[key] for key in (
                    "backendRestarted", "staleMenuBlocked", "heldConfirmationBlocked", "draftPreserved",
                    "noReplay", "archiveProgressAndRestore", "coldIdentityAndTargetIsolation",
                )), evidence
                assert evidence["independentWorkspace"] == source.workspace_id
                assert evidence["realtimeConnections"] == 1
            if scope == "file_route":
                evidence = result["fileRoute"]
                assert evidence["reopened"] and evidence["otherSubscriptionUnchanged"], evidence
                idle_windows = result["fileRouteIdle"]
                assert [window["split"] for window in idle_windows] == [False, True]
                backend_log = context.artifacts_dir / "backend-b/c3-backend.stderr.log"
                observations = [
                    line for line in backend_log.read_text(encoding="utf-8").splitlines()
                    if "logger=uvicorn.access" in line and any(
                        endpoint in line for endpoint in ("/health", "/diagnostic", "/runtime-check", "/api/v1/workspace/files")
                    )
                ]
                for window in idle_windows:
                    window["backendRequests"] = [
                        line for line in observations if window["startedAt"] <= line[:24] <= window["finishedAt"]
                    ]
                (context.artifacts_dir / "file-idle-observations.json").write_text(
                    json.dumps(idle_windows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
                )
                assert all(
                    not any("/api/v1/workspace/files" in line for line in window["backendRequests"])
                    for window in idle_windows
                ), idle_windows
            if scope not in {"goal_catalog", "archive"}:
                return
            measurements = {
                endpoint: {
                    "first": samples["first"],
                    "warm": distribution([sample["ms"] for sample in samples["warm"]]),
                    "bytes": [sample["bytes"] for sample in samples["warm"]],
                    "requests": [{key: sample[key] for key in ("ms", "bytes", "requestId", "status")}
                                 for sample in samples["warm"]],
                }
                for endpoint, samples in result["samples"].items()
            }
            assert all(value["warm"]["sample_count"] == 20 for value in measurements.values())
            if scope == "goal_catalog":
                measurements["navigation"] = {
                    "first": result["navigation"][0],
                    "warm": distribution([sample["ms"] for sample in result["navigation"][1:]]),
                    "directory_warm": distribution([sample["directoryMs"] for sample in result["navigation"][1:]]),
                    "composer_warm": distribution([sample["composerMs"] for sample in result["navigation"][1:]]),
                    "samples": result["navigation"],
                    "boundary": "关闭编辑器→工作区列表→当前工作区→目录页→真实点击会话→可编辑Composer；localhost SSH联邦完整耗时",
                }
            (context.artifacts_dir / "measurements.json").write_text(
                json.dumps(measurements, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
            for endpoint, measured in measurements.items():
                if endpoint == "navigation":
                    assert measured["directory_warm"]["p95_ms"] <= 1000, measured
                    assert measured["directory_warm"]["max_ms"] <= 2000, measured
                    assert max(sample["composerMs"] for sample in measured["samples"]) <= 2000, measured
                    assert measured["warm"]["p95_ms"] <= 1000, measured
                    assert measured["warm"]["max_ms"] <= 2000, measured
                else:
                    assert measured["first"]["ms"] <= 3000, measured
                    assert measured["warm"]["p95_ms"] <= 500, measured
                    assert measured["warm"]["max_ms"] <= 1500, measured
                    assert max(measured["bytes"]) <= 512 * 1024, measured
            if scope == "archive":
                assert result["threadPicker"]["firstMs"] <= 3000, result["threadPicker"]
                assert result["threadPicker"]["filterMs"] <= 1500, result["threadPicker"]
                assert result["threadPicker"]["ms"] <= 2000, result["threadPicker"]
                for measured_page in result["archivePages"].values():
                    assert measured_page["firstMs"] <= 3000, measured_page
                    assert measured_page["nextMs"] <= 1500, measured_page
                backend_log = context.artifacts_dir / "backend-b/c3-backend.stderr.log"
                observations = [
                    line for line in backend_log.read_text(encoding="utf-8").splitlines()
                    if "logger=uvicorn.access" in line and any(
                        endpoint in line for endpoint in ("/health", "/diagnostic", "/runtime-check")
                    )
                ]
                idle_windows = [result["dualIdle"], result["idle"]]
                for idle in idle_windows:
                    idle["backendHealthAndDiagnosticRequests"] = [
                        line for line in observations if idle["startedAt"] <= line[:24] <= idle["finishedAt"]
                    ]
                (context.artifacts_dir / "idle-observations.json").write_text(
                    json.dumps(idle_windows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
                )
                assert all(not idle["backendHealthAndDiagnosticRequests"] for idle in idle_windows), idle_windows
