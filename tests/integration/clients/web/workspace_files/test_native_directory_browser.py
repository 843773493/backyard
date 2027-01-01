"""完整 Web 页面经真实 Gateway 保留未注册目录的浏览、编辑与快捷入口。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest

from app.core.resource_uri import file_uri_child, file_uri_root, parse_resource_uri
from tests.harness.performance.report import distribution
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414 - 显式导入模块级正式产物装具
)
from tests.support.api_helpers import create_session, with_message_run_operation_id
from tests.support.communication.cases import (
    _completed,
)
from tests.support.communication.cases import (
    communication_case as communication_case,  # noqa: PLC0414 - fixture 以当前测试路径隔离
)
from tests.support.communication.cases import (
    communication_triad as communication_triad,  # noqa: PLC0414 - 独立 Gateway 与真实 SSH 路由
)
from tests.support.developer_tools import enable_developer_tools_plugins
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    close_gateway_process,
    start_gateway_process,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


@pytest.fixture(autouse=True)
def local_model_metadata(request, monkeypatch):
    # 本场景不使用外部模型；避免 LiteLLM 首次导入联网更新价格表阻塞页面初始化。
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    context = TestRunContext.from_test_file(Path(request.node.path))
    monkeypatch.setenv("BACKYARD_BROWSER_RUNTIME_PATH", str(context.runtime_root_for_node(request.node.nodeid) / "browser"))


async def _browse(case, fixture: dict, artifacts: Path) -> dict:
    artifacts.mkdir(parents=True)
    result_path = artifacts / "native-directory-browser.json"
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium") or shutil.which("chromium-browser")
    assert executable, "未注册目录 Web 验证需要 Chromium"
    script = "gateway_directory_selection.mjs" if fixture.get("directory_selection") else "native_directory_browser.mjs"
    if fixture.get("tree_interactions"):
        script = "tree_interactions.mjs"
    if fixture.get("action_entrypoints"):
        script = "tree_actions.mjs"
    process = await asyncio.to_thread(subprocess.run, ["node" if fixture.get("native") else "bun",
        "tests/integration/clients/web/workspace_files/" + script],
        env={**os.environ, "BACKYARD_BROWSER_BASE_URL": str(case.client.base_url),
             "BACKYARD_BROWSER_FIXTURE": json.dumps({**fixture, "cookies": [
                 {"name": cookie.name, "value": cookie.value, "url": str(case.client.base_url)}
                 for cookie in case.client.cookies.jar]}, ensure_ascii=False),
             "BACKYARD_BROWSER_RESULT_PATH": str(result_path),
             "BACKYARD_BROWSER_RUNTIME_PATH": os.environ["BACKYARD_BROWSER_RUNTIME_PATH"],
             "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": executable},
        cwd=Path.cwd(), capture_output=True, text=True, timeout=240, check=False)
    (artifacts / "playwright.log").write_text(process.stdout + process.stderr)
    assert process.returncode == 0, process.stdout + process.stderr
    return json.loads(result_path.read_text())


@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True, ids=["terminal"])
@pytest.mark.asyncio
async def test_tree_interactions(communication_case, request):
    case = communication_case
    root = case.workspace / "00-tree"
    target = root / "target"
    target.mkdir(parents=True)
    (root / "chain" / "one" / "two").mkdir(parents=True)
    for i in range(540):
        (root / f"row-{i:03d}.txt").write_text(f"tree-fixture-{i}", encoding="utf-8")
    sessions = [await create_session(case.client, f"00 Tree {name}") for name in ("A", "B", "C", "D", "E")]
    result = await _browse(case, {"tree_interactions": True, "sessions": sessions, "terminal": True,
        "cdp_port": integration_ports_for_file(Path(request.node.path)).port(22)},
        case.artifacts / f"run-{os.getpid()}/trees")
    assert result["errors"] == []
    assert result["phase"] == "complete"
    for i in range(3):
        assert (target / f"row-{i:03d}.txt").read_text() == f"tree-fixture-{i}"
        assert (root / f"row-{i:03d}.txt").read_text() == f"tree-fixture-{i}"
        assert (target / f"row-{i:03d} (2).txt").read_text() == f"tree-fixture-{i}"
    assert len(list(target.iterdir())) == 6
    assert (root / "row-003.txt").read_text() == "tree-fixture-3"


@pytest.mark.asyncio
async def test_tree_action_entrypoints(communication_case):
    case = communication_case
    folder = case.workspace / "entry-tree"
    (folder / "chain" / "one" / "two").mkdir(parents=True)
    (folder / "target").mkdir()
    (folder / "note.txt").write_text("original", encoding="utf-8")
    (folder / "second.txt").write_text("second", encoding="utf-8")
    sessions = [await create_session(case.client, f"Action {name}") for name in ("A", "B", "C")]
    result = await _browse(case, {"action_entrypoints": True, "sessions": sessions,
        "native": bool(os.getenv("BACKYARD_TEST_TREE_ELECTRON_APP"))},
        case.artifacts / f"run-{os.getpid()}/actions")
    assert result["phase"] == "complete"
    assert result["errors"] == []
    assert (folder / "note.txt").read_text() == "original"
    assert not (folder / "target" / "note.txt").exists()


def _registry(workspace: Path) -> list[tuple]:
    database = workspace.parent / "backyard-home/state/gateway/gateway.sqlite"
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT workspace_id, position, active, payload_json FROM gateway_workspace_registry ORDER BY workspace_id",
        ).fetchall()


def _workspace_state(response) -> dict:
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    # checked_at 是每次健康检查的采样时间，不是注册表事实；其它 DTO 字段完整比较。
    return {**data, "items": [{key: value for key, value in item.items() if key != "checked_at"}
                            for item in data["items"]]}


@pytest.mark.asyncio
async def test_workspace_favorites_are_independent_of_session_favorites(communication_case):
    case = communication_case
    favorite = case.workspace / "workspace-favorite"
    favorite.mkdir()
    listed = (await case.client.get("/api/v1/workspace/files")).raise_for_status().json()["data"]
    (favorite_uri,) = (entry["path"] for entry in listed["items"] if entry["name"] == favorite.name)
    session_id = await create_session(case.client, "当前会话的收藏")
    fixture = {"session_id": session_id, "directory": str(case.workspace), "workspace_favorite": favorite_uri}
    artifacts = case.artifacts / f"run-{os.getpid()}"
    await _browse(case, fixture, artifacts / "add-favorites")

    favorites_url = "/api/v1/workspace/files/shortcuts"
    favorite_entries = (await case.client.get(favorites_url)).raise_for_status().json()["data"]
    assert [(item["path"], item["source"]) for item in favorite_entries] == [(favorite_uri, "workspace")]
    created_later = await create_session(case.client, "新会话的收藏应独立")
    later_settings = await case.client.get(f"/api/v1/sessions/{created_later}/file-tree-settings")
    assert later_settings.raise_for_status().json()["data"]["session_shortcuts"] == []

    await case.hard_restart()
    await _browse(case, {**fixture, "reopened": True}, artifacts / "reopen-favorites")
    assert (await case.client.get(favorites_url)).raise_for_status().json()["data"] == []
    settings = await case.client.get(f"/api/v1/sessions/{session_id}/file-tree-settings")
    entries = settings.raise_for_status().json()["data"]["session_shortcuts"]
    assert [(item["path"], item["source"]) for item in entries] == [(favorite_uri, "session")]


@pytest.mark.asyncio
async def test_unregistered_directory_browser_edit_and_shortcut_reopen(communication_case, web_workbench_assets):
    case = communication_case
    external = case.workspace.parent / "未注册 目录%"
    external.mkdir(exist_ok=True)
    original, edited = "原生目录正文 Ω\n", "原生编辑器修改 Ω\n"
    quick_edit = "0123456789" * 24 + "END"
    file = external / "原生 文件%.txt"
    file.write_text(original, encoding="utf-8")
    title = "未注册目录浏览与编辑"
    session_id = await create_session(case.client, title)
    before = await case.client.get("/api/gateway/workspaces")
    initial_state = _workspace_state(before)
    initial_registry = _registry(case.workspace)
    fixture = {"session_id": session_id, "session_title": title, "directory": str(external),
               "file_name": file.name, "original": original, "quick_edit": quick_edit, "edited": edited,
               "persist_files": True}
    artifacts = case.artifacts / f"run-{os.getpid()}"
    result = await _browse(case, fixture, artifacts / "edit-and-reload")
    uri = result["shortcut_uri"]
    parsed = parse_resource_uri(uri)
    assert parsed.scope == "gateway" and parsed.kind == "files"
    assert file.read_text(encoding="utf-8") == edited
    assert result["reopened_content"] == edited
    assert result["page_errors"] == []
    assert not (external / ".bkyd").exists()
    after = await case.client.get("/api/gateway/workspaces")
    case.record("workspace-list-before-and-after", {"before": before.json(), "after": after.json()})
    assert initial_state == _workspace_state(after)
    assert initial_registry == _registry(case.workspace)
    node = await case.client.get("/api/v1/session-catalog/export")
    assert node.status_code == 200, node.text
    row = next(item for item in node.json()["data"]["items"] if item["node_id"] == session_id)
    assert "storage_relative_path" not in row
    persisted = (await case.session_node(session_id)) / "ui/file-tree-shortcuts.json"
    saved = json.loads(persisted.read_text())
    assert saved["shortcuts"] == [{"path": uri, "label": external.name}]
    assert str(external) not in persisted.read_text()
    preview_uri = result["preview_uri"]
    assert preview_uri.startswith(uri + "/")
    assert result["expanded_restored"] is True
    # 两个 owner 均重启，并重新启动同一持久 Chromium profile；后端快捷目录仍需真实冷读。
    await case.hard_restart()
    previous_gateway = case.gateway
    await asyncio.to_thread(close_gateway_process, previous_gateway)
    case.gateway = await asyncio.to_thread(
        start_gateway_process, workspace_root=case.workspace, port=previous_gateway.port,
        default_backend_url=f"http://127.0.0.1:{case.backend.port}",
        extra_env={"BACKYARD_WEB_ASSETS": str(web_workbench_assets)},
    )
    assert case.gateway.process.pid != previous_gateway.process.pid
    health = await case.client.get("/api/gateway/health")
    assert health.status_code == 200 and health.json()["data"]["gateway_id"] == case.gateway_id
    reopened = await _browse(case, {**fixture, "shortcut_uri": uri}, artifacts / "cold-reopen")
    assert reopened["shortcut_uri"] == uri and reopened["reopened_content"] == edited
    assert reopened["preview_uri"] == preview_uri
    assert reopened["expanded_restored"] is True
    assert file.read_text(encoding="utf-8") == edited
    after_restart = await case.client.get("/api/gateway/workspaces")
    assert after_restart.status_code == 200, after_restart.text
    assert initial_state == _workspace_state(after_restart)
    assert initial_registry == _registry(case.workspace)
    assert not (external / ".bkyd").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_case", [{"resources": True}], indirect=True)
async def test_chat_file_references_preserve_native_and_uri_targets(communication_case):
    case = communication_case
    local = case.workspace / "debug" / "参考 %2F" / "reference-target.ts"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("本地原件\n定位第二行\n", encoding="utf-8")
    external = case.workspace.parent / "引用 外部%2F"
    external.mkdir(exist_ok=True)
    native = external / local.name
    native.write_text("外部原件\n独立第二行\n", encoding="utf-8")
    decoy = case.workspace / str(native).lstrip("/")
    decoy.parent.mkdir(parents=True, exist_ok=True)
    decoy.write_text("不得打开的旧回退对照\n", encoding="utf-8")
    local_response = await case.client.get("/api/v1/workspace/files/content", params={"path": str(local)})
    native_response = await case.client.get("/api/v1/workspace/files/content", params={"path": str(native)})
    assert local_response.status_code == 200, local_response.text
    assert native_response.status_code == 200, native_response.text
    local_uri, native_uri = local_response.json()["data"]["path"], native_response.json()["data"]["path"]
    listing = await case.client.get("/api/gateway/workspaces")
    assert listing.status_code == 200, listing.text
    workspace = next(item for item in listing.json()["data"]["items"]
                     if item["workspace_id"] == parse_resource_uri(local_uri).scope_id)
    workspace_name = workspace["name"]
    dot_file = case.workspace / ".bkyd/cache/editor-boundary.txt"
    dot_file.parent.mkdir(parents=True, exist_ok=True)
    dot_file.write_text("original editor content", encoding="utf-8")
    dot_uri = file_uri_child(file_uri_root(local_uri), ".bkyd", "cache", dot_file.name)
    downloaded = await case.client.get("/api/v1/workspace/files/download", params={"path": dot_uri})
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == dot_file.read_bytes()
    public_tree = await case.client.get("/api/v1/workspace/files")
    assert public_tree.status_code == 200, public_tree.text
    assert ".bkyd" in {item["name"] for item in public_tree.json()["data"]["items"]}
    references = [
        {"label": "相对文件", "target": local.relative_to(case.workspace).as_posix(), "uri": local_uri,
         "content": local.read_text(), "breadcrumbs": [workspace_name, "debug", local.parent.name, local.name]},
        {"label": "原生绝对", "target": str(local), "uri": local_uri, "content": local.read_text()},
        {"label": "资源地址", "target": local_uri, "uri": local_uri, "content": local.read_text()},
        {"label": "外部原生", "target": str(native), "uri": native_uri, "content": native.read_text()},
        {"label": "外部资源", "target": native_uri, "uri": native_uri, "content": native.read_text()},
        {"label": "文件URL", "target": native.as_uri(), "uri": native_uri, "content": native.read_text()},
    ]
    missing = str(external / "不存在" / local.name)
    bound_directory = external / "单独挂载下的子目录"
    bound_directory.mkdir(exist_ok=True)
    (bound_directory / "条目.txt").write_text("目录树定位", encoding="utf-8")
    directories = [
        {"label": str(local.parent), "target": str(local.parent), "child": local.name},
        {"label": str(external), "target": str(external), "child": native.name},
        {"label": file_uri_child(file_uri_root(native_uri), bound_directory.name),
         "target": file_uri_child(file_uri_root(native_uri), bound_directory.name), "child": "条目.txt"},
    ]
    markdown = "\n\n".join(f'[{item["label"]}](<{item["target"]}#L2>)' for item in references)
    markdown += f"\n\n[缺失绝对](<{missing}>)\n\n`{local_uri}`"
    markdown += "".join(f'\n\n`{item["target"]}`' for item in directories)
    binary = case.workspace / "交付 报告.pdf"
    binary.write_bytes(b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n")
    menu_file = local.parent / "menu-download.txt"
    menu_file.write_text("下载时必须沿用唯一匹配", encoding="utf-8")
    menu_uri = file_uri_child(file_uri_root(local_uri), *menu_file.relative_to(case.workspace).parts)
    browser_url = f"{str(case.client.base_url).rstrip('/')}/api/gateway/health"
    markdown += (
        f"\n\n[交付报告](<{binary.name}>)"
        f"\n\n[工作区根]({file_uri_root(local_uri)})"
        f"\n\n[简写菜单文件]({menu_file.name}#L1) [跳到标题](#定位示例) [本机网页]({browser_url})"
        "\n\n## 定位示例"
    )
    title = "文件链接统一目标"
    session_id = await create_session(case.client, title)
    # 受控 Provider 回显用户给定目标以验证 Markdown 文件入口；不代表系统引用生成策略。
    call, = await case.plan(session_id, [{"content": markdown}])
    response = await case.client.post(f"/api/v1/sessions/{session_id}/messages", json=with_message_run_operation_id({
        "message": {"content": markdown}, "run": {"mode": "single_agent", "agent_id": "default"},
    }))
    assert response.status_code == 200, response.text
    await _completed(case.client, response.json()["data"]["job_id"])
    wire = case.request(call)
    system, = (message for message in wire["messages"] if message["role"] == "system")
    assert "workspace_runtime_directory" in system["content"] and ".bkyd/" in system["content"]
    assert ".bkyd" not in json.dumps(wire["tools"], ensure_ascii=False)
    artifacts = case.artifacts / f"run-{os.getpid()}/references"
    result = await _browse(case, {"session_id": session_id, "session_title": title,
        "references": references, "directories": directories, "missing": missing, "directory": str(external),
        "binary": {"name": binary.name, "uri": file_uri_child(file_uri_root(local_uri), binary.name),
                   "bytes": list(binary.read_bytes())},
        "menu_file": {"uri": menu_uri, "content": menu_file.read_text(encoding="utf-8")},
        "browser_url": browser_url,
        "gateway_id": workspace["gateway_id"],
        "dot_file": {"uri": dot_uri, "content": dot_file.read_text(encoding="utf-8"), "edited": "saved from Workbench"}},
        artifacts)
    with ZipFile(artifacts / "directory-download.zip") as archive:
        assert archive.read(f"{local.parent.name}/{local.name}") == local.read_bytes()
    assert dot_file.read_text(encoding="utf-8") == "saved from Workbench"
    assert result["references"] == [item["uri"] for item in references]
    assert len(result["directories"]) == len(directories)
    assert result["page_errors"] == []
    assert native.read_text() == "外部原件\n独立第二行\n"
    assert decoy.read_text() == "不得打开的旧回退对照\n"
    assert local.read_text() == "本地原件\n定位第二行\n"


@pytest.mark.asyncio
async def test_gateway_directory_selector_registers_uri_after_native_input_and_reload(communication_case, request):
    case = communication_case
    # 跟随通信装具每轮重建的工作区，避免上轮新建的目录跳过本轮创建流程。
    directory = case.workspace / "选择 目录% Ω"
    target = prepare_default_test_workspace(
        workspace_root=directory / "alpha 工程%",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        fresh_identity=True,
    )
    # 同窗切换导航、面板和设置时，文件树与 SCM 都应留在这个仓库。
    await asyncio.to_thread(subprocess.run, ["git", "init", "-q"], cwd=target, timeout=10, check=True)
    (target / "selected-owner.txt").write_text("only-alpha", encoding="utf-8")
    (directory / ".隐藏目录").mkdir(exist_ok=True)
    (directory / "普通文件.txt").write_text("目录选择中不能提交普通文件", encoding="utf-8")
    missing = directory / "新建项目" / "子 工程%"
    assert not missing.parent.exists()
    install_test_workspace_config(
        workspace_root=target, config_path=case.workspace / ".bkyd/workspace.jsonc",
        schema_path=case.workspace / ".bkyd/workspace_schema.jsonc",
    )
    for path in ("/api/gateway/health", "/api/gateway/workspaces", "/api/v1/workspace"):
        response = await case.client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
    for name in ("研究工作区", "运行观察", "草稿实验", "工具验证", "构建验证", "发行检查"):
        response = await case.client.post("/api/gateway/managed-workspaces", json={
            "root_path": str(case.workspace / "范围选择" / name),
            "name": name,
            "create_directory": True,
        })
        assert response.status_code == 200, response.text
    before = await case.client.get("/api/gateway/workspaces")
    folder_name = "新工作区分组"
    created_folder = await case.client.post("/api/gateway/workspace-navigation/folders", json={"name": folder_name})
    assert created_folder.status_code == 200, created_folder.text
    folder_id = next(item["node_id"] for item in created_folder.json()["data"]["nodes"] if item["name"] == folder_name)
    result = await _browse(case, {"directory_selection": True, "directory": str(directory),
        "directory_name": directory.name, "target_name": target.name, "folder_id": folder_id,
        "cdp_port": integration_ports_for_file(Path(request.node.path)).port(22)},
        case.artifacts / f"run-{os.getpid()}/directory-selection")
    assert result["request"]["root_path"] == result["target_uri"]
    assert result["creation_request"]["create_directory"] is True
    assert result["workspace_write_count"] == 2
    assert missing.is_dir()
    after = await case.client.get("/api/gateway/workspaces")
    assert after.status_code == 200, after.text
    previous = {item["workspace_id"] for item in before.json()["data"]["items"]}
    created = [item for item in after.json()["data"]["items"] if item["workspace_id"] not in previous]
    assert {item["name"] for item in created} == {target.name, missing.name} and len(created) == 2
    assert all(item["managed"] is True and item["status"] == "ready" for item in created)
    navigation = await case.client.get("/api/gateway/workspace-navigation")
    assert navigation.status_code == 200, navigation.text
    children = [item for item in navigation.json()["data"]["nodes"] if item["parent_node_id"] == folder_id]
    assert [item["workspace"]["workspace_id"] for item in children] == [result["created_workspace_id"]]
    assert children[0]["name"] == missing.name
    assert str(directory) not in after.text
    # 真实控制面根绑定必须精确指向所选目录；不允许按 URI 文本拼出另一个目录。
    rows = _registry(case.workspace)
    paths = {json.loads(row[3])["root_path"] for row in rows if row[0] in {item["workspace_id"] for item in created}}
    assert paths == {str(target), str(missing)}
    assert result["page_errors"] == []


@pytest.mark.asyncio
async def test_remote_directory_selection_resolves_only_on_fixed_gateway(communication_triad):
    case = communication_triad
    nodes, artifacts = case.nodes, case.artifacts
    source, target = nodes["a"], nodes["b"]
    directory = target.workspace / "remote 目录% Ω"
    directory.mkdir()
    (directory / "child").mkdir()
    before = _registry(source.workspace)
    with closing(sqlite3.connect(source.gateway_root / "gateway.sqlite")) as connection:
        native_before = connection.execute("SELECT * FROM native_directory_roots ORDER BY directory_id").fetchall()
    response = await source.client.get("/api/gateway/local-directories", params={
        "path": str(directory), "gateway_connection_id": "rgw_c3_b",
    })
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert response.json()["request_id"] == response.headers["X-Request-ID"]
    assert str(directory) not in response.text
    assert data["name"] == directory.name and [entry["name"] for entry in data["entries"]] == ["child"]
    for uri in (data["path"], data["parent_path"], data["home_path"], data["entries"][0]["path"]):
        parsed = parse_resource_uri(uri)
        assert parsed.scope == "gateway" and parsed.scope_id == target.gateway_id
    cold = await source.client.get("/api/gateway/local-directories", params={
        "path": data["path"], "gateway_connection_id": "rgw_c3_b",
    })
    assert cold.status_code == 200 and cold.json()["data"] == data
    child = await source.client.get("/api/gateway/local-directories", params={
        "path": "child", "base_path": data["path"], "gateway_connection_id": "rgw_c3_b",
    })
    assert child.status_code == 200 and child.json()["data"]["name"] == "child"
    for connection in (None, "rgw_c3_c"):
        wrong = await source.client.get("/api/gateway/local-directories", params={
            "path": data["path"], **({"gateway_connection_id": connection} if connection else {}),
        })
        assert wrong.status_code == 400, wrong.text
        assert str(directory) not in wrong.text
        assert wrong.json()["request_id"] == wrong.headers["X-Request-ID"]
    assert _registry(source.workspace) == before
    with closing(sqlite3.connect(source.gateway_root / "gateway.sqlite")) as connection:
        assert connection.execute("SELECT * FROM native_directory_roots ORDER BY directory_id").fetchall() == native_before
    with closing(sqlite3.connect(target.gateway_root / "gateway.sqlite")) as connection:
        assert connection.execute("SELECT native_root FROM native_directory_roots WHERE gateway_id=? AND directory_id=?",
            (target.gateway_id, parse_resource_uri(data["path"]).tail_segments[0])).fetchone() == (str(directory),)
    assert not (directory / ".bkyd").exists()
    (artifacts / "directory-owner.json").write_text(json.dumps({
        "listing": response.json(), "reopened": cold.json(), "relative": child.json(),
        "source_gateway": source.gateway_id, "target_gateway": target.gateway_id,
    }, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("parent_parts", [(), (".bkyd", "relocation-fixture")], ids=["root", "dot-directory"])
async def test_file_tree_rename_cut_move_and_delete(communication_case, parent_parts):
    case = communication_case
    parent = case.workspace.joinpath(*parent_parts)
    parent.mkdir(parents=True, exist_ok=True)
    original = parent / "relocation-source.txt"
    original.write_text("normal workspace file", encoding="utf-8")
    destination = parent / "relocation-target"
    destination.mkdir()
    root = (await case.client.get("/api/v1/workspace/files")).json()["data"]["path"]
    title = "工作区文件操作"
    session_id = await create_session(case.client, title)
    result = await _browse(case, {"session_id": session_id, "session_title": title, "directory": str(destination.parent),
        "relocations": {
            "root": root,
            "parents": [file_uri_child(root, *parent_parts[:depth]) for depth in range(1, len(parent_parts) + 1)],
            "from": file_uri_child(root, *parent_parts, original.name),
            "renamed": file_uri_child(root, *parent_parts, "重命名.txt"),
            "folder": file_uri_child(root, *parent_parts, destination.name),
            "moved": file_uri_child(root, *parent_parts, destination.name, "重命名.txt"),
        }},
        case.artifacts / f"run-{os.getpid()}/relocations")
    assert result["page_errors"] == []
    assert not original.exists() and not (parent / "重命名.txt").exists()
    assert list(destination.iterdir()) == []


@pytest.fixture
def file_tree_measurements(request, monkeypatch):
    context = TestRunContext.from_test_file(Path(request.node.path))
    monkeypatch.setenv("BACKYARD_MEASUREMENT_RUNTIME", "backend")
    monkeypatch.setenv("BACKYARD_MEASUREMENT_READ_ROOTS", json.dumps([str(context.workspace_root)]))


@pytest.mark.parametrize("communication_case", [{
    "backend_asgi_app": "tests.integration.clients.web.navigation_measurement_app:app",
}], indirect=True)
async def test_file_tree_reactivation(file_tree_measurements, communication_case):
    case = communication_case
    folder = case.workspace / "tree-resume"
    folder.mkdir()
    (folder / "first.txt").write_text("first", encoding="utf-8")
    session_id = await create_session(case.client, "文件树切回")
    root = (await case.client.get("/api/v1/workspace/files/roots")).raise_for_status().json()["data"]["workspace_uri"]
    result = await _browse(case, {"session_id": session_id, "directory": str(case.workspace), "reactivation": root},
                           case.artifacts / f"run-{os.getpid()}/reactivation")
    assert not result["page_errors"] and not result["failed_requests"]
    assert len(result["samples"]) == 20
    summary = distribution([sample["usable_ms"] for sample in result["samples"]])
    case.record("reactivation-cost", summary)
    for sample in result["samples"]:
        assert sorted(row["path"] for row in sample["lists"]) == [root, file_uri_child(root, folder.name)]
        assert all(row["scans"] == 1 for row in sample["lists"])
    assert summary["p95_ms"] <= 500 and summary["max_ms"] <= 1500, summary


@pytest.mark.asyncio
@pytest.mark.parametrize("communication_triad", [{"browser_plugin_nodes": ("b",)}], indirect=True)
async def test_tree_actions_keep_remote_owner(communication_triad, prepared_developer_tools_package):
    source, target = (communication_triad.nodes[name] for name in ("a", "b"))
    await enable_developer_tools_plugins(
        target.client, gateway_id=target.gateway_id, workspace_id=target.workspace_id,
        package_version=prepared_developer_tools_package.name, plugin_ids=("terminal",),
    )
    for node, name in ((source, "local"), (target, "remote")):
        folder = node.workspace / "same-tree"
        folder.mkdir()
        (folder / f"tree-needle-{name}.txt").write_text(name)
    (target.workspace / "tree-needle-outside.txt").write_text("outside")
    headers = {"X-Backyard-Gateway-Connection-Id": "rgw_c3_b",
               "X-Backyard-Target-Gateway-Id": target.gateway_id, "X-Backyard-Workspace-Id": target.workspace_id}
    owner = {"gateway_id": target.gateway_id, "workspace_id": target.workspace_id}
    roots = await source.client.get("/api/v1/workspace/files/roots", headers=headers)
    uri = file_uri_child(roots.raise_for_status().json()["data"]["workspace_uri"], "same-tree")
    search = await source.client.post("/api/gateway/search/agent", headers=headers, json={
        "scope": {"mode": "origin", "origin": owner},
        "queries": [{"category": "file", "operation": "name", "query": "tree-needle", "match_mode": "fuzzy",
                     "file_targets": [{"owner": owner, "target": {"uri": uri, "search_options": {"include_globs": ["*.txt"]}}}]}],
    })
    assert search.status_code == 200 and "tree-needle-remote.txt" in search.text, search.text
    assert "tree-needle-outside" not in search.text and "tree-needle-local" not in search.text
    response = await source.client.post("/api/v1/resources/terminals", headers=headers,
                                        json={"retention_scope": "workspace", "cwd_relative": uri})
    assert response.is_success, response.text
    terminal = response.json()["data"]
    try:
        assert terminal["workspace_id"] == target.workspace_id
        assert terminal["metadata"]["cwd_relative"] == "same-tree"
        assert response.json()["request_id"] == response.headers["x-request-id"]
    finally:
        closed = await target.client.post(f"/api/v1/resources/{terminal['resource_id']}/delete",
                                          json={"expected_revision": terminal["owner_revision"]})
        closed.raise_for_status()
