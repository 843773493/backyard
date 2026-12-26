"""从真实插件声明边界验证模板的可移植字段和依赖图。"""

import pytest
from pydantic import ValidationError

from app.schemas.gateway.service_plugin import PluginContributions


def template(kind, **values):
    return {"id": kind, "kind": kind, "format_version": 1, "name": "每日工作", "values": values}


def test_template_graph_has_only_explicit_public_fields():
    values = [
        dict(template("agent", system_prompt="整理今日工作"), depends_on=["model_plan", "skill_set"]),
        template("model_plan", fallback_count=1),
        template("skill_set", bundled_groups=["gateway-context"]),
        template("configuration", auto_summarize=True),
        template("persistent_task", content="汇总", daily_at="08:15", timezone="Asia/Shanghai", delivery_mode="queue"),
        template("mcp", transport="streamable_http", authorization="只读"),
        template("channel", platform="chat", authorization="直接消息"),
    ]
    parsed = PluginContributions.model_validate({"templates": values})
    assert [item.values for item in parsed.templates] == [item["values"] for item in values]
    assert not any(item.shareable for item in parsed.templates)


@pytest.mark.parametrize("invalid", [
    template("agent", system_prompt="ok", tools={"allowlist": ["all"]}),
    template("agent", system_prompt="读取 /home/me/private"),
    template("agent", system_prompt="secret:credential"),
    template("agent", system_prompt=r"C:\Users\me\token"),
    template("model_plan", provider_id="private"),
    template("model_plan", fallback_count=True),
    template("configuration", auto_summarize=True, env="TOKEN"),
    template("mcp", transport="stdio", authorization="ok", command="run"),
    template("channel", platform="chat", authorization="ok", account_id="source"),
    template("skill_set", bundled_groups=["invalid/path"]),
    template("persistent_task", content="x", timezone="UTC", daily_at="24:00", delivery_mode="queue"),
    template("persistent_task", content="x", timezone="Bad/Zone", daily_at="08:00", delivery_mode="queue"),
    template("persistent_task", content="x", timezone="UTC", daily_at="08:00", delivery_mode="queue", enabled=True),
    dict(template("model_plan"), format_version=2),
    dict(template("model_plan"), depends_on=["other"]),
])
def test_invalid_template_rejects_entire_contribution(invalid):
    with pytest.raises(ValidationError, match=invalid["id"]):
        PluginContributions.model_validate({"templates": [template("agent", system_prompt="ok") | {"id": "valid"}, invalid]})


def test_template_cycle_and_duplicate_identity():
    first = dict(template("model_plan"), depends_on=["agent"])
    second = dict(template("agent", system_prompt="ok"), depends_on=["model_plan"])
    with pytest.raises(ValidationError, match="循环"):
        PluginContributions.model_validate({"templates": [first, second]})
    with pytest.raises(ValidationError, match="重复"):
        PluginContributions.model_validate({"templates": [first, first]})
