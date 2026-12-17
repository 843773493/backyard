from __future__ import annotations

import base64
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from app.core.history_loading import DEFAULT_INITIAL_INCLUDE
from app.domain.itemized.enums import CanonicalItemStatus, PayloadKind, SemanticKind
from app.domain.itemized.records import (
    CanonicalItemRecord,
    InternalDisplayPart,
    InternalDisplayProvenance,
    RuntimeNoticePayload,
)
from app.schemas.internal_v2.turn import (
    StaleTurnCursorErrorDTO,
    TurnCursorDTO,
    TurnHistoryLoadRequest,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    HistorySnapshotBounds,
    InternalExecutionHistoryEntry,
    InternalExecutionHistoryPage,
)
from app.services.infrastructure.rollout_history.errors import (
    InvalidTurnCursorError,
    StaleTurnCursorError,
)
from app.services.infrastructure.rollout_history.paging import HistoryPageReadMixin
from app.services.infrastructure.rollout_history.snapshot import (
    HistoryReadView,
    IndexedHistory,
)
from app.services.mapping.itemized.history_turns.internal_execution import (
    build_internal_execution_history,
)
from app.services.mapping.itemized.history_turns.projection import (
    HistoryProjectionBudget,
    HistoryProjectionLimits,
)


@dataclass
class _FakeContextReader:
    bounds: HistorySnapshotBounds
    turn_pages: dict[str, list[tuple[list[tuple[str, int, int, int, int]], bool]]]
    internal_pages: dict[str, list[InternalExecutionHistoryPage]]
    turn_queries: list[tuple[str, int | None, int | None, int]]
    internal_queries: list[tuple[str, int | None, int | None, int | None, int, int | None]]
    around_rows: list[tuple[str, int, int, int, int]]
    resolved_item_window: tuple[int, int] | None

    def read_history_snapshot_bounds(
        self, _snapshot: object, _chain: object
    ) -> HistorySnapshotBounds:
        return self.bounds

    def read_context_turn_page(
        self,
        _snapshot: object,
        _chain: object,
        *,
        direction: str,
        anchor_ordinal: int | None,
        upper_ordinal: int | None,
        limit: int,
    ) -> tuple[list[tuple[str, int, int, int, int]], bool]:
        self.turn_queries.append((direction, anchor_ordinal, upper_ordinal, limit))
        pages = self.turn_pages.get(direction, [])
        return pages.pop(0) if pages else ([], False)

    def read_internal_execution_history_page(
        self,
        _snapshot: object,
        _chain: object,
        *,
        direction: str,
        anchor_logical_item_ordinal: int | None,
        lower_logical_item_ordinal: int | None,
        upper_logical_item_ordinal: int | None,
        snapshot_upper_logical_item_ordinal: int | None,
        limit: int,
        execution_id: str | None = None,
        outline: bool = False,
    ) -> InternalExecutionHistoryPage:
        self.internal_queries.append(
            (
                direction,
                anchor_logical_item_ordinal,
                lower_logical_item_ordinal,
                upper_logical_item_ordinal,
                limit,
                snapshot_upper_logical_item_ordinal,
            )
        )
        pages = self.internal_pages.get(direction, [])
        return pages.pop(0) if pages else InternalExecutionHistoryPage((), False)

    def read_context_turn_ids(
        self,
        _snapshot: object,
        _chain: object,
        _turn_ids: list[str],
    ) -> list[tuple[str, int, int, int, int]]:
        return self.around_rows

    def read_existing_turn_ids(
        self,
        _snapshot: object,
        _turn_ids: list[str],
    ) -> set[str]:
        return set()

    def resolve_context_turn_item_window(
        self,
        _snapshot: object,
        _chain: object,
        *,
        first_logical_turn_ordinal: int,
        last_logical_turn_ordinal: int,
    ) -> SimpleNamespace:
        self.resolved_item_window = (
            first_logical_turn_ordinal,
            last_logical_turn_ordinal,
        )
        return SimpleNamespace(
            lower_logical_item_ordinal=30,
            upper_logical_item_ordinal=60,
        )


