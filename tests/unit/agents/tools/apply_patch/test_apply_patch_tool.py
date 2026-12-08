from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agents.tools.apply_patch import (
    create_apply_patch_tool,
)
from app.core.model_delta_context import (
    AgentRunLifecycleCallbackHandler,
    model_tool_invocation_scope,
)
from app.core.path_utils import get_workspace_root
from app.core.resource_uri import parse_resource_uri
from app.core.workspace_identity import load_or_create_workspace_id
from app.schemas.internal_v2.text_mutation import PatchText
from app.services.infrastructure.workspace_files import text_mutation, text_publication
from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)
from app.services.infrastructure.workspace_files.text_patch.models import (
    DiffError,
    Fuzz,
    InvalidContextError,
)
from app.services.infrastructure.workspace_files.text_patch.parser import (
    identify_files_affected,
)


def _apply(patch: str, *, explanation: str = "单元测试补丁") -> dict[str, object]:
    root = get_workspace_root().resolve()
    owner = WorkspaceTextMutationOwner(paths=WorkspaceFilePaths(
        workspace=root, workspace_id=load_or_create_workspace_id(root), bindings=None))
    return owner.execute(PatchText(input=patch, explanation=explanation, target="."))


def test_apply_patch_schema_matches_vscode_required_parameters(text_mutations_factory, empty_workspace_scope) -> None:
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))
    schema = tool.args_schema.model_json_schema()

    assert schema["required"] == ["input", "explanation"]
    assert "src/main.py" in tool.description
    assert "/absolute/path" not in tool.description
    with pytest.raises(ValidationError):
        tool.invoke({"input": "*** Begin Patch\n*** End Patch"})


@pytest.mark.parametrize("input_form", ["absolute", "windows_drive", "windows_unc", "traversal", "uri", "root", "empty", "nul"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
async def test_patch_filename_failure_does_not_echo_native_path(
    text_mutations_factory, empty_workspace_scope, input_form: str, asynchronous: bool,
) -> None:
    root = empty_workspace_scope[1]
    filename = {
        "absolute": str(root / "patch-path-marker.txt"),
        "windows_drive": r"C:\Users\patch-path-marker\private.txt",
        "windows_unc": r"\\private-host\patch-path-marker\private.txt",
        "traversal": "../patch-path-marker/private.txt",
        "uri": "boxteam://workspace/patch-path-marker/files/root/private.txt",
        "root": ".",
        "empty": "",
        "nul": "patch-path-marker\x00.txt",
    }[input_form]
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(root))
    journal_root = root / ".boxteam/cache/text_mutations"
    journals = set(journal_root.glob("*.json"))
    outside = root.parent / "patch-path-marker/private.txt"
    assert not outside.exists()
    arguments = {
        "input": f"*** Begin Patch\n*** Add File: first.txt\n+first\n*** Add File: {filename}\n+blocked\n*** End Patch",
        "explanation": "验证整批路径预检失败", "target": str(root),
    }
    wire = await tool.ainvoke(arguments) if asynchronous else tool.invoke(arguments)
    result = json.loads(wire)
    assert result["status"] == "error" and result["effect"] == "not_executed"
    assert result["code"] == "invalid_patch" and result["error_type"] == "DiffError"
    assert result["retryable"] is False and result["owner"] == "resource_file_operations"
    assert "文件" in result["error"] and "路径" in result["error"]
    assert "patch-path-marker" not in wire and str(root) not in wire
    assert result.get("files", []) == []
    assert not (root / "first.txt").exists() and not (root / "patch-path-marker.txt").exists()
    assert not outside.exists()
    assert set(journal_root.glob("*.json")) == journals


@pytest.fixture
async def patch_lifecycle():
    loop = asyncio.get_running_loop()
    starts = []

    class Sink:
        async def wait_tool_start(self, model_call_id, tool_call_id, callback_run_id):
            starts.append((asyncio.get_running_loop(), model_call_id, tool_call_id, callback_run_id))

        def reject_tool_start(self, callback_run_id, error):
            raise AssertionError(f"工具身份交接失败: {callback_run_id}") from error

    return loop, starts, AgentRunLifecycleCallbackHandler(Sink())


async def test_async_patch_lifecycle_stays_on_owning_loop(text_mutations_factory, empty_workspace_scope, patch_lifecycle):
    loop, starts, callback = patch_lifecycle
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))
    with model_tool_invocation_scope("model_patch", "call_patch"):
        result = await tool.ainvoke({"type": "tool_call", "id": "call_patch", "name": "apply_patch", "args": {
            "input": "*** Begin Patch\n*** Add File: async.txt\n+async\n*** End Patch",
            "explanation": "异步条件发布",
        }}, config={"callbacks": [callback]})
    assert json.loads(result.content)["effect"] == "completed"
    actual_loop, model_call_id, tool_call_id, run_id = starts[0]
    assert actual_loop is loop and model_call_id == "model_patch" and tool_call_id == "call_patch"
    assert len(starts) == 1 and run_id
    assert (empty_workspace_scope[1] / "async.txt").read_bytes() == b"async"


