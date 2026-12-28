"""真实 Gateway、受管 Workspace 与文件 owner 的只读导航闭包。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import ToolMessage

from app.core.distribution_identity import load_distribution_id
from app.core.resource_uri import parse_resource_uri, resource_display_uri
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.workspace_identity import read_workspace_id
from app.services.infrastructure.tool_output_store import (
    ToolOutputStore,
    extract_tool_output_reference,
)
from tests.harness.python.run_context import TestRunContext
from tests.support.api_waiters import wait_for_workspace_ready
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    reset_gateway_persistent_state,
    start_gateway_process,
)
from tests.support.session_navigation.http_operations import (
    wait_for_navigation_operation,
)
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)


def _tracking_counts(root: Path) -> dict[str, int]:
    """核真实持久化来源/activation表，而不是仅检查响应没有身份字段。"""
    counts: dict[str, int] = {}
    for database in root.rglob("*.sqlite"):
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as connection:
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            for (table,) in tables:
                if table.startswith("resource_activation") or table == "context_source_control_states":
                    # 表名来自sqlite自身schema，并非用户输入。
                    counts[f"{database.relative_to(root)}:{table}"] = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    return counts


@pytest.fixture
def navigation_files(
    request: pytest.FixtureRequest,
    integration_workspace_root_path: str,
    integration_config_path: str,
):
    workspace = Path(integration_workspace_root_path)
    # 每个场景都从模板重建，避免上一个场景的文件编辑及Gateway注册污染后续断言。
    reset_gateway_persistent_state(workspace_root=workspace)
    prepare_default_test_workspace(
        workspace_root=workspace,
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        shared_skill_root=Path.cwd() / "resources/skills",
    )
    install_test_workspace_config(
        workspace_root=workspace, config_path=Path(integration_config_path),
        schema_path=Path.cwd() / "configs/workspace_schema.jsonc",
    )
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    home = workspace.parent / "backyard-home"
    for root in (workspace / ".bkyd/skills/demo", home / "skills/demo"):
        (root / "references/deep").mkdir(parents=True, exist_ok=True)
        (root / "scripts").mkdir()
        (root / "SKILL.md").write_text("---\nname: demo\ndescription: 导航验证\n---\n正文\n")
        (root / "references/deep/中文 文档.v2.md").write_text("多层正文 Ω\n")
        (root / "scripts/run.py").write_text("print('导航')\n")
        (root / "%2e%2e.txt").write_text("字面百分号\n")
    (workspace / "src/中文 文件.v2.md").write_text("工作区源码 Ω\n")
    (workspace / "src/nontext.bin").write_bytes(b"\xff\x00\x80")
    (workspace / "src/position-contract.txt").write_bytes("😀head\r\n🧪first NEEDLE\r\nsecond Ω tail\r\n".encode())
    (workspace / "AGENTS.md").write_text("工作区规范\n")
    untracked = workspace / "src/navigation-untracked"
    untracked.mkdir()
    for index in range(257):
        (untracked / f"bulk-needle-{index:03}.txt").write_text("未追踪源码\n")
    (workspace / ".github").mkdir(exist_ok=True)
    (workspace / ".github/100%.txt").write_text("点号目录可读\n")
    outside = workspace.parent / "outside-secret.txt"
    outside.write_text("不能读取的越界正文\n")
    try:
        yield workspace, home, artifacts, outside
    finally:
        outside.unlink(missing_ok=True)


async def test_real_workspace_gateway_navigation_is_fixed_lightweight_and_contained(
    request: pytest.FixtureRequest, integration_workspace_config_path: str, navigation_files,
) -> None:
    assert Path(integration_workspace_config_path).is_file()
    workspace, home, artifacts, outside = navigation_files
    port = integration_ports_for_file(Path(request.node.path)).port(11)
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=artifacts / "gateway",
    )
    receipts: list[dict[str, object]] = []
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
            timeout=60, trust_env=False,
        ) as client:
            health = await client.get("/api/gateway/health")
            gateway_id = health.json()["data"]["gateway_id"]
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            workspace_info = await client.get("/api/v1/workspace")
            assert workspace_info.status_code == 200, workspace_info.text
            path = f"/api/v1/workspaces/{workspace_id}/resources/navigation"
            raw_path = f"/api/gateway/skill-sources/{gateway_id}/workspaces/{workspace_id}"
            gateway_path = raw_path + "/navigation"
            before = _tracking_counts(workspace / ".bkyd")
            publication = (await client.get(raw_path)).json()["data"]
            for headers in ({}, {"X-Local-Token": "wrong"}):
                denied = await client.post(gateway_path, headers={"X-Local-Token": headers.get("X-Local-Token", "")}, json={
                    "uri": resource_display_uri(scope="gateway", scope_id=gateway_id, kind="skills", tail_segments=("demo",)),
                    "operation": "list",
                })
                assert denied.status_code == 401, denied.text
            denied = await client.post(gateway_path.replace(workspace_id, str(uuid4())), json={
                "uri": resource_display_uri(scope="gateway", scope_id=gateway_id, kind="skills", tail_segments=("demo",)),
                "operation": "list",
            })
            assert denied.status_code == 403 and "audience" in denied.text

            async def navigate(uri: str, operation: str, **extra: object) -> dict:
                response = await client.post(path, json={"uri": uri, "operation": operation, **extra})
                receipts.append({"uri": uri, "operation": operation, "status": response.status_code, "body": response.json()})
                assert response.status_code == 200, response.text
                assert len(response.content) <= extra.get("max_response_bytes", 1048576)
                assert response.headers["X-Request-ID"] == response.json()["request_id"]
                for forbidden in (str(workspace), str(home), "local-dev-token"):
                    assert forbidden not in response.text
                assert set(response.json()["data"]) == {"node", "entries", "content", "truncated", "next_cursor", "truncation_reason", "view",
                "coverage", "counts", "skip_counts", "skip_examples", "effective_depth",
                                                        "content_encoding", "media_type", "mime_type", "line_offset", "matches", "contexts"}
                assert response.json()["data"]["view"] == "live"
                assert response.json()["data"]["node"]["uri"] == parse_resource_uri(uri, local_gateway_id=gateway_id).display_uri
                for node in (response.json()["data"]["node"], *response.json()["data"]["entries"]):
                    assert set(node) == {"uri", "canonical_uri", "resource_shape", "operations", "child_path", "stat"}
                    if node["canonical_uri"] is not None:
                        assert parse_resource_uri(node["canonical_uri"], local_gateway_id=gateway_id).scope_id == workspace_id
                return response.json()["data"]

            files_root = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root",))
            root = await navigate(files_root, "describe")
            assert root["node"]["stat"]["size"] == workspace.stat().st_size
            assert root["node"] == {"uri": files_root, "canonical_uri": files_root, "resource_shape": "directory", "operations": ["describe", "list", "search"],
                                    "child_path": "file_segments", "stat": root["node"]["stat"]}
            binary_uri = files_root + "/src/nontext.bin"
            binary_stat = await navigate(binary_uri, "describe")
            assert binary_stat["node"]["resource_shape"] == "file"
            assert binary_stat["node"]["stat"]["size"] == 3
            assert binary_stat["content"] is None
            # 未知二进制类型不能伪装文本；auto 只分派原 owner 已支持的媒体。
            for read_format in ("text", "auto"):
                nontext = await client.post(path, json={"uri": binary_uri, "operation": "read", "read_format": read_format})
                assert nontext.status_code == 400, nontext.text
                assert nontext.json()["detail"]["code"] == "invalid_encoding"
                assert nontext.headers["X-Request-ID"] == nontext.json()["request_id"]
            position_uri = files_root + "/src/position-contract.txt"
            positions = await navigate(files_root + "/src", "search", search_mode="content", query=r"needle\r?\nsecond Ω",
                search_options={"is_regex": True, "is_multiline": True, "case_mode": "insensitive",
                                "include_globs": ["position-*.txt"], "all_matches": True}, max_snippet_bytes=16)
            match, = positions["matches"]
            assert match["uri"] == position_uri
            assert (match["line"], match["column"], match["end_line"], match["end_column"]) == (2, 8, 3, 9)
            assert (match["utf16_column"], match["utf16_end_column"], match["snippet_start_utf16_column"]) == (9, 9, 7)
            assert match["text"] == "t NEEDLE" and match["snippet_start_column"] == 6
            tree = await navigate(files_root, "list")
            assert any(node["uri"] == files_root + "/.bkyd" for node in tree["entries"])
            dot = next(node["uri"] for node in tree["entries"] if node["uri"].endswith("/.github"))
            dot_children = await navigate(dot, "list")
            assert (await navigate(dot_children["entries"][0]["uri"], "read"))["content"] == "点号目录可读\n"
            found = await navigate(files_root, "search", query="中文 文件")
            assert len(found["entries"]) == 1
            assert (await navigate(found["entries"][0]["uri"], "read"))["content"] == "工作区源码 Ω\n"
            bounded = await navigate(found["entries"][0]["uri"], "read", max_bytes=4)
            assert bounded["content"] == "工" and bounded["truncated"]
            await navigate(found["entries"][0]["uri"], "read")
            file_uri = found["entries"][0]["uri"]
            preview = await client.get("/api/v1/workspace/files/content", params={"path": file_uri})
            assert preview.status_code == 200, preview.text
            original_revision = preview.json()["data"]["revision"]
            saved = await client.put("/api/v1/workspace/files/content", params={"path": file_uri}, json={
                "content": "HTTP保存的正文 Ω\r\n", "expected_revision": original_revision,
            })
            assert saved.status_code == 200, saved.text
            saved_raw = "HTTP保存的正文 Ω\r\n".encode()
            assert (workspace / "src/中文 文件.v2.md").read_bytes() == saved_raw
            assert saved.json()["data"]["content"] == saved_raw.decode()
            assert saved.json()["data"]["revision"] == hashlib.sha256(saved_raw).hexdigest()
            # 后续 stat 可观察新正文，不能替用户旧草稿推进 CAS 基线。
            changed_stat = await navigate(file_uri, "describe")
            assert changed_stat["node"]["stat"]["size"] == len(saved_raw)
            assert changed_stat["content"] is None
            stale = await client.put("/api/v1/workspace/files/content", params={"path": file_uri}, json={
                "content": "过时草稿不得覆盖", "expected_revision": original_revision,
            })
            assert stale.status_code == 409, stale.text
            for response in (preview, saved, stale):
                assert response.headers["X-Request-ID"] == response.json()["request_id"]
                assert str(workspace) not in response.text
            assert (await navigate(files_root, "list", limit=1))["truncated"]
            bulk = await navigate(files_root, "search", query="bulk-needle", limit=7)
            assert len(bulk["entries"]) == 7 and bulk["truncated"]
            assert all(node["resource_shape"] == "file" for node in bulk["entries"])
            assert (await navigate(bulk["entries"][0]["uri"], "read"))["content"] == "未追踪源码\n"
            budget_root = files_root + "/src/navigation-untracked"
            budget_page = await navigate(budget_root, "list", max_response_bytes=2400)
            assert budget_page["truncated"] and budget_page["truncation_reason"] == "response_byte_limit"
            budget_next = await navigate(budget_root, "list", max_response_bytes=2400, cursor=budget_page["next_cursor"])
            assert {entry["uri"] for entry in budget_page["entries"]}.isdisjoint(entry["uri"] for entry in budget_next["entries"])
            cursor, seen = None, []
            while True:
                page = await navigate(files_root + "/src/navigation-untracked", "search", query="bulk-needle", limit=60, cursor=cursor)
                assert len(page["entries"]) <= 60
                seen.extend(entry["uri"] for entry in page["entries"])
                if not page["truncated"]:
                    assert page["next_cursor"] is None
                    break
                assert page["truncation_reason"] == "entry_limit" and page["next_cursor"]
                cursor = page["next_cursor"]
            assert len(seen) == len(set(seen)) == 257
            rejected = await client.post(path, json={"uri": files_root, "operation": "search", "query": "bulk-needle", "cursor": cursor or bulk["next_cursor"]})
            assert rejected.status_code == 400
            assert rejected.json()["detail"]["owner"] == "resource_file_operations"
            limited = await client.post(path, json={"uri": files_root, "operation": "list", "scan_limit": 1})
            assert limited.status_code == 200, limited.text
            assert limited.json()["data"]["coverage"] == "partial"
            assert limited.json()["data"]["truncation_reason"] == "scan_limit"
            agents_uri = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="agent-spec", tail_segments=("root", "AGENTS.md"))
            agents = await navigate(agents_uri, "read")
            assert agents["content"] == "工作区规范\n"
            assert agents["node"]["operations"] == ["describe", "read"] and agents["node"]["child_path"] is None
            readonly = await client.put("/api/v1/workspace/files/content", params={"path": agents_uri}, json={
                "content": "不得通过普通文件入口改写只读来源", "expected_revision": hashlib.sha256("工作区规范\n".encode()).hexdigest(),
            })
            assert readonly.status_code == 400, readonly.text
            assert "文件入口必须指向" in readonly.text
            assert readonly.headers["X-Request-ID"] == readonly.json()["request_id"]
            assert (workspace / "AGENTS.md").read_text() == "工作区规范\n"

            for scope, scope_id in (("workspace", workspace_id), ("gateway", gateway_id), ("inline", load_distribution_id())):
                name = "demo" if scope != "inline" else "coding"
                if scope == "inline":
                    name = next(item.name for item in (Path.cwd() / "resources/skills").iterdir() if (item / "SKILL.md").is_file())
                uri = resource_display_uri(scope=scope, scope_id=scope_id, kind="skills", tail_segments=(name,))
                listed = await navigate(uri, "list")
                entry = next(node for node in listed["entries"] if node["uri"].endswith("/SKILL.md"))
                assert entry["resource_shape"] == "file" and entry["child_path"] is None
                assert (await navigate(entry["uri"], "read"))["content"]
                if scope != "inline":
                    paged = await navigate(uri, "list", limit=1)
                    assert paged["truncated"] and paged["next_cursor"]
                    following = await navigate(uri, "list", limit=1, cursor=paged["next_cursor"])
                    assert following["entries"][0]["uri"] != paged["entries"][0]["uri"]
                    limited = await client.post(path, json={"uri": uri, "operation": "list", "scan_limit": 1})
                    assert limited.status_code == 200, limited.text
                    assert limited.json()["data"]["coverage"] == "partial"
                    assert limited.json()["data"]["truncation_reason"] == "scan_limit"
                if scope == "inline":
                    continue
                found = await navigate(uri, "search", query="中文 文档")
                child = found["entries"][0]["uri"]
                assert child.endswith("/references/deep/%E4%B8%AD%E6%96%87%20%E6%96%87%E6%A1%A3.v2.md")
                assert (await navigate(child, "read"))["content"] == "多层正文 Ω\n"
                literal = resource_display_uri(scope=scope, scope_id=scope_id, kind="skills", tail_segments=(name, "%2e%2e.txt"))
                assert (await navigate(literal, "read"))["content"] == "字面百分号\n"
                explicit = resource_display_uri(scope=scope, scope_id=scope_id, kind="skills", tail_segments=(name, "SKILL.md"), gateway_authority=gateway_id)
                assert (await navigate(explicit, "read"))["node"]["uri"] == entry["uri"]

            for authority, status in (("gateway_other", 400), ("gateway_" + "f" * 32, 404)):
                uri = files_root.replace("backyard://", f"backyard://{authority}/")
                request_id = f"navigation-authority-{status}"
                response = await client.post(path, json={"uri": uri, "operation": "list"},
                                             headers={"X-Request-ID": request_id})
                receipts.append({"uri": uri, "operation": "list", "status": response.status_code, "body": response.json()})
                assert response.status_code == status, response.text
                assert response.headers["X-Request-ID"] == response.json()["request_id"] == request_id
                assert response.json()["detail"] == (
                    "非法 gateway_id（要求 gateway_<32位小写hex>）: 'gateway_other'"
                    if status == 400 else "workspace 未注册或不存在"
                )

            # 同一入口按URI拒绝目标错位、非法路径与领域对象目录猜测。
            for uri, operation, code in (
                (files_root.replace(workspace_id, str(uuid4())), "list", "scope_mismatch"),
                (files_root, "read", "capability_denied"),
                (agents_uri, "list", "capability_denied"),
                (agents_uri + "/child", "read", "malformed_path"),
                (files_root + "/src/%2e%2e", "list", "dot_segment"),
                (files_root + "/missing.txt", "read", "file_not_found"),
                (files_root + "/missing-directory", "describe", "file_not_found"),
                (files_root + "/missing-directory", "search", "file_not_found"),
                (files_root + "/src/%E4%B8%AD%E6%96%87%20%E6%96%87%E4%BB%B6.v2.md/child", "read", "capability_denied"),
                (files_root + "/src/中文.md", "read", "non_ascii_rejected"),
                (resource_display_uri(scope="workspace", scope_id=workspace_id, kind="session", tail_segments=("sess-test", "checkpoints")), "list", "capability_denied"),
            ):
                response = await client.post(path, json={"uri": uri, "operation": operation,
                    **({"query": "needle"} if operation == "search" else {})})
                assert response.status_code in {400, 403, 404}, response.text
                assert response.json()["detail"]["code"] == code
            # 精确产物经原领域 owner 读取；合法悬空 URI 明确未找到，不变成私有目录能力。
            session_id = "ses_019c3567da377a6f855e1bddac8f1f76"
            for collection, artifact_id in (
                ("attachments", "att_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
                ("tool-results", "tool_bbbbbbbbbbbbbbbbbbbbbbbb.txt"),
            ):
                uri = resource_display_uri(
                    scope="workspace", scope_id=workspace_id, kind="session",
                    tail_segments=(session_id, collection, artifact_id),
                )
                response = await client.post(path, json={"uri": uri, "operation": "read"})
                body = response.json()
                receipts.append({"uri": uri, "operation": "read", "status": response.status_code, "body": body})
                assert response.status_code == 404, response.text
                assert body["detail"]["owner"] == "resource_uri_resolver"
                assert body["detail"]["code"] == "unknown_resource"
                assert response.headers["X-Request-ID"] == body["request_id"]
            invalid_operation = await client.post(path, json={"uri": files_root, "operation": "write"})
            assert invalid_operation.status_code == 422
            # 激活另一个真实工作区后，原canonical Workspace路由仍命中原根。
            second = workspace / "navigation-second-workspace"
            prepare_default_test_workspace(workspace_root=second, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace")
            (second / ".bkyd/workspace-identity.json").unlink(missing_ok=True)
            registered = await client.post("/api/gateway/workspaces/local", json={"root_path": str(second), "name": "导航第二工作区"})
            assert registered.status_code == 200, registered.text
            second_id = read_workspace_id(second)
            target = next(item for item in registered.json()["data"]["items"] if item["workspace_id"] == second_id)
            activated = await client.post(f"/api/gateway/workspaces/{target['workspace_id']}/activate")
            assert activated.status_code == 200, activated.text
            assert activated.json()["data"]["active_workspace"] == {
                "gateway_id": gateway_id, "workspace_id": second_id,
            }
            await wait_for_workspace_ready(client, second_id)
            active = await client.get("/api/v1/workspace")
            assert active.status_code == 200 and active.json()["data"]["workspace_id"] == second_id
            source_uri = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root", "src", "中文 文件.v2.md"))
            assert (await navigate(source_uri, "read"))["content"] == saved_raw.decode()
            unknown = await client.post(path.replace(workspace_id, str(uuid4())), json={"uri": source_uri, "operation": "read"})
            assert unknown.status_code == 404, unknown.text
            for base, uri in (
                (workspace / "src", files_root + "/src/escape"),
                (workspace / ".bkyd/skills/demo/references", resource_display_uri(scope="workspace", scope_id=workspace_id, kind="skills", tail_segments=("demo", "references", "escape"))),
                (home / "skills/demo/references", resource_display_uri(scope="gateway", scope_id=gateway_id, kind="skills", tail_segments=("demo", "references", "escape"))),
            ):
                link = base / "escape"
                link.symlink_to(outside)
                response = await client.post(path, json={"uri": uri, "operation": "read"})
                assert response.status_code == 403, response.text
                assert response.json()["detail"]["code"] == "capability_denied"
                assert str(outside) not in response.text
                link.unlink()
            private_alias = workspace / "private-alias"
            private_alias.symlink_to(workspace / ".bkyd", target_is_directory=True)
            response = await client.post(path, json={"uri": files_root + "/private-alias", "operation": "list"})
            assert response.status_code == 200, response.text
            assert any(node["uri"].endswith("/skills") for node in response.json()["data"]["entries"])
            private_alias.unlink()
            for base, uri in (
                (workspace / "src", files_root + "/src/loop"),
                (workspace / ".bkyd/skills/demo/references", resource_display_uri(scope="workspace", scope_id=workspace_id, kind="skills", tail_segments=("demo", "references", "loop"))),
                (home / "skills/demo/references", resource_display_uri(scope="gateway", scope_id=gateway_id, kind="skills", tail_segments=("demo", "references", "loop"))),
            ):
                link = base / "loop"
                link.symlink_to(link)
                response = await client.post(path, json={"uri": uri, "operation": "read"})
                assert response.status_code == 403, response.text
                assert response.json()["detail"] == {
                    "owner": "resource_uri_resolver", "code": "capability_denied", "message": "资源路径包含符号链接循环",
                }
                for real_path in (str(workspace), str(home), str(link)):
                    assert real_path not in response.text and real_path not in str(response.headers)
                link.unlink()
            after = _tracking_counts(workspace / ".bkyd")
            assert after == before
            assert (await client.get(raw_path)).json()["data"] == publication
            # 真实 Session 与产物 owner 的回执由相同 Gateway 导航读取；缺失保持 404。
            created = await client.post(f"/api/v1/workspaces/{workspace_id}/sessions", json={"title": "工具结果 URI"})
            assert created.status_code == 200, created.text
            session_id = created.json()["data"]["session_id"]
            store = ToolOutputStore(workspace_root=workspace, max_lines=8, max_bytes=1024)
            output = "精确工具正文 Ω\r\n" * 1000
            bounded = store.limit_message(
                session_id=session_id, tool_name="large", tool_call_id="navigation-large-output",
                message=ToolMessage(content=output, tool_call_id="navigation-large-output"),
            )
            reference = extract_tool_output_reference(bounded)
            assert reference is not None
            uri = str(reference["path"])
            assert (await navigate(uri, "read", max_bytes=65536))["content"] == output
            output_path = store._path_resolver.resolve_session_node(session_id) / "tool-results" / uri.rsplit("/", 1)[1]
            original = output_path.read_bytes()
            output_path.unlink()
            missing = await client.post(path, json={"uri": uri, "operation": "read"})
            assert missing.status_code == 404, missing.text
            assert missing.json()["detail"]["code"] == "unknown_resource"
            assert missing.headers["X-Request-ID"] == missing.json()["request_id"]
            assert str(workspace) not in missing.text and not output_path.exists()
            output_path.write_bytes(original)
            assert (await navigate(uri, "read", max_bytes=65536))["content"] == output
            # 隔离目标冲突须留下安全修复回执，保留两侧原件且不覆盖未知目录。
            registered = await client.get("/api/gateway/workspaces")
            original_workspace = next(
                item for item in registered.json()["data"]["items"]
                if item["workspace_id"] == workspace_id
            )
            activated = await client.post(f"/api/gateway/workspaces/{original_workspace['workspace_id']}/activate")
            assert activated.status_code == 200, activated.text
            snapshot = await client.get("/api/v1/session-catalog/snapshot")
            assert snapshot.status_code == 200, snapshot.text
            operation_id = "op_" + uuid4().hex
            session_node = store._path_resolver.resolve_session_node(session_id)
            control_path = session_node / CONTROL_DATABASE_NAME
            original_inode = control_path.stat().st_ino
            isolated = workspace / ".bkyd/sessions/.deleting" / operation_id / session_id
            isolated.mkdir(parents=True)
            decoy = isolated / "preserved.txt"
            decoy_bytes = b"unrelated isolation target\r\n"
            decoy.write_bytes(decoy_bytes)
            try:
                enqueue = await client.post("/api/v1/session-catalog/operations:enqueue", json={"intents": [{
                    "client_operation_id": operation_id, "client_sequence": 1,
                    "kind": "delete_session", "target_node_id": session_id,
                    "base_catalog_revision": snapshot.json()["data"]["catalog_revision"],
                }]})
                assert enqueue.status_code == 202, enqueue.text
                assert enqueue.headers["X-Request-ID"] == enqueue.json()["request_id"]
                receipt = await wait_for_navigation_operation(client, operation_id, wait_for_settlement=True)
                status = await client.get("/api/v1/session-catalog/operations", params={"operation_id": operation_id})
                assert status.status_code == 200, status.text
                assert status.headers["X-Request-ID"] == status.json()["request_id"]
                assert status.json()["data"]["items"] == [receipt]
                assert receipt["state"] == "committed" and receipt["settlement"] == "repair_required"
                assert receipt["error_code"] == "delete_settlement_repair_required"
                assert session_id in receipt["error_detail"]
                assert "artifact=session-subtree" in receipt["error_detail"]
                serialized = json.dumps(receipt, ensure_ascii=False)
                assert str(workspace) not in serialized and str(control_path) not in serialized
                assert control_path.stat().st_ino == original_inode
                assert decoy.read_bytes() == decoy_bytes
                assert output_path.read_bytes() == original
                with closing(sqlite3.connect(workspace / ".bkyd/navigation/session-catalog.sqlite")) as connection:
                    row = connection.execute(
                        "SELECT error_detail FROM navigation_mutation_records WHERE operation_id = ?", (operation_id,),
                    ).fetchone()
                assert row is not None and row[0] == receipt["error_detail"]
                receipts.append({"delete_operation": receipt})
            finally:
                decoy.unlink()
                isolated.rmdir()
            # 真实 owner 重启沿原 operation 恢复，不创建新的删除意图。
            close_gateway_process(gateway)
            gateway = start_gateway_process(
                workspace_root=workspace, default_backend_url=None, port=port,
                backyard_home=home, artifacts_dir=artifacts / "gateway-recovery",
            )
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
                timeout=60, trust_env=False,
            ) as recovered_client:
                # Gateway 就绪早于托管后端；先走真实工作区初始化，再计删除收尾期限。
                await wait_for_workspace_ready(recovered_client, workspace_id)
                recovered_workspace = await recovered_client.get("/api/v1/workspace")
                assert recovered_workspace.status_code == 200, recovered_workspace.text
                assert recovered_workspace.json()["data"]["workspace_id"] == workspace_id
                assert recovered_workspace.headers["X-Request-ID"] == recovered_workspace.json()["request_id"]
                settled = await wait_for_navigation_operation(recovered_client, operation_id, wait_for_settlement=True)
                assert settled["state"] == "committed" and settled["settlement"] == "settled"
                assert settled["receipt_revision"] > receipt["receipt_revision"]
                assert settled["error_code"] is None and settled["error_detail"] is None
                assert not session_node.exists()
                assert (isolated / CONTROL_DATABASE_NAME).stat().st_ino == original_inode
                assert (isolated / "tool-results" / output_path.name).read_bytes() == original
                receipts.append({"delete_operation_after_restart": settled})
            (artifacts / "navigation-receipts.json").write_text(json.dumps(receipts, ensure_ascii=False, indent=2) + "\n")
    finally:
        close_gateway_process(gateway)


async def test_real_gateway_navigation_grammar_errors_do_not_echo_native_input(
    request: pytest.FixtureRequest, integration_workspace_config_path: str, navigation_files,
) -> None:
    assert Path(integration_workspace_config_path).is_file()
    workspace, home, artifacts, outside = navigation_files
    original = outside.read_bytes()
    port = integration_ports_for_file(Path(request.node.path)).port(12)
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=artifacts / "grammar-errors-gateway")
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=LOCAL_TOKEN_HEADERS,
                                     timeout=60, trust_env=False) as client:
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            registered = (await client.get("/api/gateway/workspaces", params={"check_health": False})).json()["data"]
            registry = home / "state/gateway/gateway.sqlite"
            with closing(sqlite3.connect(f"{registry.as_uri()}?mode=ro", uri=True)) as connection:
                registry_before = connection.execute("SELECT * FROM gateway_workspace_registry ORDER BY workspace_id").fetchall()
            endpoint = f"/api/v1/workspaces/{workspace_id}/resources/navigation"
            cases = [
                (str(outside), "unknown_scheme"), (outside.as_uri(), "unknown_scheme"),
                (r"C:\native-uri-marker\secret", "backslash_rejected"),
                (r"\\native-uri-marker\share\secret", "backslash_rejected"),
                ("file:///private/native-uri-marker/secret", "unknown_scheme"),
                ("backyard://workspace/root/resources/files/root/x?path=/native-uri-marker", "query_rejected"),
                ("backyard://workspace/root/resources/files/root/native-uri-marker%2Fsecret", "invalid_character"),
            ]
            receipts = []
            for uri, code in cases:
                response = await client.post(endpoint, json={"uri": uri, "operation": "read"})
                receipts.append({"status": response.status_code, "body": response.json()})
                assert response.status_code == 400, response.text
                body = response.json()
                assert body["request_id"] == response.headers["X-Request-ID"]
                assert body["detail"]["owner"] == "resource_uri_grammar" and body["detail"]["code"] == code
                assert body["detail"]["message"]
                assert all(value not in response.text for value in (str(workspace), str(home), str(outside), "native-uri-marker"))
            after = (await client.get("/api/gateway/workspaces", params={"check_health": False})).json()["data"]
            # checked_at 是每次列表投影生成的观察时间，不是注册表状态。
            for before_item, after_item in zip(registered["items"], after["items"], strict=True):
                assert datetime.fromisoformat(after_item.pop("checked_at")) >= datetime.fromisoformat(before_item.pop("checked_at"))
            assert after == registered
            with closing(sqlite3.connect(f"{registry.as_uri()}?mode=ro", uri=True)) as connection:
                assert connection.execute("SELECT * FROM gateway_workspace_registry ORDER BY workspace_id").fetchall() == registry_before
            assert outside.read_bytes() == original
            file_uri = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root", "src", "中文 文件.v2.md"))
            success = await client.post(endpoint, json={"uri": file_uri, "operation": "read"})
            assert success.status_code == 200 and success.json()["data"]["content"] == "工作区源码 Ω\n"
            (artifacts / "grammar-error-receipts.json").write_text(json.dumps(receipts, ensure_ascii=False, indent=2) + "\n")
    finally:
        close_gateway_process(gateway)


async def test_native_search_budgeted_pages_and_latency(
    request: pytest.FixtureRequest, integration_workspace_config_path: str, navigation_files,
) -> None:
    """经过真实 Gateway 测量20个暖样本；预算先耗尽不算完整无匹配。"""
    import math
    import os
    import platform
    import time

    assert Path(integration_workspace_config_path).is_file()
    workspace, home, artifacts, _outside = navigation_files
    small, large = workspace / "search-small", workspace / "search-large"
    small.mkdir()
    large.mkdir()
    sample = small / "sample.txt"
    sample.write_text("needle" + "x" * (400 * 1024))
    payload = b"needle\n" + b"x" * (21 * 1024 - 7)
    corpus = [large / f"{index:05}.txt" for index in range(5000)]
    for file in corpus:
        file.write_bytes(payload)
    if hasattr(os, "posix_fadvise"):
        for file in [sample, *corpus]:
            with file.open("rb") as stream:
                os.fsync(stream.fileno())
    port = integration_ports_for_file(Path(request.node.path)).port(12)
    gateway = start_gateway_process(workspace_root=workspace, default_backend_url=None, port=port,
        backyard_home=home, artifacts_dir=artifacts / "performance-gateway")
    measurements = {}
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{gateway.port}",
            headers=LOCAL_TOKEN_HEADERS, trust_env=False, timeout=20) as client:
            workspace_id = read_workspace_id(workspace)
            await wait_for_workspace_ready(client, workspace_id)
            info = await client.get("/api/v1/workspace")
            assert info.status_code == 200, info.text
            base = resource_display_uri(scope="workspace", scope_id=workspace_id, kind="files", tail_segments=("root",))
            path = f"/api/v1/workspaces/{workspace_id}/resources/navigation"
            cases = {
                "overview": ({"uri": base + "/search-small", "operation": "list"}, 1, 500, 1500),
                "small": ({"uri": base + "/search-small/sample.txt", "operation": "search", "search_mode": "content",
                    "query": "needle", "search_options": {"content_output": "files_with_matches"}}, 1, 500, 1500),
                "glob": ({"uri": base + "/search-large", "operation": "search", "search_mode": "glob", "query": "**/*.txt"}, 100, 2000, 3000),
                "grep": ({"uri": base + "/search-large", "operation": "search", "search_mode": "content", "query": "needle",
                    "search_options": {"content_output": "files_with_matches"}}, 100, 2000, 3000),
                "no_match": ({"uri": base + "/search-large", "operation": "search", "search_mode": "content", "query": "absent-query",
                    "search_options": {"content_output": "files_with_matches"}}, 0, 2000, 3000),
                "limited_grep": ({"uri": base + "/search-large", "operation": "search", "search_mode": "content", "query": "needle",
                    "search_options": {"content_output": "files_with_matches"}, "scan_limit": 7}, 7, 2000, 3000),
                "limited_no_match": ({"uri": base + "/search-large", "operation": "search", "search_mode": "content", "query": "absent-query",
                    "search_options": {"content_output": "files_with_matches"}, "scan_limit": 7}, 0, 2000, 3000),
            }
            for name, (query, expected, p95_limit, maximum) in cases.items():
                files = corpus[:query.get("scan_limit", len(corpus))] if query["uri"].endswith("/search-large") else [sample]
                rows = []
                for index in range(21):
                    if index == 0 and hasattr(os, "posix_fadvise"):
                        for file in files:
                            with file.open("rb") as stream:
                                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                    elif index == 1 and query.get("search_mode") == "content":
                        # 冷查失败也须继续测量同一份完整语料的暖请求。
                        for file in files:
                            file.read_bytes()
                    started = time.perf_counter()
                    response = await client.post(path, json={"limit": 100, "scan_limit": 50000, "timeout_ms": 10000,
                                                           "max_bytes": 10 * 1024 * 1024, **query})
                    elapsed = (time.perf_counter() - started) * 1000
                    body = response.json()
                    row = {"elapsed_ms": elapsed, "status": response.status_code,
                           "request_id": body.get("request_id"), "response_request_id": response.headers.get("X-Request-ID")}
                    if response.status_code == 200:
                        page = body["data"]
                        row.update(entries=len(page["entries"]), coverage=page["coverage"], reason=page["truncation_reason"],
                                   next_cursor=page["next_cursor"])
                    else:
                        row["error"] = body.get("detail")
                    rows.append(row)
                warm = [row["elapsed_ms"] for row in rows[1:]]
                measurements[name] = {"first": rows[0], "warm": rows[1:], "p95_ms": sorted(warm)[math.ceil(.95 * len(warm)) - 1],
                    "max_ms": max(warm), "p95_limit_ms": p95_limit, "max_limit_ms": maximum, "expected_entries": expected}
    finally:
        (artifacts / "native-search-performance.json").write_text(json.dumps({
            "platform": platform.platform(), "files": 5000, "bytes": len(payload) * 5000,
            "cold_method": "fsync + posix_fadvise DONTNEED" if hasattr(os, "posix_fadvise") else "first query; OS cache uncontrolled",
            "warm_method": "full corpus pre-read before content samples; repeated identical product queries",
            "measurements": measurements}, ensure_ascii=False, indent=2))
        close_gateway_process(gateway)
    for name, measurement in measurements.items():
        reason = "scan_limit" if name.startswith("limited_") else "entry_limit" if name in {"glob", "grep"} else None
        for row in [measurement["first"], *measurement["warm"]]:
            assert row["request_id"] and row["request_id"] == row["response_request_id"], (name, row)
            assert row["status"] == 200, (name, row)
            assert row["entries"] == measurement["expected_entries"], (name, row)
            assert row["reason"] == reason, (name, row)
            assert row["coverage"] == ("partial" if reason else "complete"), (name, row)
            assert bool(row["next_cursor"]) is bool(reason), (name, row)
        assert measurement["p95_ms"] <= measurement["p95_limit_ms"], (name, measurement["p95_ms"])
        assert measurement["max_ms"] <= measurement["max_limit_ms"], (name, measurement["max_ms"])