class _HistoryHarness(HistoryPageReadMixin):
    def __init__(self, context_reader: _FakeContextReader) -> None:
        self._context_reader = context_reader
        self.pages: list[dict[str, object]] = []

    def _project_page(
        self,
        _session_id: str,
        _view: HistoryReadView,
        spans: list[object],
        **kwargs: object,
    ) -> dict[str, object]:
        page = {"spans": spans, **kwargs}
        self.pages.append(page)
        return page


@dataclass
class _HistorySetup:
    reader: _HistoryHarness
    indexed_history: IndexedHistory
    snapshot: SimpleNamespace

    def view(self, local: IndexedHistory | None = None) -> HistoryReadView:
        return HistoryReadView(self.reader._context_reader, thread_id=self.snapshot.thread_id,
                               local=local if local is not None else self.indexed_history)


@pytest.fixture
def history_setup() -> _HistorySetup:
    context_reader = _FakeContextReader(
        bounds=HistorySnapshotBounds(
            view_id="view-1",
            history_view_revision=7,
            upper_turn_ordinal=5,
            upper_logical_item_ordinal=100,
        ),
        turn_pages={},
        internal_pages={},
        turn_queries=[],
        internal_queries=[],
        around_rows=[],
        resolved_item_window=None,
    )
    snapshot = SimpleNamespace(
        thread_id="thread-1",
        checkpoint_ns="",
        manifest=SimpleNamespace(history_view_revision=7),
    )
    indexed = IndexedHistory(
        rollout_id="rollout-1",
        projection_epoch=3,
        view_id="view-1",
        snapshot=snapshot,
        chain=SimpleNamespace(),
    )
    return _HistorySetup(
        reader=_HistoryHarness(context_reader),
        indexed_history=indexed,
        snapshot=snapshot,
    )


def _entry(
    sequence: int,
    *,
    logical_item_ordinal: int,
    execution_id: str = "execution-1",
) -> InternalExecutionHistoryEntry:
    payload = RuntimeNoticePayload(
        prompt="只允许内部使用的 prompt 内容",
        display_part=InternalDisplayPart(
            kind="generated_session_result",
            text="子会话已生成并返回结果。",
            provenance=InternalDisplayProvenance(
                source_session_id="session-generated",
                source_execution_id="execution-generated",
            ),
        ),
    ).to_dict()
    item = CanonicalItemRecord.create(
        item_sequence=sequence,
        item_id=f"item-{sequence}",
        semantic_kind=SemanticKind.RUNTIME_NOTICE,
        payload_kind=PayloadKind.STRUCTURED_CONTENT,
        status=CanonicalItemStatus.COMPLETED,
        producer_ref={"producer_kind": "runtime", "producer_id": execution_id},
        payload=payload,
        extensions={},
        turn_scope="ambient",
        wire_role="user",
        created_at="2026-10-04T00:00:00Z",
    )
    return InternalExecutionHistoryEntry(
        execution_id=execution_id,
        job_id="job-1",
        session_id="session-1",
        thread_id="thread-1",
        outcome="completed",
        created_at="2026-10-04T00:00:00Z",
        updated_at="2026-10-04T00:00:01Z",
        logical_item_ordinal=logical_item_ordinal,
        elapsed_ms=0,
        item=item,
    )


def _turn_row(turn_id: str, ordinal: int) -> tuple[str, int, int, int, int]:
    return (turn_id, ordinal * 10 - 9, ordinal * 10, ordinal, ordinal * 10 - 10)


def _cursor(
    reader: _HistoryHarness,
    snapshot: SimpleNamespace,
    *,
    direction: str,
    turn_ordinal: int | None,
    logical_item_ordinal: int | None,
    include: tuple[str, ...] = ("internal",),
    history_view_revision: int = 7,
) -> str:
    return reader._encode_cursor(
        session_id="session-1",
        thread_id=snapshot.thread_id,
        checkpoint_ns=snapshot.checkpoint_ns,
        rollout_id="rollout-1",
        projection_epoch=3,
        view_id="view-1",
        history_view_revision=history_view_revision,
        turn_read_upper_bound=5,
        logical_item_read_upper_bound=100,
        direction=direction,
        query_mode="linear",
        effective_include=include,
        anchor_turn_id=None,
        window_before_turns=None,
        window_after_turns=None,
        stage=0,
        turn_ordinal=turn_ordinal,
        logical_item_ordinal=logical_item_ordinal,
    )


