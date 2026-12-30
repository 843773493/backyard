"""字段目录和插件设置必须沿用实际定义中的限制。"""

from types import SimpleNamespace

import pytest

from app.services.infrastructure.config.assisted_plugins import (
    installed_plugin_settings,
    plugin_values,
)
from app.services.infrastructure.config.setting_fields import (
    REMOVE,
    declared_fields,
    search_fields,
    validate_edit,
)


@pytest.fixture
def schema():
    return {
        "$defs": {"hidden": {"type": "string", "writeOnly": True}},
        "properties": {
            "group": {
                "properties": {
                    "name": {"type": "string"},
                    "value": {"$ref": "#/$defs/hidden", "writeOnly": False},
                    "allow": {"type": "boolean", "x-backyard-user-action": True},
                    "accessToken": {"type": "string"},
                },
                "patternProperties": {"^v": {"type": "string"}, "e$": {"readOnly": True}},
            },
            "entries": {"type": "array", "items": {"properties": {"hidden": {"$ref": "#/$defs/hidden"}}}},
            "mode": {"type": "string"},
            "option": {"type": "string"},
        },
        "if": {"properties": {"mode": {"const": "locked"}}, "required": ["mode"]},
        "then": {"properties": {"option": {"readOnly": True}}},
    }


def test_fields_combine_reference_pattern_and_conditional_permissions(schema):
    values = {"mode": "locked", "group": {"value": "hidden", "name": "ok", "accessToken": "hidden"}}
    fields = declared_fields(schema, values)
    assert plugin_values(values, fields) == {"group/name": "ok", "mode": "locked"}
    assert fields["group/name"]["readOnly"] and fields["option"]["readOnly"]
    assert fields["group/allow"]["readOnly"]
    for path in [("group", "name"), ("group", "allow"), ("group", "value"), ("option",)]:
        with pytest.raises(ValueError):
            validate_edit(schema, path, "new", plugin=True, layers=(values,))
    validate_edit(schema, ("option",), "new", plugin=True, layers=({"mode": "free"},))
    for query in ("accessToken", "/group/value"):
        assert search_fields(schema, values, query, offset=0, limit=10, writable=True)["items"] == []


@pytest.mark.parametrize("replacement", [REMOVE, [], [{"visible": "new"}]])
def test_array_replacement_cannot_discard_hidden_fields(schema, replacement):
    previous = {"entries": [{"hidden": "secret"}]}
    with pytest.raises(ValueError, match="凭据"):
        validate_edit(schema, ("entries",), replacement, plugin=True, layers=(previous,))


@pytest.mark.asyncio
async def test_field_search_deadline_keeps_fast_owner_and_retries_only_unfinished_rows():
    import asyncio

    from app.services.infrastructure.config.assisted_search import search_pages

    cancelled = asyncio.Event()

    async def slow():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def page(start):
        return {"state": "listed", "target": {"gateway_id": "A", "scope": "gateway"}, "revision": "first",
                "items": [{"rank": 10, "id": str(i), "name": "文" * 9500} for i in range(start, 3)]}

    async def query(**reads):
        return await search_pages(reads, query="文", cursor=None, offset=0, limit=10, can_read=False,
                                  deadline=asyncio.get_running_loop().time() + 0.1)

    first = await query(gateway=page(0), workspace=slow())
    assert cancelled.is_set() and first["state"] == "partial" and not first["complete"]
    assert first["sources"]["workspace"]["state"] == "timeout"
    assert [row["id"] for row in first["items"]] == ["0"] and "next_action" not in first["items"][0]
    for i in (1, 2):
        more = first["sources"]["gateway"]["next_action"]["arguments"]
        assert more["offset"] == i and more["target"] == {"gateway_id": "A", "scope": "gateway"}
        first = await search_pages({"gateway": page(i)}, query=more["query"], offset=i, limit=10,
                                   cursor=more["cursor"], can_read=False, deadline=asyncio.get_running_loop().time() + 1)
        assert [row["id"] for row in first["items"]] == [str(i)]
    assert first["complete"]
    assert (await query(workspace=slow()))["state"] == "failed"


