"""通过真实模型请求验证扩展发现、Skill 发布与后续加载。"""

from __future__ import annotations

import asyncio
import json

import commentjson
import pytest

from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    RuntimeSourceCase,
    _job,
    _send,
    _tool_reply,
)
from tests.integration.backend.sessions.test_runtime_source_pipeline import (
    source_case as source_case,  # noqa: PLC0414 - 使用当前文件的隔离工作区。
)
from tests.support.api_helpers import create_session


@pytest.mark.parametrize("source_case", [{}, {"managed_gateway": True}], indirect=True)
async def test_create_skill_uses_extension_catalog_and_publishes_loadable_markdown(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "创建并加载 Skill")
    name = "review-example"
    description = "当请求指定审查范围时使用。"
    instructions = "# 审查示例\n\n先确认审查范围，再查找受影响的调用方。\n"
    invocation = {
        "tool_name": "create_skill",
        "arguments": {"name": name, "description": description, "instructions": instructions},
    }
    calls = await case.plan(session, [
        _tool_reply("skill_load", {"name": "skill-creator"}, "creator-guide"),
        _tool_reply("search_tools", {"tool_ids": ["create_skill"]}, "search-create"),
        _tool_reply("invoke_extension_tool", invocation, "create"),
        _tool_reply("invoke_extension_tool", {
            "tool_name": "create_skill", "arguments": {**invocation["arguments"], "instructions": "覆盖内容"},
        }, "duplicate"),
        {"content": "已完成创建。"},
    ])
    await _job(case, (await _send(case, session, "创建一个用于审查的 Skill。"))["job_id"])

    first_request = case.request(calls[0])
    names = {tool["function"]["name"] for tool in first_request["tools"]}
    assert {"search_tools", "invoke_extension_tool", "skill_load"} <= names
    assert "create_skill" not in names
    assert "# 制作 Skill" in json.dumps(case.request(calls[1])["messages"], ensure_ascii=False)

    discovery, = case.tool_result(f"{calls[1]}:tool-call:search-create")["results"]
    assert discovery["status"] == "available"
    assert discovery["invocation"] == {"entry_point": "invoke_extension_tool", "tool_name": "create_skill"}
    assert set(discovery["input_schema"]["required"]) == {"name", "description", "instructions"}
    assert discovery["skill_names"] == ["skill-creator"]

    published = case.tool_result(f"{calls[2]}:tool-call:create")
    assert published["status"] == "success", published
    file, = published["files"]
    assert file["state"] == "published"
    assert file["path"].endswith(f"/resources/files/root/.boxteam/skills/{name}/SKILL.md")
    duplicate = case.tool_result(f"{calls[3]}:tool-call:duplicate")
    assert duplicate["status"] == "error" and duplicate["code"] == "revision_conflict", duplicate
    skill_path = case.workspace / ".boxteam" / "skills" / name / "SKILL.md"
    assert skill_path.read_text(encoding="utf-8") == f"---\nname: {name}\ndescription: {description}\n---\n\n{instructions}"

    reader = await create_session(case.client, "读取新发布的 Skill")
    load_calls = await case.plan(reader, [
        _tool_reply("skill_load", {"name": name}, "load-created"),
        {"content": "已加载。"},
    ])
    await _job(case, (await _send(case, reader, "请使用新发布的审查 Skill。"))["job_id"])
    loaded = case.tool_result(f"{load_calls[0]}:tool-call:load-created")
    assert loaded["status"] == "loaded", loaded
    assert "先确认审查范围，再查找受影响的调用方。" in json.dumps(
        case.request(load_calls[1])["messages"], ensure_ascii=False,
    )

    config = case.workspace / ".boxteam/workspace.jsonc"
    document = commentjson.loads(config.read_text(encoding="utf-8"))
    document["settings"]["workspace"]["resources"] = {
        "skill_sources": {"bundled_groups": []},
    }
    config.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    async with asyncio.timeout(15):
        while case.container.config_service.get_bundled_skill_groups():
            await asyncio.sleep(0.05)
    calls = await case.plan(session, [
        _tool_reply("skill_load", {"name": "skill-creator"}, "removed-creator-guide"),
        {"content": "已使用新的 Skill 配置。"},
    ])
    await _job(case, (await _send(case, session, "用当前配置重新查找 Skill。"))["job_id"])
    assert case.tool_result(f"{calls[0]}:tool-call:removed-creator-guide")["status"] != "loaded"


@pytest.mark.parametrize("source_case", [{"managed_gateway": True}], indirect=True)
async def test_workspace_codex_skill_load_and_tracking_use_the_existing_catalog(source_case: RuntimeSourceCase) -> None:
    case = source_case
    session = await create_session(case.client, "加载工作区 Codex Skill")
    path = case.workspace / ".codex/skills/review-codex/SKILL.md"
    path.parent.mkdir(parents=True)
    header = (
        '---\nname: "review-codex"\ndescription: >-\n  审查指定模块的\n  跨层调用。\n'
        'metadata:\n  short-description: "审查辅助"\n---\n'
    )
    path.write_text(header + "Codex 原版审查正文\n", encoding="utf-8")
    calls = await case.plan(session, [
        _tool_reply("skill_load", {"name": "review-codex", "mode": "tracked"}, "load-codex"),
        {"content": "已加载。"},
    ])
    await _job(case, (await _send(case, session, "用 review-codex 审查。"))["job_id"])
    advertised = json.dumps(case.request(calls[0])["messages"], ensure_ascii=False)
    assert "审查指定模块的 跨层调用。" in advertised
    assert "Codex 原版审查正文" not in advertised
    loaded = case.tool_result(f"{calls[0]}:tool-call:load-codex")
    assert loaded["status"] == "loaded" and loaded["tracked"] is True, loaded
    uri = loaded["display_uri"]
    assert uri.endswith("/resources/skills/codex_review-codex/SKILL.md")
    assert "Codex 原版审查正文" in json.dumps(case.request(calls[1])["messages"], ensure_ascii=False)

    updated = header + "Codex 更新审查正文\n"
    path.write_text(updated, encoding="utf-8")
    files = case.container.workspace_file_resource_registry
    async with asyncio.timeout(8):
        while files.snapshot(uri).content != updated:
            await asyncio.sleep(0.02)
    next_call, = await case.plan(session, [{"content": "已使用更新。"}])
    await _job(case, (await _send(case, session, "继续审查。"))["job_id"])
    assert "Codex 更新审查正文" in json.dumps(case.request(next_call)["messages"], ensure_ascii=False)
