from pathlib import Path

from tests.support.custom_tool_test_workspace import (
    custom_tool_workspace_template_copy_paths,
)


def test_template_copy_omits_generated_fixture_tree(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("workspace rules", encoding="utf-8")
    (tmp_path / "rollout-fixture.json").write_text("{}", encoding="utf-8")
    (tmp_path / "fixture").mkdir()
    (tmp_path / "fixture" / "0001.json").write_text("stale fixture", encoding="utf-8")
    (tmp_path / ".bkyd").mkdir()
    (tmp_path / ".bkyd" / "AGENTS.md").write_text("backyard rules", encoding="utf-8")
    (tmp_path / ".bkyd" / "skills").mkdir()

    assert custom_tool_workspace_template_copy_paths(tmp_path) == (
        ".bkyd/AGENTS.md",
        ".bkyd/skills",
        "AGENTS.md",
        "rollout-fixture.json",
    )
