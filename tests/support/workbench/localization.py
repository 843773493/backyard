"""Web 和 Electron 原版语言切换使用的可控模型回放。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from app.testing.model_stream import build_cassette, chat_completion_frames
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.ports import integration_ports_for_file


@pytest.fixture
def localization_execution_interaction(
    request: pytest.FixtureRequest,
    metadata_case: tuple[httpx.AsyncClient, TestRunContext, Path, ModelStreamReplay],
) -> str:
    _, _, workspace, _ = metadata_case
    config = json.loads((workspace / ".boxteam/workspace.jsonc").read_text(encoding="utf-8"))
    llm = config["settings"]["workspace"]["llm"]
    primary = llm["model_plans"]["default"]["primary"]
    model = llm["providers"][primary["provider_id"]]["models"][primary["model_id"]]["model"]
    cassette = build_cassette(
        asset_id='localization-running-execution', model=model,
        url=f'http://127.0.0.1:{integration_ports_for_file(Path(request.node.path)).port(10)}/v1/chat/completions',
        frames=chat_completion_frames(response_id='localization-running-execution', model=model,
            deltas=[{'role': 'assistant', 'content': '语言切换后执行完成 /home/alice/{0}'}], finish_reason='stop'),
    )
    return json.dumps(cassette.raw['interactions'], ensure_ascii=False)
