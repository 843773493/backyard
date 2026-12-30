"""准备隔离安装包，并由原 Workspace 来源 CAS 启用开发工具插件。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import commentjson
import httpx

from app.gateway.plugins.packages import InstalledPluginPackage, PluginPackageStore
from configs import WORKSPACE_CONFIG_VERSION
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import observe_test_path
from tests.support.gateway_config import (
    prepare_test_home,
    set_test_workspace_plugin_defaults,
)
from tests.support.plugin_package import native_plugin_target

DEVELOPER_TOOLS_PLUGIN_IDS = frozenset({"terminal", "browser", "debugging"})
DEVELOPER_TOOLS_PACKAGE_ID = "backyard.developer-tools"


def prepared_developer_tools_installation(package_root: Path) -> InstalledPluginPackage:
    source = package_root.resolve(strict=True)
    installed = PluginPackageStore(source.parent.parent).get(DEVELOPER_TOOLS_PACKAGE_ID, source.name)
    if installed.root != source:
        raise ValueError("预备开发工具包路径与安装记录不一致")
    return installed


def seed_developer_tools_package(
    package_root: Path, backyard_home: Path, *, workspace_defaults: bool = False,
) -> Path:
    """为只验运行的场景播种已安装制品，按需启用新工作区默认绑定。"""
    installed = prepared_developer_tools_installation(package_root)
    package_id, version = installed.manifest.package_id, installed.manifest.version
    backyard_home = backyard_home.resolve()
    observe_test_path(backyard_home, "workspace")
    target_store = PluginPackageStore(backyard_home / "plugins" / "packages")
    target = target_store.root / package_id / version
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(installed.root, target)
    if workspace_defaults:
        builtin = read_jsonc_object(Path.cwd() / "configs/gateway_inline.jsonc")
        entries = builtin["settings"]["gateway"]["plugins"]["workspace_defaults"]["entries"]
        selected = [dict(entry, package_version=version) for entry in entries if entry["package_id"] == package_id]
        set_test_workspace_plugin_defaults(prepare_test_home(backyard_home), selected)
    return target


async def wait_for_workspace_plugin_handoff(
    client: httpx.AsyncClient, *, gateway_id: str, workspace_id: str,
) -> None:
    """等待 Gateway 的工作区创建动作结清，再冻结配置编辑基线。"""
    async with asyncio.timeout(30):
        while True:
            status = await client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
            status.raise_for_status()
            configuration = next((item for item in status.json()["data"]["workspace_configurations"]
                                  if item["workspace_id"] == workspace_id), None)
            if configuration is not None:
                if configuration["state"] == "ready":
                    return
                if configuration["state"] == "failed":
                    raise RuntimeError(f"工作区插件初始配置失败: {configuration}")
            await asyncio.sleep(0.1)


async def wait_for_developer_tools_plugins(
    client: httpx.AsyncClient, *, gateway_id: str, workspace_id: str,
    plugin_ids: tuple[str, ...], package_version: str, states: tuple[str, ...] = ("ready",),
) -> dict[str, dict[str, object]]:
    if not plugin_ids or len(set(plugin_ids)) != len(plugin_ids) or set(plugin_ids) - DEVELOPER_TOOLS_PLUGIN_IDS:
        raise ValueError(f"开发工具插件列表无效: {plugin_ids}")
    if not states:
        raise ValueError("开发工具插件等待状态不能为空")
    selected = set(plugin_ids)
    async with asyncio.timeout(30):
        while True:
            status = await client.post("/api/gateway/service-plugins/status", json={"gateway_id": gateway_id})
            status.raise_for_status()
            slots = [item for item in status.json()["data"]["plugins"]
                     if item["binding"]["package_id"] == DEVELOPER_TOOLS_PACKAGE_ID
                     and item["binding"]["package_version"] == package_version
                     and item["binding"]["plugin_id"] in selected
                     and item["binding"].get("workspace_id") == workspace_id
                     and item["binding"]["enabled"]]
            failed = [slot for slot in slots if slot["state"] == "failed"]
            if failed:
                raise RuntimeError(f"开发工具插件启动失败: {failed}")
            if len(slots) == len(selected) and all(slot["state"] in states for slot in slots):
                return {str(slot["binding"]["plugin_id"]): slot for slot in slots}
            await asyncio.sleep(0.1)


async def enable_developer_tools_plugins(
    client: httpx.AsyncClient, *, gateway_id: str, workspace_id: str,
    plugin_ids: tuple[str, ...], package_version: str,
) -> dict[str, dict[str, object]]:
    """经 Gateway 正式配置与生命周期入口启用已准备的插件。"""
    if not plugin_ids or len(set(plugin_ids)) != len(plugin_ids) or set(plugin_ids) - DEVELOPER_TOOLS_PLUGIN_IDS:
        raise ValueError(f"开发工具插件列表无效: {plugin_ids}")
    await wait_for_workspace_plugin_handoff(client, gateway_id=gateway_id, workspace_id=workspace_id)
    headers = {"X-Backyard-Workspace-Id": workspace_id, "X-Backyard-Target-Gateway-Id": gateway_id}
    source_path = f"/api/v1/workspaces/{workspace_id}/config/sources/workspace_root_mutable_override"
    # 插件交接可先于托管 Backend 的路由就绪，只等待该工作区明确的启动回执。
    async with asyncio.timeout(30):
        while True:
            loaded = await client.get(source_path, headers=headers)
            detail = loaded.json().get("detail") if loaded.status_code == 503 else None
            if not (isinstance(detail, dict) and detail.get("code") == "workspace_starting"
                    and detail.get("workspace_id") == workspace_id and detail.get("gateway_id") == gateway_id):
                loaded.raise_for_status()
                break
            await asyncio.sleep(0.2)
    document = loaded.json()["data"]
    config = commentjson.loads(document["jsonc"])
    workspace = config["settings"]["workspace"]
    entries = workspace.setdefault("plugins", {}).setdefault("runtime", {}).setdefault("entries", [])
    selected = set(plugin_ids)
    entries[:] = [entry for entry in entries if entry["package_id"] != DEVELOPER_TOOLS_PACKAGE_ID
                  or entry["plugin_id"] not in selected]
    entries.extend({"package_id": DEVELOPER_TOOLS_PACKAGE_ID, "package_version": package_version,
                    "plugin_id": plugin_id, "enabled": True} for plugin_id in plugin_ids)
    saved = await client.put(source_path, headers=headers, json={
        "gateway_id": gateway_id, "workspace_id": workspace_id,
        "source_key": "workspace_root_mutable_override",
        "jsonc": json.dumps(config, ensure_ascii=False, indent=2),
        "base_file_digest": document["file_digest"], "base_layer_revision": document["layer_revision"],
        "base_layer_digest": document["layer_digest"],
        "expected_active_revision": document["active_revision"],
        "expected_active_digest": document["active_digest"], "idempotency_key": uuid4().hex,
    })
    assert saved.status_code == 200, saved.text
    if saved.json()["data"]["edit"]["state"] != "active":
        raise RuntimeError(f"开发工具插件 {plugin_ids} 配置未生效: {saved.text}")
    return await wait_for_developer_tools_plugins(
        client, gateway_id=gateway_id, workspace_id=workspace_id,
        plugin_ids=plugin_ids, package_version=package_version,
        states=("sleeping", "ready"),
    )


def prepare_developer_tools_configuration(
    workspace_root: Path, gateway_url: str, *, package_version: str,
    plugin_ids: frozenset[str],
) -> None:
    """设置隔离 Workspace 的 Gateway URL，并为所选开发工具预置绑定。"""

    config_path = workspace_root / ".bkyd" / "workspace.jsonc"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config = commentjson.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {
        "config_version": WORKSPACE_CONFIG_VERSION,
        "extends": "user:workspace_local",
        "settings": {},
    }
    if not isinstance(config, dict):
        raise TypeError(f"Workspace 配置根节点必须为对象: {config_path}")
    if config.get("config_version") != WORKSPACE_CONFIG_VERSION:
        raise ValueError(f"测试 Workspace 配置必须使用 v{WORKSPACE_CONFIG_VERSION} 节点文档")
    settings = config.setdefault("settings", {})
    if not isinstance(settings, dict):
        raise TypeError("settings 必须是对象")
    workspace_settings = settings.setdefault("workspace", {})
    if not isinstance(workspace_settings, dict):
        raise TypeError("settings.workspace 必须是对象")
    runtime_config = workspace_settings.setdefault("runtime", {})
    if not isinstance(runtime_config, dict):
        raise TypeError("runtime 必须是对象")
    gateway_config = runtime_config.setdefault("gateway", {})
    if not isinstance(gateway_config, dict):
        raise TypeError("runtime.gateway 必须是对象")
    connection = gateway_config.setdefault("connection", {})
    if not isinstance(connection, dict):
        raise TypeError("runtime.gateway.connection 必须是对象")
    connection["url"] = gateway_url
    plugins = workspace_settings.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        raise TypeError("plugins 必须是对象")
    runtime = plugins.setdefault("runtime", {})
    if not isinstance(runtime, dict):
        raise TypeError("plugins.runtime 必须是对象")
    entries = runtime.setdefault("entries", [])
    if not isinstance(entries, list):
        raise TypeError("plugins.runtime.entries 必须是数组")
    if plugin_ids != frozenset({"debugging"}):
        keys = {(DEVELOPER_TOOLS_PACKAGE_ID, plugin_id) for plugin_id in plugin_ids}
        selected = [entry for entry in entries if isinstance(entry, dict)
            and (entry.get("package_id"), entry.get("plugin_id")) in keys]
        if len(selected) != len({(entry.get("package_id"), entry.get("plugin_id")) for entry in selected}):
            raise ValueError("测试插件绑定重复")
        entries[:] = [entry for entry in entries if entry not in selected]
        entries.extend({"package_id": DEVELOPER_TOOLS_PACKAGE_ID, "package_version": package_version,
            "plugin_id": plugin_id, "enabled": True} for plugin_id in sorted(plugin_ids))
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_developer_tools_package(project_root: Path, archive: Path, *, receipt: Path | None = None) -> None:
    bun = shutil.which("bun")
    node = os.environ.get("BACKYARD_NODE_BIN") or shutil.which("node")
    if not bun or not node:
        raise RuntimeError("开发工具插件打包需要 Bun 和目标 Node")
    subprocess.run(
        [bun, "scripts/plugins/pack-developer-tools.mjs", "--out", str(archive.resolve()),
         "--target-json", json.dumps(native_plugin_target("node")), "--bun", bun,
         "--node", node,
         *(["--receipt", str(receipt)] if receipt is not None else [])],
        cwd=project_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
