"""正文成功校验的作用域、完整输入身份与有界内存合同。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext

import pytest

from app.domain.itemized.hashing import payload_content_length
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog import integrity
from app.services.infrastructure.rollout_context.storage.serialization import (
    canonical_json_line,
)

_BodyInputFactory = Callable[..., tuple[bytes, dict[str, object]]]


@pytest.fixture
def body_input_factory() -> _BodyInputFactory:
    def create(
        item_id: str = "body-validation", payload: str = "original",
    ) -> tuple[bytes, dict[str, object]]:
        item = CanonicalItemRecord.create(
            item_sequence=1, item_id=item_id, semantic_kind="user_input",
            payload_kind="text", status="completed", payload=payload,
            producer_ref={"producer_kind": "user", "producer_id": "body-ingress"},
            created_at="2026-10-17T00:00:00+00:00",
        )
        return canonical_json_line(item.to_dict()), {
            "sequence": item.item_sequence, "item_id": item.item_id,
            "payload_length": len(payload.encode("utf-8")),
            "source_revision": item.source_revision,
        }

    return create


@pytest.fixture
def validation_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    original = CanonicalItemRecord.from_dict

    def observed(value: object) -> CanonicalItemRecord:
        calls.append(value)
        return original(value)

    monkeypatch.setattr(CanonicalItemRecord, "from_dict", staticmethod(observed))
    return calls


def test_body_validation_reuses_success_only_inside_explicit_scope(
    body_input_factory: _BodyInputFactory, validation_calls: list[object],
) -> None:
    raw, parameters = body_input_factory()
    with integrity.catalog_body_validation_scope():
        integrity.read_catalog_body(raw, **parameters)
        integrity.read_catalog_body(raw, **parameters)
        assert len(validation_calls) == 1
    integrity.read_catalog_body(raw, **parameters)
    integrity.read_catalog_body(raw, **parameters)
    assert len(validation_calls) == 3
    with integrity.catalog_body_validation_scope():
        integrity.read_catalog_body(raw, **parameters)
    assert len(validation_calls) == 4


def test_body_validation_resets_scope_after_exception_and_restores_nested_scope(
    body_input_factory: _BodyInputFactory, validation_calls: list[object],
) -> None:
    raw, parameters = body_input_factory()
    with pytest.raises(RuntimeError, match="scope failure"), integrity.catalog_body_validation_scope():
        integrity.read_catalog_body(raw, **parameters)
        with integrity.catalog_body_validation_scope():
            integrity.read_catalog_body(raw, **parameters)
        integrity.read_catalog_body(raw, **parameters)
        assert len(validation_calls) == 2
        raise RuntimeError("scope failure")
    integrity.read_catalog_body(raw, **parameters)
    assert len(validation_calls) == 3


@pytest.mark.parametrize("fail", [False, True])
def test_borrowed_scope_keeps_outer_success_until_owner_exits(
    body_input_factory: _BodyInputFactory, validation_calls: list[object], fail: bool,
) -> None:
    raw, parameters = body_input_factory()
    with integrity.catalog_body_validation_scope():
        integrity.read_catalog_body(raw, **parameters)
        try:
            with integrity.catalog_body_validation_scope(reuse_existing=True):
                integrity.read_catalog_body(raw, **parameters)
                if fail:
                    raise RuntimeError("borrowed scope failure")
        except RuntimeError as error:
            assert fail and str(error) == "borrowed scope failure"
        integrity.read_catalog_body(raw, **parameters)
        assert len(validation_calls) == 1
    integrity.read_catalog_body(raw, **parameters)
    assert len(validation_calls) == 2


def test_borrowed_scope_respects_outer_capacity(
    body_input_factory: _BodyInputFactory, validation_calls: list[object],
) -> None:
    first, first_parameters = body_input_factory("first")
    second, second_parameters = body_input_factory("other")
    with integrity.catalog_body_validation_scope(max_entries=1):
        integrity.read_catalog_body(first, **first_parameters)
        with integrity.catalog_body_validation_scope(reuse_existing=True):
            integrity.read_catalog_body(second, **second_parameters)
            integrity.read_catalog_body(first, **first_parameters)
    assert len(validation_calls) == 3


@pytest.mark.parametrize("scoped", [False, True])
def test_body_read_shares_only_immutable_values_within_scope(
    validation_calls: list[object], scoped: bool,
) -> None:
    item = CanonicalItemRecord.create(
        item_sequence=1, item_id="nested-validation", semantic_kind="user_input",
        payload_kind="structured_content", status="completed", payload={"text": ["original"]},
        producer_ref={"producer_kind": "user", "producer_id": "body-ingress"},
        created_at="2026-10-19T00:00:00+00:00",
    )
    raw = canonical_json_line(item.to_dict())
    parameters = {
        "sequence": item.item_sequence, "item_id": item.item_id,
        "payload_length": payload_content_length(item.payload_kind, item.payload),
        "source_revision": item.source_revision,
    }
    with integrity.catalog_body_validation_scope() if scoped else nullcontext():
        first = integrity.read_catalog_body(raw, **parameters)
        assert isinstance(first.payload, dict)
        assert isinstance(first.payload["text"], list)
        assert isinstance(first.producer_ref, dict)
        with pytest.raises(TypeError):
            first.payload["text"].append("caller mutation")
        with pytest.raises(TypeError):
            first.producer_ref["producer_id"] = "caller mutation"
        second = integrity.read_catalog_body(raw, **parameters)
        assert (second is first) == scoped
        assert second.to_dict() == item.to_dict()
        assert integrity.read_catalog_body(raw, **parameters) == item
    assert len(validation_calls) == (1 if scoped else 3)
    assert integrity.read_catalog_body(raw, **parameters).to_dict() == item.to_dict()
    assert len(validation_calls) == (2 if scoped else 4)


@pytest.mark.parametrize(("field", "changed"), [
    ("sequence", 2), ("item_id", "another-id"),
    ("payload_length", 100), ("source_revision", "another-revision"),
])
def test_body_validation_binds_every_catalog_parameter(
    body_input_factory: _BodyInputFactory, validation_calls: list[object], field: str, changed: object,
) -> None:
    raw, parameters = body_input_factory()
    with integrity.catalog_body_validation_scope():
        integrity.read_catalog_body(raw, **parameters)
        with pytest.raises(RuntimeError, match="不一致"):
            integrity.read_catalog_body(raw, **{**parameters, field: changed})
        integrity.read_catalog_body(raw, **parameters)
    assert len(validation_calls) == (1 if field in ("sequence", "item_id") else 2)


def test_body_read_binds_actual_bytes_and_rejects_invalid_jsonl(
    body_input_factory: _BodyInputFactory, validation_calls: list[object],
) -> None:
    raw, parameters = body_input_factory()
    changed = raw.replace(b'"payload":"original"', b'"payload":"modified"')
    assert changed != raw and len(changed) == len(raw)
    with integrity.catalog_body_validation_scope():
        first = integrity.read_catalog_body(raw, **parameters)
        assert integrity.read_catalog_body(changed, **parameters).payload == "modified"
        assert integrity.read_catalog_body(raw, **parameters) is first
        for broken in (raw[:-1], raw + b"\n", raw.replace(b'{"', b'{"payload":"duplicate","', 1)):
            with pytest.raises(RuntimeError, match="行边界无效|无法解码"):
                integrity.read_catalog_body(broken, **parameters)
        for _ in range(2):
            with pytest.raises(RuntimeError, match="schema/content 非法"):
                integrity.read_catalog_body(raw.replace(b'"completed"', b'"invalid"'), **parameters)
    assert len(validation_calls) == 4


@pytest.mark.parametrize("field", ["max_bytes", "max_entries"])
@pytest.mark.parametrize("value", [float("nan"), True, False, 1.0, 1.5])
def test_body_validation_rejects_non_integer_bounds(field: str, value: object) -> None:
    with pytest.raises(TypeError, match="必须是严格整数"), integrity.catalog_body_validation_scope(**{field: value}):
        pass


@pytest.mark.parametrize("bounds", [
    {"max_bytes": 8 * 1024 * 1024 + 1},
    {"max_entries": 4097},
])
def test_body_validation_rejects_bounds_above_fixed_ceiling(bounds: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="不能超过硬上限"), integrity.catalog_body_validation_scope(**bounds):
        pass


@pytest.mark.parametrize("limit", ["bytes", "entries"])
def test_body_validation_evicts_old_success_when_either_bound_is_reached(
    body_input_factory: _BodyInputFactory, validation_calls: list[object], limit: str,
) -> None:
    first, first_parameters = body_input_factory("first")
    second, second_parameters = body_input_factory("other")
    bounds = {"max_bytes": max(len(first), len(second))} if limit == "bytes" else {"max_entries": 1}
    with integrity.catalog_body_validation_scope(**bounds):
        integrity.read_catalog_body(first, **first_parameters)
        integrity.read_catalog_body(second, **second_parameters)
        integrity.read_catalog_body(second, **second_parameters)
        integrity.read_catalog_body(first, **first_parameters)
    assert len(validation_calls) == 3


def test_body_validation_skips_oversize_success_without_evicting_small_success(
    body_input_factory: _BodyInputFactory, validation_calls: list[object],
) -> None:
    small, small_parameters = body_input_factory()
    large, large_parameters = body_input_factory(payload="x" * (2 * len(small)))
    with integrity.catalog_body_validation_scope(max_bytes=len(small)):
        integrity.read_catalog_body(small, **small_parameters)
        for _ in range(2):
            integrity.read_catalog_body(large, **large_parameters)
        integrity.read_catalog_body(small, **small_parameters)
    assert len(validation_calls) == 3