def test_internal_only_tail_returns_safe_typed_display_and_composite_cursor(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    reader._context_reader.bounds = HistorySnapshotBounds(
        view_id="view-1",
        history_view_revision=7,
        upper_turn_ordinal=None,
        upper_logical_item_ordinal=20,
    )
    entry = _entry(80, logical_item_ordinal=20)
    reader._context_reader.internal_pages["before"] = [
        InternalExecutionHistoryPage((entry,), True)
    ]

    page = reader._load_indexed_history(
        "session-1",
        TurnHistoryLoadRequest(direction="tail"),
        history_setup.view(),
        policy=None,
    )

    assert page["spans"] == []
    assert page["has_more"] is True
    cursor = TurnCursorDTO.model_validate(
        reader._decode_cursor_payload(page["before_cursor"])
    )
    assert cursor.turn_ordinal is None
    assert cursor.logical_item_ordinal == 20
    projected = build_internal_execution_history(
        (entry,),
        include=DEFAULT_INITIAL_INCLUDE,
        budget=HistoryProjectionBudget(),
    )
    assert projected[0].status == "completed"
    # 独立 internal execution 不再投影展示正文；正文只在 Item inspect 中按需读取。
    assert projected[0].response_items == []
    assert "只允许内部使用的 prompt 内容" not in str(projected[0].model_dump(mode="json"))


def test_internal_projection_keeps_original_historical_owner() -> None:
    entry = replace(
        _entry(80, logical_item_ordinal=20),
        session_id="source-session",
        thread_id="source-thread",
    )
    projected = build_internal_execution_history(
        (entry,), include=DEFAULT_INITIAL_INCLUDE, budget=HistoryProjectionBudget(),
    )
    serialized = projected[0].model_dump(mode="json")
    assert (serialized["session_id"], serialized["thread_id"]) == (
        "source-session", "source-thread",
    )
    assert (serialized["execution_id"], serialized["job_id"]) == (
        entry.execution_id, entry.job_id,
    )


def test_internal_tool_history_keeps_real_attempt_duration_without_a_turn() -> None:
    from app.domain.itemized.identity.item_projection import ToolExecutionEvidence

    entry = replace(_entry(80, logical_item_ordinal=20),
        session_id="ses_019bef80066f7038ae8e88ccb2e5e2ea",
        thread_id="thr_019bef80066f7038ae8e88ccb2e5e2ea",
        elapsed_ms=21,
        item=CanonicalItemRecord.create(item_sequence=80, item_id="internal-tool",
            semantic_kind=SemanticKind.TOOL_CALL, payload_kind=PayloadKind.TOOL_CALL,
            status=CanonicalItemStatus.COMPLETED,
            producer_ref={"producer_kind":"runtime", "producer_id":"execution-1"},
            payload={"tool_calls":[{"id":"call-1", "name":"read_file", "args":{}}]}))
    evidence = ToolExecutionEvidence(session_id=entry.session_id, thread_id=entry.thread_id,
        turn_stream_id="original-stream", tool_invocation_id="invocation", tool_attempt_id="attempt",
        tool_execution_id="attempt", started_seq=1, started_at="2026-11-26T00:00:00Z",
        execution_completed_at="2026-11-26T00:00:05Z", status="completed")
    execution, = build_internal_execution_history((replace(entry, tool_execution=evidence),),
        include=("internal", "tool_call"), budget=HistoryProjectionBudget())
    part, = execution.response_items
    assert execution.execution_id == entry.execution_id
    assert part.source.elapsed_ms == 21
    assert part.activity_timing.elapsed_ms == 5000
    assert part.tool_execution.tool_attempt_id == "attempt"
    assert part.source.turn_id is None


def test_internal_projection_rejects_conflicting_execution_owners() -> None:
    entry = _entry(80, logical_item_ordinal=20)
    conflicting = replace(
        _entry(81, logical_item_ordinal=21), thread_id="another-thread",
    )
    with pytest.raises(RuntimeError, match="durable metadata 不一致"):
        build_internal_execution_history(
            (entry, conflicting), include=DEFAULT_INITIAL_INCLUDE, budget=HistoryProjectionBudget(),
        )


def test_internal_body_uses_remaining_page_budget_and_keeps_member_identity() -> None:
    budget = HistoryProjectionBudget(HistoryProjectionLimits(chars=40, item_chars=40))
    budget.add(byte_count=10, char_count=10)
    entries = tuple(replace(_entry(index, logical_item_ordinal=index),
        item=CanonicalItemRecord.create(item_sequence=index, item_id=f"reasoning-{index}",
            semantic_kind=SemanticKind.REASONING, payload_kind=PayloadKind.TEXT,
            status=CanonicalItemStatus.COMPLETED, payload="r" * 20,
            producer_ref={"producer_kind": "runtime", "producer_id": "fixture"}))
        for index in range(1, 4))
    execution, = build_internal_execution_history(entries, include=("internal", "reasoning_detail"), budget=budget)
    assert [part.source.item_id for part in execution.response_items] == [f"reasoning-{index}" for index in range(1, 4)]
    assert sum(len(part.text) for part in execution.response_items) <= 30
    assert execution.response_items[0].text == "r" * 20
    assert all(part.truncated for part in execution.response_items[1:])


@pytest.mark.parametrize(
    ("turn_has_more", "internal_has_more", "expected_turn", "expected_item"),
    [
        (True, False, 2, None),
        (False, True, None, 20),
    ],
)
def test_tail_cursor_anchor_only_tracks_non_exhausted_lane(
    history_setup: _HistorySetup,
    turn_has_more: bool,
    internal_has_more: bool,
    expected_turn: int | None,
    expected_item: int | None,
) -> None:
    reader = history_setup.reader
    reader._context_reader.turn_pages["tail"] = [[(_turn_row("turn-2", 2),), turn_has_more]]
    reader._context_reader.internal_pages["before"] = [
        InternalExecutionHistoryPage(
            (_entry(80, logical_item_ordinal=20),),
            internal_has_more,
        )
    ]

    page = reader._load_indexed_history(
        "session-1",
        TurnHistoryLoadRequest(direction="tail", include=["internal"]),
        history_setup.view(),
        policy=None,
    )

    assert page["has_more"] is (turn_has_more or internal_has_more)
    if page["before_cursor"] is not None:
        cursor = TurnCursorDTO.model_validate(
            reader._decode_cursor_payload(page["before_cursor"])
        )
        assert cursor.turn_ordinal == expected_turn
        assert cursor.logical_item_ordinal == expected_item


def test_default_anchor_include_reads_internal_history(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    entry = _entry(80, logical_item_ordinal=20)
    reader._context_reader.internal_pages["before"] = [
        InternalExecutionHistoryPage((entry,), False)
    ]

    page = reader._load_indexed_history(
        "session-1",
        TurnHistoryLoadRequest(direction="before"),
        history_setup.view(),
        policy=None,
    )

    assert reader._context_reader.internal_queries == [
        ("before", None, None, 100, 256, 100)
    ]
    assert page["internal_entries"] == (entry,)


@pytest.mark.parametrize(
    ("direction", "expected_query_direction"),
    [("before", "before"), ("after", "after")],
)
def test_continuation_queries_both_lanes_from_independent_anchors(
    history_setup: _HistorySetup,
    direction: str,
    expected_query_direction: str,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    anchor_direction = "before" if direction == "before" else "after"
    reader._context_reader.turn_pages[anchor_direction] = [
        ([_turn_row("turn-next", 2)], False)
    ]
    reader._context_reader.internal_pages[anchor_direction] = [
        InternalExecutionHistoryPage(
            (_entry(80, logical_item_ordinal=20),),
            True,
        )
    ]
    cursor = _cursor(
        reader,
        snapshot,
        direction=direction,
        turn_ordinal=3,
        logical_item_ordinal=15,
    )

    page = reader._load_indexed_history(
        "session-1",
        TurnHistoryLoadRequest(direction=direction, cursor=cursor),
        history_setup.view(),
        policy=None,
    )

    assert page["has_more"] is True
    turn_query = reader._context_reader.turn_queries[-1]
    internal_query = reader._context_reader.internal_queries[-1]
    assert turn_query[:2] == (expected_query_direction, 3)
    assert internal_query[:2] == (expected_query_direction, 15)
    next_cursor = TurnCursorDTO.model_validate(
        reader._decode_cursor_payload(page["next_cursor"])
    )
    assert next_cursor.turn_ordinal is None
    assert next_cursor.logical_item_ordinal == 20


def test_around_uses_nearest_turn_pages_across_ordinal_gaps(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    reader._context_reader.bounds = replace(reader._context_reader.bounds, upper_turn_ordinal=12)
    reader._context_reader.around_rows = [_turn_row("turn-anchor", 9)]
    reader._context_reader.turn_pages["before"] = [
        ([_turn_row("turn-3", 3), _turn_row("turn-6", 6)], True)
    ]
    reader._context_reader.turn_pages["after"] = [
        ([_turn_row("turn-12", 12)], False)
    ]
    reader._context_reader.internal_pages["after"] = [
        InternalExecutionHistoryPage((_entry(45, logical_item_ordinal=85),), False),
        InternalExecutionHistoryPage((), False),
        InternalExecutionHistoryPage((), False),
    ]

    page = reader._load_indexed_history(
        "session-1",
        TurnHistoryLoadRequest(
            direction="around",
            anchor_turn_id="turn-anchor",
            before_turns=2,
            after_turns=1,
            include=["internal"],
        ),
        history_setup.view(),
        policy=None,
    )

    assert [span.ordinal for span in page["spans"]] == [3, 6, 9, 12]
    assert reader._context_reader.resolved_item_window == (3, 12)
    assert reader._context_reader.internal_queries[0][3:] == (60, 256, 100)
    assert page["has_before"] is True
    assert page["before_cursor"] is not None
    assert page["has_after"] is False
    assert page["after_cursor"] is None


@pytest.mark.parametrize("current_view_id", ["view-1", "view-after-append"])
def test_cursor_rejects_changed_include_and_stale_history_revision(
    history_setup: _HistorySetup,
    current_view_id: str,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    cursor = _cursor(
        reader,
        snapshot,
        direction="before",
        turn_ordinal=4,
        logical_item_ordinal=80,
        include=("internal", "user"),
    )

    with pytest.raises(InvalidTurnCursorError, match="effective_include"):
        reader._load_indexed_history(
            "session-1",
            TurnHistoryLoadRequest(
                direction="before",
                cursor=cursor,
                include=["internal"],
            ),
            history_setup.view(),
            policy=None,
        )

    stale = _cursor(
        reader,
        snapshot,
        direction="before",
        turn_ordinal=4,
        logical_item_ordinal=80,
        include=("internal",),
        history_view_revision=6,
    )
    snapshot.manifest.history_view_revision = 8
    reader._context_reader.bounds = HistorySnapshotBounds(
        view_id=current_view_id,
        history_view_revision=8,
        upper_turn_ordinal=5,
        upper_logical_item_ordinal=100,
    )
    with pytest.raises(StaleTurnCursorError) as error:
        reader._load_indexed_history(
            "session-1",
            TurnHistoryLoadRequest(direction="before", cursor=stale),
            history_setup.view(replace(history_setup.indexed_history, view_id=current_view_id)),
            policy=None,
        )

    assert error.value.detail.reason == "history_view_revision"
    assert error.value.detail.cursor_history_view_revision == 6
    assert error.value.detail.current_history_view_revision == 8


@pytest.mark.parametrize("drift", ["projection_epoch", "history_view_revision"])
@pytest.mark.parametrize("cursor_direction,request_direction", [("before", "after"), ("after", "before")])
def test_cursor_direction_mismatch_remains_invalid_after_snapshot_drift(
    history_setup: _HistorySetup,
    drift: str,
    cursor_direction: str,
    request_direction: str,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    cursor = _cursor(
        reader, snapshot, direction=cursor_direction,
        turn_ordinal=4, logical_item_ordinal=80,
    )
    indexed = history_setup.indexed_history
    if drift == "projection_epoch":
        indexed = replace(indexed, projection_epoch=4)
    else:
        snapshot.manifest.history_view_revision = 8
        reader._context_reader.bounds = replace(
            reader._context_reader.bounds, history_view_revision=8,
        )
    with pytest.raises(InvalidTurnCursorError, match="direction 与请求不一致"):
        reader._load_indexed_history(
            "session-1", TurnHistoryLoadRequest(direction=request_direction, cursor=cursor),
            history_setup.view(indexed), policy=None,
        )
    with pytest.raises(StaleTurnCursorError) as error:
        reader._load_indexed_history(
            "session-1", TurnHistoryLoadRequest(direction=cursor_direction, cursor=cursor),
            history_setup.view(indexed), policy=None,
        )
    assert error.value.detail.reason == drift
    assert reader._context_reader.turn_queries == []
    assert reader._context_reader.internal_queries == []


def test_stale_projection_epoch_error_keeps_original_contract() -> None:
    error = StaleTurnCursorError(
        session_id="session-1",
        cursor_epoch=2,
        current_epoch=3,
    )

    assert isinstance(error.detail, StaleTurnCursorErrorDTO)
    assert error.detail.reason == "projection_epoch"
    assert error.detail.cursor_history_view_revision is None
    assert error.detail.current_history_view_revision is None


def test_stale_history_revision_requires_both_revision_values() -> None:
    with pytest.raises(ValueError, match="必须同时提供"):
        StaleTurnCursorError(
            session_id="session-1",
            cursor_epoch=2,
            current_epoch=3,
            cursor_history_view_revision=4,
        )


def test_cursor_rejects_physical_item_sequence_shape(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    current = reader._decode_cursor_payload(
        _cursor(
            reader,
            snapshot,
            direction="before",
            turn_ordinal=4,
            logical_item_ordinal=80,
        )
    )
    current["item_sequence"] = current.pop("logical_item_ordinal")
    current["item_read_upper_bound"] = current.pop("logical_item_read_upper_bound")
    old_shape = base64.urlsafe_b64encode(
        json.dumps(current, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")

    with pytest.raises(InvalidTurnCursorError, match="物理 item sequence"):
        reader._load_indexed_history(
            "session-1",
            TurnHistoryLoadRequest(direction="before", cursor=old_shape),
            history_setup.view(),
            policy=None,
        )


@pytest.mark.parametrize("version", [1, 2, 3.0, True])
def test_cursor_rejects_previous_or_non_integer_version_before_reading(
    history_setup: _HistorySetup, version: object,
) -> None:
    reader = history_setup.reader
    payload = reader._decode_cursor_payload(_cursor(
        reader, history_setup.snapshot, direction="before",
        turn_ordinal=4, logical_item_ordinal=80,
    ))
    assert payload["version"] == 3
    payload["version"] = version
    cursor = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    with pytest.raises(InvalidTurnCursorError, match="版本不受支持"):
        reader._load_indexed_history(
            "session-1", TurnHistoryLoadRequest(direction="before", cursor=cursor),
            history_setup.view(), policy=None,
        )
    assert reader._context_reader.turn_queries == []
    assert reader._context_reader.internal_queries == []


def test_cursor_rejects_part_coordinate_in_current_version(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    payload = reader._decode_cursor_payload(_cursor(
        reader, history_setup.snapshot, direction="before",
        turn_ordinal=4, logical_item_ordinal=80,
    ))
    payload["part_ordinal"] = 1
    cursor = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    with pytest.raises(InvalidTurnCursorError, match="字段非法"):
        reader._load_indexed_history(
            "session-1", TurnHistoryLoadRequest(direction="before", cursor=cursor),
            history_setup.view(), policy=None,
        )
    assert reader._context_reader.turn_queries == []
    assert reader._context_reader.internal_queries == []


def test_cursor_accepts_zero_logical_item_ordinal(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    cursor = TurnCursorDTO.model_validate(
        reader._decode_cursor_payload(
            _cursor(
                reader,
                snapshot,
                direction="after",
                turn_ordinal=None,
                logical_item_ordinal=0,
            )
        )
    )

    assert cursor.logical_item_ordinal == 0
    assert cursor.logical_item_read_upper_bound == 100


def test_cursor_rejects_sibling_thread_even_with_same_session_and_revision(
    history_setup: _HistorySetup,
) -> None:
    reader = history_setup.reader
    snapshot = history_setup.snapshot
    cursor = _cursor(reader, snapshot, direction="before", turn_ordinal=4, logical_item_ordinal=80)
    snapshot.thread_id = "sibling-thread"
    with pytest.raises(InvalidTurnCursorError, match="历史游标不属于当前 rollout"):
        reader._load_indexed_history(
            "session-1", TurnHistoryLoadRequest(direction="before", cursor=cursor), history_setup.view(), policy=None,
        )
    assert reader._context_reader.turn_queries == []
    assert reader._context_reader.internal_queries == []
