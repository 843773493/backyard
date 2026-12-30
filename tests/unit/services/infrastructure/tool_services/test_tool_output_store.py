"""工具结果 owner 失败时保留 URI、错误类别和原件。"""

from __future__ import annotations

import errno
import json
import os
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langchain_core.messages import ToolMessage

from app.services.infrastructure.rollout_context.operations.history_schedule import (
    HISTORY_PRUNE_BATCH,
    OutputPublication,
    RolloutHistorySchedule,
)
from app.services.infrastructure.tool_output_store import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_OUTPUT_LINES,
    ToolOutputStore,
    extract_tool_output_reference,
    read_program_calls,
    store_program_calls,
)


@dataclass(frozen=True)
class StoredOutput:
    store: ToolOutputStore
    session_id: str
    directory: Path
    path: Path
    uri: str
    content: str

    def limit_message(self, content: str) -> ToolMessage:
        return self.store.limit_message(
            session_id=self.session_id, tool_name="large", tool_call_id="call-large",
            message=ToolMessage(content=content, tool_call_id="call-large"),
        )


@pytest.fixture
def stored_output(tmp_path: Path, session_bundle_factory: Callable[[Path, str], Path]) -> StoredOutput:
    session_id = "ses_019bd0aa8bb2784aaadbe51563ee17f0"
    directory = session_bundle_factory(tmp_path / ".bkyd/sessions", session_id)
    store = ToolOutputStore(workspace_root=tmp_path, max_lines=8, max_bytes=1024)
    content = "原始输出\r\n" * 1000
    result = store.limit_message(
        session_id=session_id, tool_name="large", tool_call_id="call-large",
        message=ToolMessage(content=content, tool_call_id="call-large"),
    )
    reference = extract_tool_output_reference(result)
    assert reference is not None
    uri = str(reference["path"])
    return StoredOutput(store, session_id, directory, directory / "tool-results" / uri.rsplit("/", 1)[1], uri, content)


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r", "\x85", "\u2028", "\u2029"])
def test_line_limit_and_reference_count_use_resource_reader_line_boundaries(
    stored_output: StoredOutput, separator: str,
) -> None:
    content = separator.join(f"line-{index}" for index in range(12))
    message = stored_output.store.limit_message(
        session_id=stored_output.session_id, tool_name="lines", tool_call_id="call-lines",
        message=ToolMessage(content=content, tool_call_id="call-lines"),
    )
    reference = extract_tool_output_reference(message)
    assert reference is not None
    assert reference["line_count"] == len(content.splitlines()) == 12
    assert stored_output.store.read(stored_output.session_id, str(reference["read_path"]), 1024).data == content.encode()


