"""真实双 Gateway／Workbench 验证来源绑定与共享来源旧草稿冲突。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import pytest
from backyard_process_runtime import bounded_command_args

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.support.paths import chromium_temporary_environment
from tests.support.target_gateway_network import TargetGatewayNetwork


@pytest.fixture(autouse=True)
def ownership_scene(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
    integration_workspace_config_path: str,
) -> Path:
    """启动前只准备本场景输入；两工作区由原网络装具复制同一显式父引用。"""
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SETTINGS_OWNER_WEB_ASSETS"))
    assert (assets / "version.json").is_file()
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    shared = context.runtime_root_for_node("shared-source") / "shared-parent.jsonc"
    shared.parent.mkdir(parents=True, exist_ok=True)
    source = Path(integration_workspace_config_path)
    document = commentjson.loads(source.read_text(encoding="utf-8"))
    shared.write_text(json.dumps({"config_version": 7, "extends": "user:workspace_local",
        "profiles": document.get("profiles", {}), "settings": {"workspace": {
        "llm": document["settings"]["workspace"]["llm"],
        "agents": {"shared-review": {"name": "共享审查 Agent", "model_plan_id": "default", "instructions": {"system_prompt": "审查。"}}},
    }}}) + "\n", encoding="utf-8")
    document["extends"] = str(shared)
    plans = document["settings"]["workspace"]["llm"]["model_plans"]
    plans["workspace-only"] = {**plans["default"], "name": "工作区专属方案"}
    source.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return shared


def test_settings_remote_owner_and_shared_source_stale_draft(
    target_gateway_network: TargetGatewayNetwork, ownership_scene: Path,
) -> None:
    network, shared = target_gateway_network, ownership_scene
    context = network.context
    executable = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert executable, "来源归属验收需要真实 Chromium"
    gateway_a, gateway_b = network.gateway_ids
    initial_documents = []
    for client, workspace in zip(network.clients, network.workspace_roots, strict=True):
        assert commentjson.loads((workspace / ".bkyd/workspace.jsonc").read_text(encoding="utf-8"))["extends"] == str(shared)
        directory = client.get("/api/v1/config/sources").raise_for_status().json()["data"]
        assert {"user", "user_local", "workspace", "inline", "source"} <= {item["layer"] for item in directory["sources"]}
        entry, = [item for item in directory["sources"] if item["layer"] == "source"]
        document = client.get(f"/api/v1/config/sources/{entry['source_key']}").raise_for_status().json()["data"]
        assert document["jsonc"].encode("utf-8") == shared.read_bytes()
        initial_documents.append(document)
    assert initial_documents[0]["source_key"] == initial_documents[1]["source_key"]
    assert initial_documents[0]["file_digest"] == initial_documents[1]["file_digest"]
    (context.artifacts_dir / "shared-source-before-browser.json").write_text(json.dumps(initial_documents,
        ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    topology = json.loads((context.artifacts_dir / "topology.json").read_text(encoding="utf-8"))
    remote_name = "来源归属 Gateway B"
    response = network.clients[0].post("/api/gateway/remote-gateways", json={
        "name": remote_name, "host": "127.0.0.1", "port": 22, "username": "source-owner",
        "private_key_path": topology["private_key"], "remote_gateway_port": topology["ports"][3],
    })
    assert response.status_code == 200, response.text
    target, = [item for item in response.json()["data"]["items"] if item["gateway_id"] == gateway_b]
    connection, = target["remote_gateways"]
    assets = Path(os.environ["BACKYARD_WEB_ASSETS"])
    main_digest = hashlib.sha256((assets / "out/main.js").read_bytes()).hexdigest()
    result_path = context.artifacts_dir / "source-ownership-result.json"
    command = [*bounded_command_args(context.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "180",
        "--", "node", "tests/integration/clients/web/settings_source_ownership.mjs"]
    with chromium_temporary_environment(context.runtime_root_for_node("browser") / "chromium-tmp") as temporary:
        run = subprocess.run(command, cwd=context.project_root, capture_output=True, check=False,
            timeout=195, env=os.environ | temporary | {
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable,
                "BACKYARD_SOURCE_OWNERSHIP_FIXTURE": json.dumps({"baseUrl": str(network.clients[0].base_url),
                    "gatewayA": gateway_a, "gatewayB": gateway_b, "workspaceId": network.workspace_id,
                    "remoteName": remote_name, "connectionId": connection["gateway_connection_id"],
                    "artifacts": str(context.artifacts_dir), "resultPath": str(result_path)}),
            })
    (context.artifacts_dir / "browser.stdout.raw").write_bytes(run.stdout)
    (context.artifacts_dir / "browser.stderr.raw").write_bytes(run.stderr)
    (context.artifacts_dir / "browser-process.json").write_text(json.dumps({"command": command,
        "exit_code": run.returncode, "assets": str(assets), "main_sha256": main_digest,
        "boundary": topology["transport_boundary"], "shared_source": str(shared)}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    assert hashlib.sha256((assets / "out/main.js").read_bytes()).hexdigest() == main_digest
    assert run.returncode == 0, f"{run.stderr.decode('utf-8', errors='replace')}\n{result_path}"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["phase"] == "complete" and result["pageErrors"] == []
    assert result["remoteOwner"]["gateway_id"] == gateway_b
    assert result["remoteOwner"]["navigation_gateway_id"] == gateway_a
    assert result["conflict"]["status"] == 409 and result["conflict"]["draft_preserved"]
    assert all(result["definitionSync"].values())
    # 保存后入口已解绑定，从原来源直接核验未被写回。
    remote = network.clients[1].get("/api/v1/config/sources/workspace_root_mutable_override").raise_for_status()
    assert remote.json()["data"]["jsonc"] == result["remoteOwner"]["saved_jsonc"]
    assert shared.read_bytes() == result["conflict"]["committed_jsonc"].encode("utf-8")
