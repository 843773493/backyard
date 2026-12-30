"""通过真实 Workbench 界面管理 Gateway、Workspace 与新建工作区插件配置。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

import commentjson
import httpx
import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.plugin_package import native_plugin_target
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.service_plugin_probe import NODE_PLUGIN, PYTHON_PLUGIN
from tests.support.workspaces import (
    clear_test_provider_api_keys,
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture
def plugin_gateway_port(request: pytest.FixtureRequest) -> Iterator[int]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    port = integration_ports_for_file(Path(request.node.path)).port(20)
    (context.artifacts_dir / "port-allocation.json").write_text(
        json.dumps({"gateway": port}) + "\n", encoding="utf-8",
    )
    yield port


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["single", "batch"])
async def test_service_plugin_management_ui_installs_and_edits_each_owner(
    request: pytest.FixtureRequest,
    integration_workspace_config_path: str,
    web_workbench_assets: Path,
    scenario: str,
    plugin_gateway_port: int,
    plugin_source: dict,
) -> None:
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium, "插件管理 UI 验收需要真实 Chromium"
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    # 参数化场景各持有自己的来源和私有引用，不能将前一 Gateway 的秘密引用带入新 Home。
    workspace_root = prepare_default_test_workspace(workspace_root=context.workspace_root / scenario,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills", fresh_identity=True)
    config_path = install_test_workspace_config(workspace_root=workspace_root,
        config_path=Path(integration_workspace_config_path), schema_path=Path.cwd() / "configs/workspace_schema.jsonc")
    configuration = commentjson.loads(config_path.read_text(encoding="utf-8"))
    clear_test_provider_api_keys(configuration)
    configuration["settings"]["workspace"].setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = f"http://127.0.0.1:{plugin_gateway_port}"
    config_path.write_text(json.dumps(configuration, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    package_path = context.artifacts_dir / "ui-plugin-package.zip"
    version_start_count = context.artifacts_dir / "failed-version-start-count.txt"
    # 故障由真实插件首次 ready 回执触发，显式重启复用同一不可变包。
    python_entry = PYTHON_PLUGIN.replace(
        "mode = sys.argv[1] if len(sys.argv) > 1 else ''",
        "mode = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if mode == 'bad-ready-once':\n"
        "    from pathlib import Path\n"
        f"    count_path = Path({str(version_start_count)!r})\n"
        "    count = int(count_path.read_text()) if count_path.exists() else 0\n"
        "    count_path.write_text(str(count + 1))\n"
        "    mode = 'bad-ready' if count == 0 else ''",
    )
    manifest = {
        "manifest_version": 1, "package_id": "ui.preference-probe", "version": "1.0.0", "name": "UI 配置验证包",
        "extension_contract_version": 1,
        "plugins": [
            {"id": "gateway-preference", "name": "Gateway 偏好", "instance_scope": "gateway",
             "requires": [{"extension_point": "configuration", "version": 1}],
             "contributes": {"configuration": {"type": "object", "additionalProperties": False,
                 "properties": {"label": {"type": "string"},
                     "credential": {"type": "string", "minLength": 8, "writeOnly": True}}}}},
            {"id": "workspace-preference", "name": "工作区偏好", "instance_scope": "workspace",
             "requires": [{"extension_point": "configuration", "version": 1}],
             "contributes": {"configuration": {"type": "object", "additionalProperties": False,
                 "properties": {"label": {"type": "string"},
                     "credential": {"type": "string", "minLength": 8, "writeOnly": True}}}}},
        ],
    }
    target_environment = native_plugin_target("python", "node") if scenario == "single" else {}
    if scenario == "single":
        manifest["target"] = target_environment
        for plugin, runtime in zip(manifest["plugins"], ("python", "node"), strict=True):
            plugin.update({"runtime": runtime, "entrypoint": ["entry.py" if runtime == "python" else "entry.mjs"],
                "management_protocol_version": 1})
            plugin["requires"].append({"extension_point": "services", "version": 1})
            plugin["contributes"]["services"] = [{"service_id": "echo", "service_type": "terminal", "protocol": "http"}]
        manifest["plugins"].append({
            "id": "workspace-guide", "name": "工作区指南", "instance_scope": "workspace",
            "requires": [{"extension_point": "skills", "version": 1}],
            "contributes": {"skills": [{"id": "guide", "path": "guides/ui"}]},
        })
    if scenario == "batch":
        manifest["plugins"].append({
            "id": "workspace-required", "name": "缺少必填参数", "instance_scope": "workspace",
            "requires": [{"extension_point": "configuration", "version": 1}],
            "contributes": {"configuration": {"type": "object", "required": ["label"],
                "properties": {"label": {"type": "string"}}}},
        })
    def write_package(path: Path, package: dict) -> None:
        with ZipFile(path, "w") as archive:
            archive.writestr("plugin.jsonc", json.dumps(package, ensure_ascii=False))
            if scenario == "single":
                archive.writestr("entry.py", python_entry)
                archive.writestr("local_module.py", "VALUE = 1\n")
                archive.writestr("entry.mjs", NODE_PLUGIN)
                archive.writestr("guides/ui/SKILL.md", "---\nname: ui-package-guide\n"
                    f"description: UI 插件包指南\n---\nUI_SKILL_{package['version']}\n")

    write_package(package_path, manifest)
    version_paths = []
    incompatible_packages = []
    workspace_only_paths = []
    if scenario == "single":
        for version in ("1.0.0", "1.1.0"):
            candidate = copy.deepcopy(manifest)
            candidate["package_id"] = "ui.workspace-only"
            candidate["name"] = "仅工作区插件包"
            candidate["version"] = version
            candidate.pop("target")
            candidate["plugins"] = [copy.deepcopy(manifest["plugins"][1])]
            workspace_plugin = candidate["plugins"][0]
            for field in ("runtime", "entrypoint", "management_protocol_version"):
                workspace_plugin.pop(field)
            workspace_plugin["requires"] = [{"extension_point": "configuration", "version": 1}]
            workspace_plugin["contributes"].pop("services")
            path = context.artifacts_dir / f"workspace-only-{version}.zip"
            write_package(path, candidate)
            workspace_only_paths.append(str(path))
        for version in ("1.1.0", "2.0.0", "3.0.0"):
            candidate = copy.deepcopy(manifest)
            candidate["version"] = version
            if version == "2.0.0":
                for plugin in candidate["plugins"]:
                    if "configuration" in plugin["contributes"]:
                        plugin["contributes"]["configuration"]["properties"]["label"] = {"type": "number"}
            if version == "3.0.0":
                candidate["plugins"][0]["entrypoint"].append("bad-ready-once")
            path = context.artifacts_dir / f"ui-plugin-package-{version}.zip"
            write_package(path, candidate)
            version_paths.append(str(path))
        for index, runtime in enumerate(("node", "python")):
            current_runtime = target_environment[runtime]
            assert isinstance(current_runtime, dict)
            candidate = copy.deepcopy(manifest)
            candidate["version"] = f"8.0.{index}"
            candidate["target"][runtime]["abi"] = "0"
            path = context.artifacts_dir / f"incompatible-{runtime}.zip"
            write_package(path, candidate)
            incompatible_packages.append({"path": str(path), "version": candidate["version"],
                "runtime": "Node" if runtime == "node" else "Python",
                "required": f"{candidate['target'][runtime]['version']}/0",
                "actual": f"{current_runtime['version']}/{current_runtime['abi']}"})
        # 同一不可变新版包同时供来源安装与后续显式切版消费，不另造模型或安装实现。
        content = Path(version_paths[0]).read_bytes()
        plugin_source["content"] = content
        plugin_source["artifact"] = {
            "package_id": manifest["package_id"], "package_version": "1.1.0", "target": manifest["target"],
            "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
            "url": plugin_source["base_url"] + "/plugin.zip", "filename": "ui-plugin-package-1.1.0.zip",
        }
        plugin_source["release_download"].set()
    if scenario == "batch":
        candidate = {**manifest, "version": "1.1.0"}
        source_package = context.artifacts_dir / "batch-update-source.zip"
        write_package(source_package, candidate)
        content = source_package.read_bytes()
        plugin_source["content"] = content
        plugin_source["artifact"] = {
            **plugin_source["artifact"], "package_id": candidate["package_id"], "package_version": candidate["version"],
            "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
        }
        incompatible = native_plugin_target("python")
        incompatible["architecture"] = "arm64" if incompatible["architecture"] == "x64" else "x64"
        plugin_source["extra_artifacts"] = [{
            **plugin_source["artifact"], "package_version": "2.0.0", "target": incompatible,
        }]
        plugin_source["release_download"].set()
    home = context.backyard_home_for_node(request.node.nodeid)
    new_workspace_path = context.workspace_root / f"created-{context.run_root.name}-{scenario}"
    later_workspace_path = context.workspace_root / f"later-{context.run_root.name}-{scenario}"
    if scenario == "single":
        # 新目录及插件绑定必须由产品创建；只准备该隔离 Home 的正常用户配置。
        assert not new_workspace_path.exists() and not later_workspace_path.exists()
        user_config = home / "config/workspace.jsonc"
        user_config.parent.mkdir(parents=True, exist_ok=True)
        configuration["$schema"] = "./workspace_schema.jsonc"
        user_config.write_text(json.dumps(configuration, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    gateway = start_gateway_process(workspace_root=workspace_root, default_backend_url=None,
        port=plugin_gateway_port, backyard_home=home,
        artifacts_dir=context.artifacts_dir / "gateway", extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)})
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=30) as client:
            health = client.get("/api/gateway/health").raise_for_status().json()["data"]
            workspace_list = client.get("/api/gateway/workspaces").raise_for_status().json()["data"]
            assert workspace_list["active_workspace"]
            assert workspace_list["active_workspace"]["gateway_id"] == health["gateway_id"]
            if scenario in {"single", "batch"}:
                source_path = "/api/gateway/config/sources/gateway_mutable_override"
                document = client.get(source_path).raise_for_status().json()["data"]
                source = commentjson.loads(document["jsonc"])
                source["settings"]["gateway"].setdefault("plugins", {})["sources"] = {"entries": [{
                    "source_id": "proof", "protocol_version": 1, "base_url": plugin_source["base_url"], "enabled": True,
                }]}
                saved = client.put(source_path, json={
                    "gateway_id": health["gateway_id"], "source_key": "gateway_mutable_override", "jsonc": json.dumps(source),
                    "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
                    "base_layer_digest": document["layer_digest"], "expected_active_revision": document["active_revision"],
                    "expected_active_digest": document["active_digest"], "idempotency_key": "plugin-ui-source",
                }).raise_for_status().json()["data"]
                assert saved["edit"]["state"] == "active", saved
        result_path = context.artifacts_dir / "plugin-management-ui.json"
        cdp_port = integration_ports_for_file(Path(request.node.path)).port(22)
        driver = Path(__file__).with_name("plugin_batch_management_ui.mjs" if scenario == "batch" else "service_plugin_management_ui.mjs")
        environment = os.environ | {
            "BACKYARD_PLUGIN_UI_FIXTURE": json.dumps({"baseUrl": f"http://127.0.0.1:{gateway.port}",
                "cdpPort": cdp_port,
                "packagePath": str(package_path), "versionPaths": version_paths,
                "workspaceOnlyPaths": workspace_only_paths,
                "newWorkspacePath": str(new_workspace_path), "laterWorkspacePath": str(later_workspace_path),
                "incompatiblePackages": incompatible_packages,
                "sourceArtifact": plugin_source["artifact"] if scenario == "single" else None,
                "sourceBaseUrl": plugin_source["base_url"],
                "artifacts": str(context.artifacts_dir), "resultPath": str(result_path)}),
            "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium,
            "BACKYARD_PLUGIN_UI_CDP_PORT": str(cdp_port),
        }
        command = ["bun", str(driver)]
        # 完整场景创建两个真实工作区，实测 300 秒时仍在执行卸载前核验。单步期限由浏览器断言保留。
        timeout_seconds = 450 if scenario == "single" else 300
        stdout_path = context.artifacts_dir / "browser.stdout.raw"
        stderr_path = context.artifacts_dir / "browser.stderr.raw"
        receipt_path = context.artifacts_dir / "browser-process.json"
        with (
            chromium_temporary_environment(context.runtime_root_for_node(request.node.nodeid) / "chromium-tmp") as temporary,
            stdout_path.open("wb") as stdout,
            stderr_path.open("wb") as stderr,
        ):
            try:
                run = await asyncio.to_thread(subprocess.run, command, cwd=Path.cwd(), env=environment | temporary,
                    stdout=stdout, stderr=stderr, timeout=timeout_seconds, check=False)
            except subprocess.TimeoutExpired as error:
                receipt_path.write_text(json.dumps({"command": command, "timed_out": True,
                    "timeout_seconds": timeout_seconds}, indent=2) + "\n", encoding="utf-8")
                error.add_note(f"浏览器原始输出：{stdout_path}；{stderr_path}")
                raise
        receipt_path.write_text(json.dumps({"command": command, "exit_code": run.returncode}, indent=2) + "\n",
            encoding="utf-8")
        assert run.returncode == 0, f"真实插件管理 UI 失败：\n{stderr_path.read_text(encoding='utf-8', errors='replace')}\n{result_path}"
        result = json.loads(result_path.read_text(encoding="utf-8"))
        assert result["phase"] == "complete" and not result["pageErrors"]
        if scenario == "batch":
            assert result["targetFrozen"] and result["partialFailure"] and result["lostResponseQueried"]
            assert result["defaultsOnly"] and result["cancelledWithoutWrite"]
            assert result["scopedUpdate"] and result["installOnly"]
            assert plugin_source["calls"] == [
                {"path": "/catalog", "query": {"query": ["ui.preference-probe"]}},
                {"path": "/plugin.zip", "query": {}},
                {"path": "/catalog", "query": {"query": ["ui.preference-probe"]}},
                {"path": "/plugin.zip", "query": {}},
            ]
        else:
            assert {"gateway", "workspace", "defaults"} <= set(result["configOwners"])
            assert result["installed"] and result["uninstalled"]
            assert result["workspaceOnlyPackage"] == {"installScope": "gateway", "managementScope": "workspace", "versions": ["1.0.0", "1.1.0"],
                "uninstalled": ["1.0.0", "1.1.0"], "configurationWrites": 0}
            assert result["pluginQuickAccess"]
            assert result["actualRuntimeLoop"] and result["reloadKeptInstances"]
            assert result["externalBindingActionsUpdated"]
            assert result["workspacePendingExpectation"]["sourceEnabled"] is False
            assert result["workspacePendingExpectation"]["activeEnabled"] is True
            assert result["gatewayPendingExpectation"]["sourceEnabled"] is False
            assert result["gatewayPendingExpectation"]["activeEnabled"] is True
            assert result["gatewayPendingExpectation"]["candidateRef"]
            assert result["gatewayPendingExpectation"]["policyPath"] == "runtime.gateway.process.health.request_timeout_seconds"
            assert result["gatewayPendingExpectation"]["policyCandidate"] == result["gatewayPendingExpectation"]["policyBefore"] + 1
            assert result["gatewayPendingExpectation"]["instanceId"]
            assert result["gatewayRestartedIndependently"]
            assert result["declarativeSkillLoop"]
            assert result["declarativeSkillVersions"] == ["1.0.0", "1.1.0"]
            assert len(result["incompatibleInstalls"]) == len(incompatible_packages) == 2
            assert all(item["status"] == "failed" and item["bindingKept"]
                for item in result["incompatibleInstalls"])
            assert result["sourceUpdate"]["artifact"]["digest"] == plugin_source["artifact"]["digest"]
            assert result["sourceUpdate"]["status"] == "succeeded"
            assert plugin_source["calls"] == [
                # 提交前用原检索词复核用户确认的目录页及制品。
                {"path": "/catalog", "query": {"query": ["ui.preference-probe"]}},
                {"path": "/catalog", "query": {"query": ["ui.preference-probe"]}},
                {"path": "/plugin.zip", "query": {}},
            ]
            assert result["runtimeVersions"] == ["1.1.0", "1.0.0", "1.0.0"]
            assert result["failedVersion"]["binding"]["package_version"] == "3.0.0"
            assert result["failedVersion"]["state"] == "failed"
            assert result["failedVersion"]["instance"] is None
            assert result["explicitRetry"]["instance"]["package_version"] == "3.0.0"
            runtime_updates = result["runtimeStatusRealtime"]
            assert runtime_updates["path"] == "/api/gateway/service-plugins/status/events"
            assert runtime_updates["staleStatus"] == runtime_updates["stalePollState"] == "ready"
            assert runtime_updates["renderedState"] == "stopped" and runtime_updates["staleResponses"] == 1
            subscription = result["runtimeStatusSubscription"]
            assert subscription["path"] == runtime_updates["path"] and subscription["method"] == "POST"
            assert subscription["responseStatus"] == 200
            assert subscription["releasedOnScope"] == "defaults" and subscription["closedOnScopeChange"]
            assert version_start_count.read_text(encoding="utf-8") == "3", "仅首次失败、显式重启及显式配置重新启用创建"
            assert len(result["activationTimings"]) == 4
            assert all(item["milliseconds"] > 0 and item["state"] == "ready" for item in result["activationTimings"])
            batch_versions = result["batchVersionPreservation"]
            assert batch_versions["cleanup"]
            assert [(item["scope"], item["enabled"], item["bindings"])
                for item in batch_versions["confirmations"]] == [
                    ("gateway", False, ["gateway-preference@1.0.0"]),
                    ("gateway", True, ["gateway-preference@1.0.0"]),
                    ("workspace", False, ["workspace-preference@1.0.0", "workspace-guide@1.1.0"]),
                    ("workspace", True, ["workspace-preference@1.0.0", "workspace-guide@1.1.0"]),
                ]
            assert batch_versions["gateway"]["disabled"] == {
                "bindingVersion": "1.0.0", "enabled": False, "state": "stopped",
            }
            assert batch_versions["gateway"]["enabled"] == {
                "bindingVersion": "1.0.0", "enabled": True, "state": "ready", "echoVersion": "1.0.0",
            }
            workspace_disabled = batch_versions["workspace"]["disabled"]
            assert workspace_disabled["preferenceVersion"] == "1.0.0"
            assert workspace_disabled["preferenceEnabled"] is False
            assert workspace_disabled["preferenceState"] == "stopped"
            assert workspace_disabled["guideVersion"] == "1.1.0"
            assert workspace_disabled["guideEnabled"] is False
            assert workspace_disabled["guideState"] == "stopped"
            assert workspace_disabled["guideDeclarative"] is True
            assert workspace_disabled["guideInstance"] is None
            assert batch_versions["workspace"]["enabled"] == {
                "preferenceVersion": "1.0.0", "preferenceEnabled": True, "preferenceState": "ready",
                "preferenceEchoVersion": "1.0.0", "guideVersion": "1.1.0", "guideEnabled": True,
                "guideDeclarative": True, "guideState": "stopped", "guideInstance": None,
            }
            assert result["closedBindingBlockedUninstall"]
            assert result["defaultsCreatedIndependentInstance"] and result["clearedDefaultsOnlyAffectFuture"]
            assert result["createdWorkspaceBlockedUninstall"]
            assert result["newWorkspace"]["workspace_id"] != result["owner"]["workspaceId"]
            assert all(not psutil.pid_exists(pid) for pid in result["exitedPids"])
            packages_root = context.backyard_home_for_node(request.node.nodeid) / "plugins/packages/ui.preference-probe"
            assert not packages_root.exists(), "完整卸载后包版本目录仍存在"
            assert result["explicitVersionSwitch"] and result["installKeptBindings"]
            assert result["disabledVersionStayedDisabled"] and result["invalidVersionKeptBinding"]
            assert result["referencedUninstall"]["status"] == 409
            assert result["workspaceHandoff"]["workspace_id"] == result["owner"]["workspaceId"]
            assert {scope: len(reads) for scope, reads in result["scopeReads"].items()} == {
                "gateway": 3, "workspace": 3, "defaults": 3,
            }
    finally:
        close_gateway_process(gateway)
