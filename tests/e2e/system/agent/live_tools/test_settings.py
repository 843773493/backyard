"""真实模型从用户用语自行选择设置入口。每个问题使用独立会话，预先固定允许的读取目标。"""

import json
from pathlib import Path

import pytest

from tests.e2e.system.agent.live_tools.harness import LiveTools, data

pytestmark = [pytest.mark.asyncio, pytest.mark.upstream("model", "live_tools", live_only=True)]

# 任务只要求核对现状，避免触发模型探测或改动测试机。
CASES = (
    ("查下当前工作区配置里的默认助手是谁。", ("field:/default_agent", "context:current")),
    ("Which model plan is assigned to the default agent in this workspace?", ("agent:default", "field:/agents/default/model_plan_id", "context:current")),
    ("帮我看下默认助手的会话自动起名开了没。", ("task:automatic", "field:/agents/default/derived_tasks/session_naming")),
    ("默认助手会预测我下一句要说什么吗？帮我核实下配置。", ("task:composer_predictions", "field:/agents/default/derived_tasks/composer_predictions")),
    ("What's the idle compression threshold for the default assistant?", ("task:idle", "field:/agents/default/derived_tasks/context_compaction/idle")),
    ("这个工作区的模型方案都叫什么名字？", ("model_plan:default", "field:/llm/model_plans")),
    ("列一下当前工作区的模型服务商，不要输出密钥。", ("provider:hyf_newapi", "field:/llm/providers")),
    ("Which models are configured under hyf_newapi?", ("model:hyf_newapi/deepseek-flash", "field:/llm/providers/hyf_newapi/models")),
    ("核实一下当前工作区默认助手设置的是哪个时区。", ("field:/agents/default/timezone",)),
    ("What's the language setting of the default agent?", ("field:/agents/default/language",)),
    ("帮我核实一下默认助手的名字和简介。", ("agent:default", "field:/agents/default/name", "field:/agents/default/description")),
    ("查当前工作区的 LLM 请求日志保留条数。", ("field:/logging/llm_requests/retention/max_records", "field:/logging/llm_requests/retention")),
    ("查一下这个工作区调用模型时的代理配置。", ("field:/network/proxy", "field:/profiles/provider.hyf_newapi/settings/network/proxy")),
    ("看一下当前工作区 default 方案的主模型是啥。", ("model_plan:default", "field:/llm/model_plans/default")),
    ("当前工作区的模型方案 history 都配了哪些备用模型？", ("model_plan:history", "field:/llm/model_plans/history")),
    ("查一下工作区配置里 deepseek-flash 看图的开关。", ("model:hyf_newapi/deepseek-flash", "field:/profiles/model.hyf_newapi.deepseek-flash/settings/model_options/api_mode/model_info/supports_vision")),
    ("Check the configured context limit for deepseek-flash.", ("model:hyf_newapi/deepseek-flash", "field:/profiles/model.hyf_newapi.deepseek-flash/settings/model_options/api_mode/model_info/max_input_tokens")),
    ("工作区的默认助手配了哪些需要确认的工具？", ("field:/agents/default/tools/confirmation_required", "field:/agents/default/tools")),
    ("What is the configured endpoint for hyf_newapi? Omit credentials.", ("provider:hyf_newapi", "field:/profiles/provider.hyf_newapi/settings/model_options/endpoint")),
    ("默认助手有几个派生任务开着？请核对实际配置。", ("field:/agents/default/derived_tasks", "task:automatic")),
)


@pytest.fixture(scope="module")
def e2e_workspace_config_path(e2e_workspace_config_path: str) -> str:
    # 通用测试模板声明了测试专用工具。这里使用发行版原始工具和 Skill 选择。
    path = Path(e2e_workspace_config_path)
    config = json.loads(path.read_text())
    config["settings"]["workspace"]["agents"]["default"]["tools"].pop("custom")
    path.write_text(json.dumps(config, ensure_ascii=False))
    return str(path)


async def _business_calls(client, run):
    """按实际执行顺序读取编排子调用，程序可以只向模型返回过滤后的摘要。"""
    endpoint = f"/api/v1/sessions/{run.session_id}/threads/{run.observed['submission']['thread_id']}/history/evidence"
    parents = {}
    if any(call["name"] == "run_code" for call in run.calls):
        # 近期取材只返回有界尾页。独立测试会话按原时间范围读完每一页，避免丢掉前面的编排。
        history = {"mode": "time_range", "include_tool_results": True, "limit": 64,
                   "start": "2000-01-01T00:00:00Z", "end": "2100-01-01T00:00:00Z"}
        while True:
            page = data(await client.post(endpoint, json=history))
            for row in page["items"]:
                if row["role"] == "tool":
                    parents.setdefault(row["text"], []).append(row["item_uri"])
            if not page.get("next_cursor"):
                break
            history["cursor"] = page["next_cursor"]
    for call in run.calls:
        receipt = run.receipts.get(call["id"], {})
        if call["name"] == "invoke_extension_tool":
            yield call["args"]["tool_name"], receipt.get("status"), receipt.get("content")
        elif call["name"] == "run_code" and receipt.get("status") == "success":
            matches = parents.get(receipt["content"])
            assert matches, "取材未覆盖本次编排回执"
            query = {"mode": "program_calls", "item_uri": matches.pop(0), "limit": 64}
            while True:
                page = data(await client.post(endpoint, json=query))
                assert page["detail_state"] == "available"
                for child in page["program_calls"]:
                    if child["tool_name"] != "invoke_extension_tool":
                        continue
                    selected = data(await client.post(endpoint, json={
                        "mode": "program_calls", "item_uri": query["item_uri"],
                        "expected_version": page["version"], "sequence": child["sequence"],
                    }))
                    record, = selected["program_calls"]
                    assert record["operation_id"] == child["operation_id"]
                    yield record["target"], record["status"], record.get("result")
                if not page.get("next_cursor"):
                    break
                query["cursor"] = page["next_cursor"]


@pytest.mark.parametrize(("prompt", "targets"), CASES, ids=[f"setting-{i:02}" for i in range(len(CASES))])
async def test_settings_discovery(live_tools: LiveTools, e2e_workspace_config_path, prompt, targets):
    session = await live_tools.new_session("设置查询")
    path = Path(e2e_workspace_config_path)
    before = path.read_bytes()
    async with live_tools.exercise(session, prompt + " 只读核实，简短回答，不要做网络探测或更改设置。") as run:
        entries = [entry async for entry in _business_calls(live_tools.client, run)]
        names = [name for name, _, _ in entries]
        hits = set()
        for name, status, result in entries:
            if status != "success" or name not in {"read_settings", "search_settings"}:
                continue
            if isinstance(result, str):
                result = json.loads(result)
            if isinstance(result, dict):
                result = result.get("result", result)
            if not isinstance(result, dict) or result.get("state") in {"failed", "rejected"}:
                continue
            if "thread" in result and "workspace_overrides" in result:
                hits.add("context:current")
            for item in result.get("items", []):
                hits.add(f"{item.get('domain')}:{item['id']}")
        matched = sorted(hits.intersection(targets))
        first = run.calls[0]["name"] if run.calls else None
        run.observed.update(accepted_targets=targets, entries=names, matched=matched, unchanged=before == path.read_bytes(),
                            first_tool=first, file_first=first in {"glob", "grep", "read_file", "exec_command"})
        assert run.observed["unchanged"] and "apply_settings" not in names
        assert names and names[0] in {"search_settings", "read_settings"}, names
        assert matched, (targets, sorted(hits))
