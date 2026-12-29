from __future__ import annotations

import pytest

from app.agents.policy import ToolMetadata
from app.services.infrastructure.config_service import ConfigService


@pytest.fixture
def service(workspace_config_service: ConfigService, workspace_config_snapshots):
    config = {
        **workspace_config_snapshots.base.to_dict(),
        "default_agent": "coder",
        "agents": {
            "coder": {
                "tools": {
                    "denylist": ["write_file"],
                    "policy": {
                        "rules": {
                            "by_tool": {
                                "write_file": {"execution_enabled": False}
                            }
                        }
                    }
                }
            }
        },
        "tooling": {
            "policy_defaults": {
                "execution_enabled": True,
                "model_visible": True,
                "confirmation_required": False,
            },
            "policy_rules": {
                "by_origin": {},
                "by_kind": {},
                "by_group": {},
                "by_tool": {"read_file": {"model_visible": False}},
            },
            "restrictions": {},
        },
        "development": {"test_tools": False},
    }
    with workspace_config_service.use_snapshot(workspace_config_snapshots.build(config)):
        yield workspace_config_service


def test_omitted_agent_id_resolves_to_configured_default_without_default_entry(
    service: ConfigService,
) -> None:
    assert service.get_agent_tool_config() == {
        "allowlist": [],
        "denylist": ["write_file"],
        "confirmation_required": [],
        "custom": [],
    }
    assert service.get_tool_policy_resolver() is not None


@pytest.mark.parametrize("agent_id", ["default", "missing"])
def test_explicit_unknown_agent_id_fails_tool_config_and_policy_lookup(
    service: ConfigService,
    agent_id: str,
) -> None:
    with pytest.raises(ValueError, match=f"agent {agent_id} 不存在"):
        service.get_agent_tool_config(agent_id)
    with pytest.raises(ValueError, match=f"agent {agent_id} 不存在"):
        service.get_tool_policy_resolver(agent_id)


def test_tool_policy_resolver_keeps_global_and_agent_rules(
    service: ConfigService,
) -> None:
    resolver = service.get_tool_policy_resolver()
    assert "write_file" in service.resolve_agent_tool_policy().disabled_names
    global_policy = resolver.resolve(
        ToolMetadata(
            tool_id="read_file",
            origin="builtin",
            kind="default",
            group_id="default",
        )
    )
    agent_policy = resolver.resolve(
        ToolMetadata(
            tool_id="write_file",
            origin="builtin",
            kind="default",
            group_id="default",
        )
    )

    assert global_policy.model_visible is False
    assert agent_policy.execution_enabled is False


def test_enabled_custom_tools_follow_policy_and_mcp_catalog(service, workspace_config_snapshots, monkeypatch):
    config = service.get_snapshot().to_dict()
    tools = config["agents"]["coder"]["tools"]
    tools["custom"] = [{"name": "example_tool", "factory": "example.tools:create_tool"}]
    original = workspace_config_snapshots.build(config)
    with service.use_snapshot(original):
        names = service.enabled_custom_tool_names("coder")
        assert names == {"example_tool"}
        with monkeypatch.context() as patch:
            patch.setattr(service, "get_tool_policy_resolver", lambda _: pytest.fail("重复解析相同策略"))
            assert service.enabled_custom_tool_names("coder") is names
        service.set_mcp_tool_names(frozenset({"mcp__test__read"}))
        assert service.enabled_custom_tool_names("coder") is not names
        tools["denylist"].append("example_tool")
        with service.use_snapshot(workspace_config_snapshots.build(config)):
            assert service.enabled_custom_tool_names("coder") == frozenset()
        assert service.enabled_custom_tool_names("coder") == names
