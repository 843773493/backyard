from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event, Thread

import pytest

from app.runtime import provider_model
from app.runtime.agent_runtime import prepare_agent_model
from app.services.business.agent_service import AgentService
from app.services.infrastructure.config_service import ConfigService
from configs.installer import install_user_configuration
from tests.support.workspaces import render_test_workspace_config


@pytest.fixture
def agent_config_service(tmp_path: Path) -> ConfigService:
    install_user_configuration(config_root=tmp_path, profile="default")
    return ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=tmp_path / "workspace.jsonc",
    )


@pytest.mark.asyncio
async def test_generated_agents_display_same_effective_tools_as_policy(
    agent_config_service: ConfigService,
) -> None:
    service = AgentService(config_service=agent_config_service)

    agents = {agent.agent_id: agent for agent in await service.list()}

    assert set(agents) == {"default", "coder", "reviewer", "researcher", "memory"}
    assert all(agent.default_model_plan_id == "" for agent in agents.values())
    for agent_id, agent in agents.items():
        assert set(agent.tools) == set(
            agent_config_service.resolve_agent_tool_policy(agent_id).enabled_names
        )
    assert "edit_file" in agents["coder"].tools
    assert "send_message_to_thread" in agents["coder"].tools
    assert set(agents["reviewer"].tools) == {"read_file", "glob", "grep", "search_tools"}
    assert set(agents["researcher"].tools) == {"read_file", "glob", "grep", "search_tools", "web_search", "fetch_webpage"}


@pytest.mark.asyncio
async def test_agent_list_defers_sdk_failure_to_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    install_user_configuration(config_root=tmp_path, profile="default")
    source = tmp_path / "workspace.jsonc"
    template = Path("configs/tests/workspace/default.jsonc").read_text(encoding="utf-8")
    source.write_text(render_test_workspace_config(template), encoding="utf-8")
    agent_config_service = ConfigService(config_dir=tmp_path, config_path=source)
    calls = []
    error = RuntimeError("SDK 初始化失败")

    def fail_sdk(provider, _runtime, **_kwargs):
        calls.append(provider["provider_id"])
        raise error

    monkeypatch.setattr(provider_model, "build_model_from_provider", fail_sdk)
    agents = await AgentService(config_service=agent_config_service).list()
    assert next(agent for agent in agents if agent.agent_id == "default").default_model_plan_id == "default"
    assert calls == []
    with pytest.raises(RuntimeError, match="当前选择的模型配置不可用") as caught:
        prepare_agent_model("default", agent_config_service)
    assert caught.value.__cause__ is error
    assert calls == [agent_config_service.get_agent_runtime_config("default")["models"][0]["provider_id"]]


@pytest.mark.asyncio
async def test_agent_catalog_tool_policy_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    agent_config_service: ConfigService,
) -> None:
    entered, heartbeat, release = Event(), Event(), Event()
    observed: list[bool] = []
    errors: list[str] = []
    loop = asyncio.get_running_loop()

    def wait_for_observer() -> None:
        if not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise RuntimeError("测试观察线程未释放 Provider 校验")

    def observe() -> None:
        try:
            if not entered.wait(10):
                errors.append("Provider 校验未开始")
                return
            loop.call_soon_threadsafe(heartbeat.set)
            # 校验还未返回时，健康检查等同循环请求必须有机会执行。
            observed.append(heartbeat.wait(2))
        finally:
            release.set()

    original = agent_config_service.resolve_agent_tool_policy

    def resolve(*args, **kwargs):
        wait_for_observer()
        return original(*args, **kwargs)

    monkeypatch.setattr(agent_config_service, "resolve_agent_tool_policy", resolve)
    observer = Thread(target=observe, daemon=True)
    observer.start()
    try:
        agents = await AgentService(config_service=agent_config_service).list()
    finally:
        release.set()
        await asyncio.to_thread(observer.join, 10)

    assert not observer.is_alive()
    assert errors == []
    assert observed == [True], "Agent 列表的工具策略读取阻塞了工作区事件循环"
    assert agents
    assert all(agent.default_model_plan_id == "" for agent in agents)
