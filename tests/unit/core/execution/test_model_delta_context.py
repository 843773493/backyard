import asyncio
from unittest.mock import Mock

import pytest
from langchain_core.callbacks import AsyncCallbackManager
from langchain_core.messages import HumanMessage
from langchain_core.outputs import LLMResult

from app.core.model_delta_context import (
    AgentRunLifecycleCallbackHandler,
    AgentToolExecutionCallbackHandler,
    ModelDeltaSink,
    claim_model_run_id,
)


@pytest.mark.asyncio
async def test_model_and_graph_notifications_do_not_dispatch_empty_callbacks_to_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = Mock(spec=ModelDeltaSink)
    manager = AsyncCallbackManager(handlers=[
        AgentToolExecutionCallbackHandler(sink), AgentRunLifecycleCallbackHandler(sink),
    ])
    dispatch = Mock(side_effect=AssertionError("空回调不应占用线程池"))
    monkeypatch.setattr(asyncio.get_running_loop(), "run_in_executor", dispatch)
    model, = await manager.on_chat_model_start({}, [[HumanMessage(content="读取文件")]])
    assert claim_model_run_id(sink) == str(model.run_id)

    await model.on_llm_new_token("读取")
    await model.on_llm_end(LLMResult(generations=[]))
    chain = await manager.on_chain_start({}, {})
    await chain.on_chain_end({})
    tool = await manager.on_tool_start({"name": "read_file"}, "README")
    await tool.on_tool_end("ok")
    failed = await manager.on_tool_start({"name": "read_file"}, "missing")
    await failed.on_tool_error(FileNotFoundError("missing"))
    assert sink.observe_tool_completion.call_count == 2
    dispatch.assert_not_called()