@pytest.mark.parametrize("concurrent", [False, True])
def test_conflicting_result_reports_uri_and_keeps_exact_winner(
    stored_output: StoredOutput, concurrent: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = stored_output.path.read_bytes()
    if concurrent:
        stored_output.path.unlink()

        def publish_winner(_source: Path, target: Path) -> None:
            target.write_bytes(original)
            raise FileExistsError(errno.EEXIST, "exists", str(target))

        monkeypatch.setattr(os, "link", publish_winner)
    with pytest.raises(RuntimeError) as caught:
        stored_output.limit_message("另一份输出\r\n" * 1000)
    assert stored_output.uri in str(caught.value)
    assert str(stored_output.directory) not in str(caught.value)
    assert stored_output.path.read_bytes() == original
    assert not list(stored_output.path.parent.glob(".*.tmp"))
    assert stored_output.store.read(stored_output.session_id, stored_output.uri, len(original)).data == original


@pytest.mark.parametrize("operation", ["read", "write"])
def test_io_failure_keeps_error_type_errno_and_cause_without_storage_location(
    stored_output: StoredOutput, operation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = stored_output.path.read_bytes()
    native_open = Path.open

    def denied(candidate: Path, *args, **kwargs):
        if candidate == stored_output.path:
            raise PermissionError(errno.EACCES, "denied", str(candidate))
        return native_open(candidate, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(Path, "open", denied)
        with pytest.raises(PermissionError) as caught:
            if operation == "read":
                stored_output.store.read(stored_output.session_id, stored_output.uri, len(original))
            else:
                stored_output.limit_message(stored_output.content)
    assert caught.value.errno == errno.EACCES
    assert isinstance(caught.value.__cause__, PermissionError)
    assert operation in str(caught.value) and stored_output.uri in str(caught.value)
    assert str(stored_output.directory) not in str(caught.value)
    assert stored_output.path.read_bytes() == original


def test_missing_output_reports_the_same_uri_without_recreating_data(stored_output: StoredOutput) -> None:
    stored_output.path.unlink()
    with pytest.raises(FileNotFoundError) as caught:
        stored_output.store.read(stored_output.session_id, stored_output.uri, 1024)
    assert caught.value.errno == errno.ENOENT
    assert stored_output.uri in str(caught.value)
    assert str(stored_output.directory) not in str(caught.value)
    assert not stored_output.path.exists()


def test_program_detail_byte_and_line_limits_are_independent(tmp_path):
    entry = {"sequence": 0, "status": "success", "result": ""}
    overhead = len(json.dumps([entry], separators=(",", ":")).encode())
    entry["result"] = "中" + "x" * (DEFAULT_MAX_OUTPUT_BYTES - overhead - 3)
    assert store_program_calls(tmp_path, "inline", [entry])["items"] == [entry]
    entry["result"] += "x"
    ref = store_program_calls(tmp_path, "outside", [entry])
    assert ref["byte_count"] == DEFAULT_MAX_OUTPUT_BYTES + 1 and "items" not in ref
    assert read_program_calls(tmp_path, ref) == [entry]
    assert store_program_calls(tmp_path, "outside", [entry]) == ref
    assert len(list((tmp_path / "program-details").iterdir())) == 1
    entry["result"] += "y"
    with pytest.raises(RuntimeError, match="发生变化"):
        store_program_calls(tmp_path, "outside", [entry])
    other = store_program_calls(tmp_path, "different-attempt", [entry])
    assert other["key"] != ref["key"]
    data = tmp_path / "program-details" / ref["key"]
    data.write_bytes(b"x" * ref["byte_count"])
    with pytest.raises(ValueError, match="变化"):
        read_program_calls(tmp_path, ref)
    entry["result"] = "\u2028" * (DEFAULT_MAX_OUTPUT_LINES - 1)
    assert store_program_calls(tmp_path, "lines", [entry])["items"] == [entry]
    entry["result"] += "\u2028"
    assert "key" in store_program_calls(tmp_path, "extra-line", [entry])


def test_unsettled_publications_do_not_block_next_batch(tmp_path: Path) -> None:
    database = tmp_path / "prune.sqlite"
    with closing(RolloutHistorySchedule(database)) as owner:
        for index in range(HISTORY_PRUNE_BATCH + 1):
            record = OutputPublication(str(index), f"{index:04}", "a" * 64, "ref", "result")
            with owner.publication("session", "thread", record, tmp_path / record.filename):
                pass
        item, = owner.claim_due(datetime.now(UTC))
        assert owner.collect_outputs(item, released=False, decide=lambda *_: None) == (0, True)
    with closing(RolloutHistorySchedule(database)) as reopened:
        def decide(record: OutputPublication, _staging: str) -> bool | None:
            return False if record.execution_id == str(HISTORY_PRUNE_BATCH) else None

        assert reopened.collect_outputs(item, released=False, decide=decide) == (1, True)
        reopened.release_outputs("session", "thread")
        assert reopened.collect_outputs(item, released=True, decide=lambda *_: False) == (HISTORY_PRUNE_BATCH, True)
        assert reopened.collect_outputs(item, released=True, decide=lambda *_: False) == (0, False)


@pytest.mark.parametrize(("artifact", "expected"), [
    ({}, "not_retained"),
    ({"calls": {"version": 2, "count": 1}}, "expired"),
    ({"calls": {"version": 1, "count": 1, "items": [{"sequence": 0, "result": "大" * 90000}]}}, "limited"),
])
def test_read_historical_program_gaps_and_budget(tmp_path: Path, artifact, expected):
    from types import SimpleNamespace

    from app.core.resource_uri import thread_resource_uri
    from app.schemas.internal_v2.history_evidence import HistoryEvidenceRequest
    from app.services.infrastructure.rollout_history.tool_result import (
        read_program_evidence,
    )

    workspace = "00000000-0000-4000-8000-000000000001"
    item = SimpleNamespace(item_sequence=1, payload={"name": "run_code", "artifact": artifact}, source_manifest=None)
    snapshot = SimpleNamespace(thread_node=tmp_path)
    part = SimpleNamespace(history=SimpleNamespace(snapshot=snapshot, chain=()))
    reader = SimpleNamespace(workspace_id=workspace, read_canonical_items=lambda *_a, **_kw: [item],
                             read_result_attempt=lambda *_a: item)
    view = SimpleNamespace(reader=reader, thread_id="thread", projection_epoch=1, revision=1,
                           find_item=lambda _: (part, SimpleNamespace(semantic_kind="tool_result", byte_length=42)))
    query = HistoryEvidenceRequest(mode="program_calls", sequence=0,
        item_uri=thread_resource_uri(workspace, "session", "thread", item_id="parent"))
    page = read_program_evidence(view, "session", query, None)
    assert page.detail_state == expected and not page.program_calls and not page.complete
