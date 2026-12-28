"""长期 fixture 导出只能由本次明确选择真实上游，拒绝时不触碰工作区。"""

import sys
from pathlib import Path

import pytest

from scripts import generate_real_model_rollout_fixture as generator


@pytest.mark.parametrize("arguments", [
    [], ["--upstream=replay"], ["--upstream=record"], ["--up=live"],
    ["--upstream=live", "--upstream=live"],
])
def test_export_rejects_implicit_or_ambiguous_selection(monkeypatch, tmp_path, arguments):
    monkeypatch.setenv("HYF_NEW_API_KEY", "fixture")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--upstream=live")
    monkeypatch.setattr(sys, "argv", ["generator", "--workspace", str(tmp_path), *arguments])
    monkeypatch.setattr(generator, "generate", lambda *a, **kw: pytest.fail("未授权生成"))
    monkeypatch.setattr(generator, "_restore_generation_backup", lambda *_: pytest.fail("未授权恢复"))
    with pytest.raises(SystemExit) as error:
        generator.main()
    assert error.value.code == 2


def test_export_requires_explicit_live_command(monkeypatch, tmp_path: Path):
    selected = []
    monkeypatch.setattr(sys, "argv", ["generator", "--workspace", str(tmp_path), "--upstream=live"])
    monkeypatch.setattr(generator, "generate", lambda workspace, **_: selected.append(workspace))
    generator.main()
    assert selected == [tmp_path.resolve()]


def test_history_plan_uses_only_newapi_and_preserves_workspace(tmp_path: Path, monkeypatch):
    config = tmp_path / ".bkyd/workspace.jsonc"
    config.parent.mkdir()
    config.write_text("目标工作区的模型配置不应被读取或覆盖", encoding="utf-8")
    monkeypatch.setenv("HYF_NEW_API_KEY", "synthetic-key")
    with generator._model_config(tmp_path, explicit_models=False) as service:
        service.validate_workspace_config()
        plan = service.get_agent_runtime_config("default", model_plan_id="history")
        assert [(model["provider_id"], model["model_id"]) for model in plan["models"]] == [
            ("hyf_newapi", "deepseek-flash"), ("hyf_newapi", "gpt-6-luna"),
        ]
    assert list(config.parent.iterdir()) == [config]
    assert config.read_text(encoding="utf-8") == "目标工作区的模型配置不应被读取或覆盖"
