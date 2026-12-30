"""字段目录和插件设置必须沿用实际定义中的限制。"""

import pytest

from app.services.infrastructure.config.assisted_plugins import (
    declared_fields,
    plugin_values,
)
from app.services.infrastructure.config.setting_fields import (
    REMOVE,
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