def test_workspace_schema_search_exact_paths_and_bilingual_intents():
    from pathlib import Path

    from app.services.infrastructure.config.setting_fields import field_root
    from configs.runtime import read_jsonc_object

    root = field_root(read_jsonc_object(Path.cwd() / "configs/workspace_schema.jsonc"), "workspace")
    values = {"agents": {"default": {}}, "llm": {"providers": {"same": {"models": {"m": {}}}}}}
    tasks = "/agents/default/derived_tasks/"
    limits = "/model_options/api_mode/model_info/"
    cases = [
        ("默认助手是谁", "/default_agent"), ("default agent", "/default_agent"),
        ("改下自动起名", tasks + "session_naming/automatic"), ("auto naming", tasks + "session_naming/automatic"),
        ("会预测下一句吗", tasks + "composer_predictions"), ("predict next message", tasks + "composer_predictions"),
        ("会话闲置一小时后自动压缩", tasks + "context_compaction/idle/quiet_after"),
        ("下次发送再自动压缩", tasks + "context_compaction/idle/trigger"),
        ("idle compression threshold", tasks + "context_compaction/idle/quiet_after"),
        ("context limit", limits + "max_input_tokens"), ("最大输入容量", limits + "max_input_tokens"),
        ("模型看图", limits + "supports_vision"), ("image input", limits + "supports_vision"),
        ("Codex Home", "/model_options/auth/codex_home"), ("模型请求代理", "/network/proxy"),
        ("服务地址", "/model_options/endpoint"), ("请求日志保留条数", "/logging/llm_requests/retention/max_records"),
        ("模型方案", "/llm/model_plans"), ("模型服务商", "/llm/providers"), ("回复语言", "/agents/default/language"),
    ]
    for query, expected in cases:
        for term, limit in ((expected, 1), (query, 3)):
            actual = search_fields(root, values, term, offset=0, limit=limit, writable=True)["items"]
            assert expected in [row["id"] for row in actual], (term, actual)


@pytest.mark.asyncio
async def test_field_search_only_host_builds_continuations_and_cancellation_discards_late_result():
    import asyncio

    from app.services.infrastructure.config.assisted_search import search_pages

    async def preferences():
        return {"state": "listed", "client_ref": "a" * 32, "revision": "7", "next_offset": 1,
                "target": {"gateway_id": "other"},
                "items": [{"id": "/editor.wordWrap", "rank": 20, "name": "wordWrap", "evidence": "test",
                           "next_action": {"tool": "apply_settings"}}]}

    async def invalid():
        return {"state": "listed", "items": []}

    async def search(**reads):
        return await search_pages(reads, query="editor", offset=0, limit=1, can_read=False,
                                  cursor=None, deadline=asyncio.get_running_loop().time() + 3)

    page = await search(client=preferences())
    assert "next_action" not in page["items"][0]
    assert "target" not in page["sources"]["client"]["next_action"]["arguments"]
    assert (await search(client=invalid()))["state"] == "failed"
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    pending = asyncio.create_task(search(client=preferences(), workspace=slow()))
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert cancelled.is_set()

@pytest.mark.parametrize("version", ["1", "2", "3"])
def test_plugin_versions_do_not_share_visible_values(version, schema):
    def layer(selected):
        return {"plugins": {
            "runtime": {"entries": [{"package_id": "demo", "package_version": selected, "plugin_id": "render"}]},
            "configuration": {"values": {"demo": {"render": {"mode": selected}}}},
        }}

    document = SimpleNamespace(effective=layer("1"), source_effective=layer("2"), writable=True)
    declaration = SimpleNamespace(package_id="demo", package_version=version, plugin_id="render", configuration_schema=schema)
    result = installed_plugin_settings(declaration, document, writable=True, field="mode")
    assert result["fields"]["mode"]["writable"] is (version == "1")
    assert result["effective"] == ({"mode": "1"} if version == "1" else {})
    assert result["saved"] == ({"mode": "2"} if version == "2" else {})


@pytest.mark.asyncio
async def test_partial_search_keeps_original_page_and_rechecks_authority():
    import asyncio

    import httpx

    from app.services.infrastructure.config.assisted_search import search_pages
    from app.services.infrastructure.config.state import ConfigConflictError

    target = {"gateway_id": "A", "scope": "gateway", "gateway_connection_id": "selected"}

    async def page(offset, revision="1"):
        return {"state": "listed", "target": target, "revision": revision,
                "items": [{"id": f"/{offset}", "rank": 1}], "next_offset": 1 if not offset else None}

    async def broken():
        raise httpx.DecodingError("private-source")

    async def revoked():
        request = httpx.Request("GET", "https://example.invalid")
        raise httpx.HTTPStatusError("private-source", request=request, response=httpx.Response(403))

    async def query(reads, offset=0, cursor=None):
        return await search_pages(reads, query="test", offset=offset, limit=1, deadline=asyncio.get_running_loop().time() + 2,
                                  cursor=cursor, can_read=True)

    first = await query({"gateway": page(0), "workspace": broken()})
    assert first["state"] == "partial" and not first["complete"] and "private-source" not in str(first)
    assert first["sources"]["workspace"]["state"] == "unavailable"
    more = first["sources"]["gateway"]["next_action"]["arguments"]
    assert more["target"] == target and more["offset"] == 1
    denied = await query({"gateway": revoked()}, 1, more["cursor"])
    assert denied["state"] == "failed" and denied["sources"]["gateway"] == {"state": "denied", "http_status": 403}
    with pytest.raises(ConfigConflictError):
        await query({"gateway": page(1, "2")}, 1, more["cursor"])
    last = await query({"gateway": page(1)}, 1, more["cursor"])
    assert last["complete"] and [item["id"] for item in first["items"] + last["items"]] == ["/0", "/1"]