@pytest.mark.parametrize("blocked", ["ancestor", "existing_parent_file"])
def test_invalid_parent_is_rejected_before_any_publication(empty_workspace_scope, blocked):
    root = empty_workspace_scope[1]
    if blocked == "existing_parent_file":
        (root / "parent").write_bytes(b"existing parent")
        patch = "*** Begin Patch\n*** Add File: first.txt\n+first\n*** Add File: parent/child.txt\n+child\n*** End Patch"
    else:
        patch = "*** Begin Patch\n*** Add File: parent\n+parent\n*** Add File: parent/child.txt\n+child\n*** End Patch"
    with pytest.raises(DiffError, match="父路径|祖先"):
        _apply(patch)
    assert not (root / "first.txt").exists()
    assert not (root / "parent/child.txt").exists()
    assert ((root / "parent").read_bytes() == b"existing parent") if blocked == "existing_parent_file" else not (root / "parent").exists()


def test_apply_patch_add_update_delete_and_records_paths(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    (workspace_root / "src").mkdir()

    result = _apply(
        """*** Begin Patch
*** Add File: src/demo.txt
+one
+old
+three
*** End Patch"""
    )
    assert result["status"] == "success"
    assert (workspace_root / "src" / "demo.txt").read_text(encoding="utf-8") == "one\nold\nthree"

    update_patch = """*** Begin Patch
*** Update File: src/demo.txt
@@
 one
-old
+new
 three
*** End Patch"""
    assert identify_files_affected(update_patch) == ["src/demo.txt"]
    _apply(update_patch)
    assert (workspace_root / "src" / "demo.txt").read_text(encoding="utf-8") == "one\nnew\nthree"

    _apply("""*** Begin Patch
*** Delete File: src/demo.txt
*** End Patch""")
    assert not (workspace_root / "src" / "demo.txt").exists()


def test_apply_patch_uses_multiple_hints_to_target_repeated_code(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "service.py"
    target.write_text(
        """class First:
    def run(self):
        return "same"

class Second:
    def run(self):
        return "same"
""",
        encoding="utf-8",
    )

    _apply(
        """*** Begin Patch
*** Update File: service.py
@@ class Second:
@@     def run(self):
-        return "same"
+        return "changed"
*** End Patch"""
    )

    assert target.read_text(encoding="utf-8") == (
        "class First:\n    def run(self):\n        return \"same\"\n\n"
        "class Second:\n    def run(self):\n        return \"changed\"\n"
    )


def test_apply_patch_matches_unicode_punctuation_and_trailing_whitespace(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "copy.txt"
    target.write_text("title — old   \nnext\nsecond — old   \nlast\n", encoding="utf-8")

    result = _apply(
        """*** Begin Patch
*** Update File: copy.txt
@@
-title - old
+title - new
 next
@@
-second - old
+second - new
 last
*** End Patch"""
    )

    assert int(result["fuzz"]) & int(Fuzz.IGNORED_TRAILING_WHITESPACE)
    assert target.read_text(encoding="utf-8") == "title - new\nnext\nsecond - new\nlast\n"


@pytest.mark.parametrize("first, second, accepted", [
    ("first", "seconx", True), ("first", "secon", True), ("first", "seconds", True),
    ("fxrst", "seconx", False),
])
def test_apply_patch_uses_edit_distance_for_conservative_context_match(
    empty_workspace_scope: tuple[str, Path], first: str, second: str, accepted: bool,
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "fuzzy.txt"
    target.write_text("first\nsecond\nthird\n", encoding="utf-8")

    patch = f"""*** Begin Patch
*** Update File: fuzzy.txt
@@
 {first}
-{second}
+changed
 third
*** End Patch"""
    if not accepted:
        with pytest.raises(InvalidContextError):
            _apply(patch)
        assert target.read_text(encoding="utf-8") == "first\nsecond\nthird\n"
        return
    result = _apply(patch)

    assert int(result["fuzz"]) & int(Fuzz.EDIT_DISTANCE_MATCH)
    assert target.read_text(encoding="utf-8") == "first\nchanged\nthird\n"


def test_apply_patch_normalizes_explicit_tab_prefixes(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "tabs.py"
    target.write_text("def value():\n\treturn 1\n", encoding="utf-8")

    result = _apply(
        """*** Begin Patch
*** Update File: tabs.py
@@
 def value():
-\\treturn 1
+\\treturn 2
*** End Patch"""
    )

    assert int(result["fuzz"]) & int(Fuzz.NORMALIZED_EXPLICIT_TAB)
    assert target.read_text(encoding="utf-8") == "def value():\n\treturn 2\n"


def test_apply_patch_end_of_file_prefers_last_matching_context(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "values.txt"
    target.write_text("item\nitem", encoding="utf-8")

    _apply(
        """*** Begin Patch
*** Update File: values.txt
@@
-item
+last
*** End of File
*** End Patch"""
    )

    assert target.read_text(encoding="utf-8") == "item\nlast"


def test_apply_patch_multi_file_move_overwrites_target(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    (workspace_root / "old.txt").write_text("old\n", encoding="utf-8")
    (workspace_root / "target.txt").write_text("replace me\n", encoding="utf-8")
    (workspace_root / "delete.txt").write_text("delete\n", encoding="utf-8")

    result = _apply(
        """*** Begin Patch
*** Update File: old.txt
*** Move to: target.txt
@@
-old
+moved
*** Delete File: delete.txt
*** Add File: created.txt
+created
*** End Patch"""
    )

    assert not (workspace_root / "old.txt").exists()
    assert not (workspace_root / "delete.txt").exists()
    assert (workspace_root / "target.txt").read_text(encoding="utf-8") == "moved\n"
    assert (workspace_root / "created.txt").read_text(encoding="utf-8") == "created"
    assert [(parse_resource_uri(item["path"]).tail_segments[-1], item["operation"]) for item in result["files"]] == [
        ("target.txt", "move"), ("old.txt", "move"), ("delete.txt", "delete"), ("created.txt", "add"),
    ]
    assert all(item["state"] == "published" for item in result["files"])


def test_apply_patch_invalid_later_file_leaves_all_files_unchanged(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    first = workspace_root / "first.txt"
    second = workspace_root / "second.txt"
    first.write_text("first\n", encoding="utf-8")
    second.write_text("second\n", encoding="utf-8")

    with pytest.raises(InvalidContextError):
        _apply(
            """*** Begin Patch
*** Update File: first.txt
@@
-first
+changed
*** Update File: second.txt
@@
-missing
+changed
*** End Patch"""
        )

    assert first.read_text(encoding="utf-8") == "first\n"
    assert second.read_text(encoding="utf-8") == "second\n"


def test_apply_patch_stops_after_partial_publication_without_rollback(empty_workspace_scope, monkeypatch) -> None:
    root = empty_workspace_scope[1]
    original = text_publication.rename_entry_exclusive
    calls = []

    def fail_second(source, target):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("simulated publish failure")
        original(source, target)

    monkeypatch.setattr(text_publication, "rename_entry_exclusive", fail_second)
    result = _apply("""*** Begin Patch
*** Add File: first-created.txt
+first
*** Add File: second-created.txt
+second
*** Add File: not-attempted.txt
+third
*** End Patch""")
    assert result["status"] == "error" and result["effect"] == "partial"
    assert [item["state"] for item in result["files"]] == ["published", "not_published", "not_attempted"]
    assert (root / "first-created.txt").read_bytes() == b"first"
    assert not (root / "second-created.txt").exists() and not (root / "not-attempted.txt").exists()
    assert len(calls) == 2 and result["retryable"] is False


def test_apply_patch_accepts_missing_end_marker_like_vscode(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "value.txt"
    target.write_text("before\n", encoding="utf-8")

    _apply("""*** Begin Patch
*** Update File: value.txt
@@
-before
+after""")

    assert target.read_text(encoding="utf-8") == "after\n"


def test_apply_patch_rejects_duplicate_paths_and_escapes_workspace(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    (workspace_root / "same.txt").write_text("same\n", encoding="utf-8")

    with pytest.raises(DiffError, match="Duplicate Path"):
        _apply(
            """*** Begin Patch
*** Update File: same.txt
@@
-same
+one
*** Update File: same.txt
@@
-same
+two
*** End Patch"""
        )

    with pytest.raises(ValueError, match="相对路径无效"):
        _apply(
            """*** Begin Patch
*** Add File: ../outside.txt
+content
*** End Patch"""
        )

    outside_file = (workspace_root.parent / "outside.txt").resolve()
    with pytest.raises(ValueError, match="补丁内文件名必须相对固定根"):
        _apply(
            f"""*** Begin Patch
*** Add File: {outside_file}
+content
*** End Patch"""
        )
    assert not outside_file.exists()


def test_apply_patch_rejects_absolute_internal_filename_even_inside_workspace(
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    absolute_inside = (workspace_root / "src" / "abs.txt").resolve()

    with pytest.raises(ValueError, match="补丁内文件名必须相对固定根"):
        _apply(
            f"""*** Begin Patch
*** Add File: {absolute_inside}
+content
*** End Patch"""
        )
    assert not absolute_inside.exists()


def test_apply_patch_tool_returns_json_result(text_mutations_factory,
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))

    result_text = tool.invoke(
        {
            "input": """*** Begin Patch
*** Add File: tool.txt
+created by tool
*** End Patch""",
            "explanation": "工具调用 smoke",
        }
    )

    result = json.loads(result_text)
    assert result["status"] == "success"
    journal_id = result["journal_id"]
    assert isinstance(journal_id, str)
    assert journal_id.startswith("text_")
    assert (workspace_root / ".boxteam" / "cache" / "text_mutations" / f"{journal_id}.json").is_file()
    published, = result["files"]
    assert published == {
        "path": result["target"] + "/tool.txt", "operation": "add", "state": "published",
        "intended_version": "sha256:" + sha256(b"created by tool").hexdigest(),
        "exists": True, "content_hash": "sha256:" + sha256(b"created by tool").hexdigest(),
    }
    assert (workspace_root / "tool.txt").read_text(encoding="utf-8") == "created by tool"
    assert result["effect"] == "completed"
    journal = json.loads((workspace_root / ".boxteam/cache/text_mutations" / f"{journal_id}.json").read_text())
    assert journal["files"] == result["files"]


def test_apply_patch_tool_rejects_success_when_write_does_not_change_bytes(text_mutations_factory,
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    (workspace_root / "same.txt").write_text("same\n", encoding="utf-8")
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))

    result_text = tool.invoke(
        {
            "input": """*** Begin Patch
*** Update File: same.txt
@@
-same
+same
*** End Patch""",
            "explanation": "不应报告无变化补丁成功",
        }
    )

    result = json.loads(result_text)
    assert result["status"] == "error"
    assert "字节未发生变化" in result["error"]
    assert (workspace_root / "same.txt").read_text(encoding="utf-8") == "same\n"


def test_apply_patch_tool_rejects_success_when_written_bytes_are_not_expected(text_mutations_factory,
    empty_workspace_scope: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = empty_workspace_scope[1]
    target = workspace_root / "target.txt"
    target.write_text("before\n", encoding="utf-8")

    real_replace = text_publication.os.replace

    def write_wrong_content(source, destination):
        real_replace(source, destination)
        target.write_bytes(b"wrong\n")

    monkeypatch.setattr(text_publication.os, "replace", write_wrong_content)
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))

    result = json.loads(
        tool.invoke(
            {
                "input": """*** Begin Patch
*** Update File: target.txt
@@
-before
+after
*** End Patch""",
                "explanation": "拒绝错位写入结果",
            }
        )
    )

    assert result["status"] == "error"
    assert "实际效果未知" in result["error"]
    assert result["effect"] == "unknown"
    assert result["files"][0]["state"] == "unknown"
    assert target.read_text(encoding="utf-8") == "wrong\n"
    journal_root = workspace_root / ".boxteam" / "cache" / "text_mutations"
    assert len(list(journal_root.glob("*.json"))) == 1


def test_apply_patch_uses_explicit_workspace_for_write_and_journal(text_mutations_factory,
    empty_workspace_scope: tuple[str, Path],
) -> None:
    context_root = empty_workspace_scope[1]
    explicit_root = context_root / "explicit"
    explicit_root.mkdir()
    load_or_create_workspace_id(explicit_root)
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(explicit_root))

    result = json.loads(
        tool.invoke(
            {
                "input": """*** Begin Patch
*** Add File: explicit-root-target.txt
+written to explicit workspace
*** End Patch""",
                "explanation": "验证显式工作区路径",
            }
        )
    )

    assert result["status"] == "success"
    assert (explicit_root / "explicit-root-target.txt").read_text(encoding="utf-8") == (
        "written to explicit workspace"
    )
    assert not (context_root / "explicit-root-target.txt").exists()
    explicit_journal = (
        explicit_root
        / ".boxteam"
        / "cache"
        / "text_mutations"
        / f"{result['journal_id']}.json"
    )
    context_journal = (
        context_root
        / ".boxteam"
        / "cache"
        / "text_mutations"
        / f"{result['journal_id']}.json"
    )
    assert explicit_journal.is_file()
    assert not context_journal.exists()


def test_apply_patch_tool_rejects_automatic_retry_for_invalid_patch(text_mutations_factory,
    empty_workspace_scope: tuple[str, Path],
) -> None:
    workspace_root = empty_workspace_scope[1]
    (workspace_root / "same.txt").write_text("same\n", encoding="utf-8")
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(empty_workspace_scope[1]))

    result_text = tool.invoke(
        {
            "input": """*** Begin Patch
*** Update File: same.txt
@@
-same
+one
*** Update File: same.txt
@@
-same
+two
*** End Patch""",
            "explanation": "重复路径重试 smoke",
        }
    )

    result = json.loads(result_text)
    assert result["status"] == "error"
    assert result["error_type"] == "DiffError"
    assert result["retryable"] is False
    assert "Duplicate Path" in result["error"]
    assert (workspace_root / "same.txt").read_text(encoding="utf-8") == "same\n"


@pytest.mark.parametrize("operation", ["delete", "move"])
def test_patch_uses_current_source_content(empty_workspace_scope, operation):
    root = empty_workspace_scope[1]
    source = root / "source.txt"
    source.write_bytes(b"old\n")
    declaration = "*** Delete File: source.txt" if operation == "delete" else "*** Update File: source.txt\n*** Move to: destination.txt\n@@\n-old\n+new"
    patch = "*** Begin Patch\n*** Add File: untouched.txt\n+created\n" + declaration + "\n*** End Patch"
    source.write_bytes(b"old\nexternal change elsewhere\n")
    result = _apply(patch)
    assert result["status"] == "success"
    assert not source.exists() and (root / "untouched.txt").read_text() == "created"
    if operation == "move":
        assert (root / "destination.txt").read_text() == "new\nexternal change elsewhere\n"


def test_move_matches_current_source_without_destination_version(empty_workspace_scope):
    root = empty_workspace_scope[1]
    (root / "source.txt").write_bytes(b"old\n")
    (root / "destination.txt").write_bytes(b"previous destination\n")
    result = _apply("*** Begin Patch\n*** Update File: source.txt\n*** Move to: destination.txt\n@@\n-old\n+new\n*** End Patch")
    assert result["status"] == "success"
    assert not (root / "source.txt").exists()
    assert (root / "destination.txt").read_bytes() == b"new\n"


def test_move_source_delete_failure_preserves_published_destination(empty_workspace_scope, monkeypatch):
    root = empty_workspace_scope[1]
    source = root / "source.txt"
    source.write_bytes(b"old\n")
    original = Path.unlink

    def reject_source_delete(path, *args, **kwargs):
        if path == source:
            raise PermissionError("source delete refused")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", reject_source_delete)
    result = _apply("*** Begin Patch\n*** Update File: source.txt\n*** Move to: destination.txt\n@@\n-old\n+new\n*** Add File: untouched.txt\n+later\n*** End Patch")
    assert result["status"] == "error" and result["effect"] == "partial"
    assert [item["state"] for item in result["files"]] == ["published", "not_published", "not_attempted"]
    assert source.read_bytes() == b"old\n" and (root / "destination.txt").read_bytes() == b"new\n"
    assert not (root / "untouched.txt").exists()


def test_expected_absent_race_uses_exclusive_publish_without_overwrite(empty_workspace_scope, monkeypatch):
    root = empty_workspace_scope[1]
    original = text_publication.rename_entry_exclusive

    def race(source, destination):
        destination.write_bytes(b"external creator\n")
        original(source, destination)

    monkeypatch.setattr(text_publication, "rename_entry_exclusive", race)
    result = _apply("*** Begin Patch\n*** Add File: race.txt\n+draft\n*** End Patch")
    assert result["status"] == "error" and result["effect"] == "unknown"
    assert result["files"][0]["state"] == "unknown" and result["retryable"] is False
    assert (root / "race.txt").read_bytes() == b"external creator\n"
    assert not list(root.glob(".race.txt.*.tmp"))


def test_exclusive_create_race_with_identical_bytes_does_not_claim_publication(empty_workspace_scope, monkeypatch):
    original = text_publication.rename_entry_exclusive

    def race(source, destination):
        destination.write_bytes(b"draft")
        original(source, destination)

    monkeypatch.setattr(text_publication, "rename_entry_exclusive", race)
    result = _apply("*** Begin Patch\n*** Add File: race.txt\n+draft\n*** End Patch")
    assert result["status"] == "error" and result["effect"] == "unknown"
    assert result["files"][0]["state"] == "unknown"
    assert (empty_workspace_scope[1] / "race.txt").read_bytes() == b"draft"


@pytest.mark.parametrize("after_verification", [False, True])
def test_external_restore_after_publication_is_unknown_not_unexecuted(empty_workspace_scope, monkeypatch, after_verification):
    target = empty_workspace_scope[1] / "restored.txt"
    target.write_bytes(b"old\n")
    if after_verification:
        publish = text_mutation.publish_file_content

        def restore(path, *args, **kwargs):
            result = publish(path, *args, **kwargs)
            path.write_bytes(b"old\n")
            return result

        monkeypatch.setattr(text_mutation, "publish_file_content", restore)
    else:
        replace = text_publication.os.replace

        def restore(source, destination):
            replace(source, destination)
            destination.write_bytes(b"old\n")

        monkeypatch.setattr(text_publication.os, "replace", restore)
    result = _apply("*** Begin Patch\n*** Update File: restored.txt\n@@\n-old\n+new\n*** End Patch")
    assert result["status"] == "error" and result["effect"] == "unknown"
    assert result["files"][0]["state"] == "unknown"
    assert target.read_bytes() == b"old\n" and result["retryable"] is False


@pytest.mark.parametrize("input_form", ["relative", "absolute", "uri"])
def test_patch_root_inputs_share_owner_and_preserve_raw_crlf(text_mutations_factory, empty_workspace_scope, input_form):
    root = empty_workspace_scope[1]
    directory = root / "nested"
    directory.mkdir()
    target = directory / "file.txt"
    target.write_bytes(b"\xef\xbb\xbfalpha\r\nbeta\r\n")
    from app.core.resource_uri import resource_display_uri
    uri = resource_display_uri(scope="workspace", scope_id=load_or_create_workspace_id(root), kind="files", tail_segments=("root", "nested"))
    address = {"relative": "nested", "absolute": str(directory), "uri": uri}[input_form]
    patch = "*** Begin Patch\n*** Update File: file.txt\n@@\n-beta\n+gamma\n*** End Patch"
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(root))
    result = json.loads(tool.invoke({"input": patch, "explanation": "按当前文本更新", "target": address}))
    assert result["status"] == "success" and result["target"] == uri
    expected = b"\xef\xbb\xbfalpha\r\ngamma\r\n"
    assert target.read_bytes() == expected
    assert str(root) not in json.dumps(result)


def test_patch_context_mismatch_rejects_entire_batch(empty_workspace_scope):
    root = empty_workspace_scope[1]
    source = root / "source.txt"
    source.write_bytes(b"external replacement\n")
    with pytest.raises(DiffError):
        _apply("*** Begin Patch\n*** Add File: first.txt\n+created\n*** Update File: source.txt\n@@\n-old\n+new\n*** End Patch")
    assert source.read_bytes() == b"external replacement\n"
    assert not (root / "first.txt").exists()


def test_lock_release_failure_does_not_erase_confirmed_publication(empty_workspace_scope, monkeypatch):
    from contextlib import contextmanager

    original = text_mutation.workspace_file_mutation_lock

    @contextmanager
    def failed_release(root):
        with original(root):
            yield
        raise OSError("lock release failed after publication")

    monkeypatch.setattr(text_mutation, "workspace_file_mutation_lock", failed_release)
    result = _apply("*** Begin Patch\n*** Add File: confirmed.txt\n+published\n*** End Patch")
    assert result["status"] == "error" and result["effect"] == "completed"
    assert result["files"][0]["state"] == "published"
    assert "lock release failed" in result["lock_release_error"]
    assert (empty_workspace_scope[1] / "confirmed.txt").read_bytes() == b"published"


@pytest.mark.parametrize("target", [".boxteam", "boxteam://workspace/bad/resources/files/root", "boxteam://workspace/019d1b4a-1111-7000-8000-000000000001/resources/skills/demo"])
def test_patch_invalid_or_private_root_fails_before_publication(text_mutations_factory, empty_workspace_scope, target):
    root = empty_workspace_scope[1]
    tool = create_apply_patch_tool(text_mutations=text_mutations_factory(root))
    result = json.loads(tool.invoke({"input": "*** Begin Patch\n*** Add File: forbidden.txt\n+private\n*** End Patch", "explanation": "边界拒绝",
                                    "target": target}))
    assert result["status"] == "error" and result["effect"] == "not_executed"
    assert not (root / "forbidden.txt").exists() and not (root / ".boxteam/forbidden.txt").exists()
    if target.startswith("boxteam:"):
        assert result["owner"] in {"resource_uri_grammar", "resource_uri_resolver"}
