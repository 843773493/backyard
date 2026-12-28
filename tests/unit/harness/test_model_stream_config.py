from __future__ import annotations

import json
from contextlib import aclosing
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.services.infrastructure.config_service import ConfigService
from app.testing.model_stream import load_model_stream_config
from tests.e2e import conftest as e2e_fixtures
from tests.harness.python.upstream import UpstreamMode, UpstreamSelection
from tests.support.model_stream.config import (
    ModelStreamReplay,
    prepare_e2e_model_stream_config,
)
from tests.unit.agents import conftest as agent_fixtures

CONFIG_PATH = Path.cwd() / "configs" / "tests" / "model_stream" / "model_stream.jsonc"


def test_handwritten_responses_require_exact_consumption_without_publishing(tmp_path: Path) -> None:
    control = Mock()
    control.plan_model_calls.return_value = ["first", "second"]
    replay = ModelStreamReplay(control, CONFIG_PATH, tmp_path)
    assert not replay.receipt()["accepted"]
    replay.plan_responses("session", "thread", ["第一轮", "第二轮"])
    (tmp_path / "first.json").write_text("{}")
    unexpected = tmp_path / "unplanned.json"
    unexpected.write_text("{}")
    assert not replay.receipt()["accepted"]
    unexpected.rename(tmp_path / "second.json")
    receipt = replay.receipt()
    assert receipt["accepted"] and receipt["sent"] == 0 and receipt["usage"] is None
    assert receipt["source"] == "handwritten" and receipt["replayed"] == 2
    with pytest.raises(RuntimeError, match="不得发布"):
        replay.publish(receipt)


@pytest.mark.parametrize("mode", ["live", "record", "replay"])
def test_prepare_e2e_model_stream_config_overrides_mode_and_artifact_root(
    tmp_path: Path,
    mode: str,
) -> None:
    output_root = tmp_path / "test_model_stream_replay"
    generated = prepare_e2e_model_stream_config(
        CONFIG_PATH,
        runtime_root=output_root / "runtime",
        artifacts_dir=output_root / "artifacts",
        upstream=UpstreamSelection(mode, frozenset({"model"}) if mode != "replay" else frozenset()),
    )

    config = load_model_stream_config(generated)

    assert config.transport.mode == ("off" if mode == "live" else mode)
    assert config.transport.scenario_id == "reasoning-tool"
    assert config.transport.artifact_root == (
        output_root / "artifacts" / "model-stream"
    ).resolve()
    assert generated.parent / "model_stream_schema.jsonc" == generated.parent / (
        json.loads(generated.read_text(encoding="utf-8"))["$schema"]
    )


@pytest.mark.parametrize("mode", ["off", "record", "unexpected"])
def test_source_config_cannot_authorize_transport(tmp_path: Path, mode: str) -> None:
    source = tmp_path / "model_stream.jsonc"
    config = json.loads(CONFIG_PATH.read_text())
    config["model_stream"]["transport"]["mode"] = mode
    source.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="--upstream"):
        prepare_e2e_model_stream_config(source, runtime_root=tmp_path, artifacts_dir=tmp_path)


def test_model_stream_config_and_recordings_remain_owned_by_their_node(tmp_path: Path) -> None:
    generated = []
    for name in ("first", "second"):
        runtime = tmp_path / "runtime" / name
        artifacts = tmp_path / "artifacts" / name
        generated.append(prepare_e2e_model_stream_config(
            CONFIG_PATH, runtime_root=runtime, artifacts_dir=artifacts,
            exact_fixture_root=runtime / "fixture",
        ))
    first = load_model_stream_config(generated[0])
    second = load_model_stream_config(generated[1])

    assert generated[0] != generated[1]
    assert first.transport.fixture_root != second.transport.fixture_root
    assert first.transport.artifact_root == (tmp_path / "artifacts/first/model-stream").resolve()
    assert second.transport.artifact_root == (tmp_path / "artifacts/second/model-stream").resolve()


@pytest.mark.parametrize("mode", ["live", "record", "replay"])
async def test_default_model_selection(
    mode: UpstreamMode, request: pytest.FixtureRequest, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按上游模式选择模板，凭据装配不得改写模型方案。"""
    root = Path.cwd() / "configs"
    selection = UpstreamSelection(mode, frozenset({"model"}), _sources={"HYF_NEW_API_KEY": "synthetic-key"})
    path = Path(e2e_fixtures.e2e_workspace_config_path.__wrapped__(str(tmp_path), e2e_fixtures.e2e_config_path.__wrapped__(selection)))
    original = path.read_bytes()
    environment = e2e_fixtures.e2e_model_environment.__wrapped__(request, selection, str(path), None)
    assert path.read_bytes() == original
    if mode == "replay":
        assert not environment
        assert b"HYF_NEW_API_KEY" not in original
        assert b"https://provider.invalid/v1" in original
        return

    assert environment == {"HYF_NEW_API_KEY": "synthetic-key"}
    assert b"synthetic-key" not in path.read_bytes()
    monkeypatch.setenv("HYF_NEW_API_KEY", environment["HYF_NEW_API_KEY"])
    service = ConfigService(config_dir=root, config_path=path, workspace_root=tmp_path)
    try:
        model, = service.get_agent_runtime_config("default")["models"]
        assert model["provider_id"] == "hyf_newapi"
        model = await service.resolve_llm_model(ModelReferenceDTO(
            provider_id=model["provider_id"], model_id=model["model_id"],
        ))
        assert model["api_key"] == "synthetic-key"
        assert model["model"] == "deepseek-flash"
        assert model["endpoint"] == "https://newapi.hyf2333.top/v1"
        assert model["api_mode"]["protocol"] == "chat_completions"
        async with aclosing(agent_fixtures.live_newapi_config.__wrapped__(request, selection)) as configs:
            resolve = await anext(configs)
            direct, _ = await resolve("default")
            for key in ("provider_id", "model", "endpoint", "api_key"):
                assert direct[key] == model[key]
            luna, _ = await resolve("backup-3")
            assert luna["model"] == "gpt-6-luna"
            assert luna["api_mode"]["protocol"] == "responses"
            assert luna["endpoint"] == model["endpoint"]
            assert luna["api_key"] == model["api_key"]
    finally:
        await service.close()
