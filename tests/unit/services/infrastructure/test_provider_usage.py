from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from backyard_plugin_sdk.lifecycle import LifetimeScope

from app.gateway.control.provider_usage import UsageSync
from app.services.infrastructure.provider_usage import store as store_module
from app.services.infrastructure.provider_usage.models import (
    BUCKETS_MS,
    UsageAttempt,
    UsageMetrics,
)
from app.services.infrastructure.provider_usage.service import ProviderUsage
from app.services.infrastructure.provider_usage.store import UsageStore


@pytest.fixture
def meter_store(tmp_path: Path):
    store = UsageStore(tmp_path, "workspace-test", "gateway-test")
    try:
        yield store
    finally:
        if not store.db._closed:
            store.close()


@pytest.fixture
def make_attempt():
    def make(**fields: object) -> UsageAttempt:
        return UsageAttempt.model_validate(
            {
                "provider_id": "provider",
                "provider_source": "source",
                "model": "model",
                "purpose": "agent",
                "attempt_id": uuid4().hex,
                "model_id": "model",
                "started_at": datetime.now(UTC).isoformat(),
                "status": "succeeded",
                **fields,
            }
        )

    return make


def test_batch_rollback_supplement_reopen_and_retire(
    tmp_path, meter_store, make_attempt, monkeypatch
):
    monkeypatch.setattr(store_module, "DETAIL_LIMIT", 1)
    partial = make_attempt(
        status="unknown", quantities={"input_tokens": 100}, first_output_ms=199
    )
    meter_store.commit([partial])
    checkpoint = meter_store.page()
    second = make_attempt()
    inconsistent = partial.model_copy(update={"quantities": {"input_tokens": 101}})
    with pytest.raises(ValueError, match="重复结算冲突"):
        meter_store.commit([second, inconsistent], gap_since=partial.started_at)
    assert meter_store.page() == checkpoint
    finished = partial.model_copy(
        update={
            "status": "succeeded",
            "elapsed_ms": 1000,
            "quantities": {
                "output_tokens": 20,
                "cache_read_tokens": 10,
                "reasoning_tokens": 5,
            },
            "upstream": {"USD": "0.00"},
        }
    )
    meter_store.commit([finished, finished])
    meter_store.commit([second])
    page = meter_store.page()
    meter_store.commit([finished])
    assert meter_store.page() == page
    metrics = page["groups"][0]["metrics"]
    assert metrics["attempts"] == metrics["succeeded"] == 2 and metrics["unknown"] == 0
    assert metrics["quantities"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 10,
        "reasoning_tokens": 5,
    }
    assert metrics["upstream_samples"] == 1 and metrics["upstream"] == {"USD": "0.00"}
    assert metrics["first_output_ms"][BUCKETS_MS.index(200)] == 1
    assert (
        len(
            meter_store.details(
                start_day=second.started_at[:10], end_day=second.started_at[:10]
            )
        )
        == 1
    )
    meter_store.close(clean=False)
    with pytest.MonkeyPatch.context() as changed:
        changed.setattr(store_module, "DETAIL_LIMIT", 5)
        restored = UsageStore(tmp_path, "workspace-test", "gateway-test")
        try:
            recovered = restored.page()
            assert recovered["generation"] == page["generation"]
            assert (
                recovered["open_id"] != page["open_id"]
                and recovered["open_epoch"] == page["open_epoch"] + 1
            )
            assert recovered["has_gap"] and recovered["groups"] == page["groups"]
            restored.commit([finished])
            assert restored.page() == recovered
            with restored.transaction(write=False) as db:
                assert (
                    db.execute("SELECT reason FROM usage_gaps").fetchall()[0][0]
                    == "unclean_shutdown"
                )
        finally:
            restored.close()


def test_cumulative_metrics_keep_independent_denominators_and_currencies(
    meter_store, make_attempt
):
    first = make_attempt(
        elapsed_ms=1000,
        quantities={
            "input_tokens": 10,
            "cache_read_tokens": 10,
            "output_tokens": 100,
            "input_characters": 7,
        },
        upstream={"USD": "0.00"},
        reference={"USD": "0.010000000001"},
    )
    second = make_attempt(
        started_at=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
        elapsed_ms=3000,
        quantities={
            "input_tokens": 90,
            "cache_read_tokens": 0,
            "output_tokens": 100,
            "output_audio_seconds": 3,
        },
        upstream={"CNY": "2"},
    )
    third = make_attempt(
        status="cancelled", quantities={"input_tokens": 1000, "generated_images": 4}
    )
    meter_store.commit([first, second, third])
    total = UsageMetrics()
    for group in meter_store.page()["groups"]:
        total.merge(UsageMetrics.model_validate(group["metrics"]))
    assert total.attempts == 3
    assert (
        total.cache_samples == 2
        and total.cache_read_tokens / total.cache_input_tokens == 0.1
    )
    assert (
        total.speed_samples == 2
        and 1000 * total.speed_output_tokens / total.speed_elapsed_ms == 50
    )
    assert total.quantities == {
        "input_tokens": 1100,
        "cache_read_tokens": 10,
        "output_tokens": 200,
        "input_characters": 7,
        "output_audio_seconds": 3,
        "generated_images": 4,
    }
    assert total.upstream_samples == 2 and total.upstream == {"USD": "0.00", "CNY": "2"}
    assert total.reference_samples == 1 and total.reference == {"USD": "0.010000000001"}
    empty = UsageMetrics.from_attempt(third)
    assert (
        empty.cache_samples,
        empty.cache_input_tokens,
        empty.speed_samples,
        empty.speed_elapsed_ms,
    ) == (0, 0, 0, 0)


@pytest.mark.asyncio
async def test_open_and_close_follow_current_sync_shape_and_release_after_failed_ack(
    tmp_path, make_attempt, monkeypatch, caplog
):
    pages = []

    async def deliver(_transport, request):
        page = UsageSync.model_validate_json(request.content)
        pages.append(page)
        assert request.headers["x-local-token"] == "test"
        return httpx.Response(
            503 if page.closed else 200,
            json={
                "data": {"revision": page.revision, "gateway_id": page.gateway_id},
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deliver)
    scope = LifetimeScope("meter")
    metering = ProviderUsage(tmp_path, "workspace-test")
    await metering.start(
        gateway_id="gateway-test",
        gateway_url="http://gateway.test",
        headers={"X-Local-Token": "test"},
        scope=scope,
    )
    assert len(pages) == 1 and not pages[0].closed and pages[0].open_epoch == 1
    metering.submit(make_attempt(quantities={"input_tokens": 3}))
    await asyncio.gather(metering.aclose(), metering.aclose())
    await scope.close()
    assert (
        len(pages) == 2 and pages[-1].closed and pages[0].open_id == pages[-1].open_id
    )
    assert pages[-1].groups[0].metrics.quantities == {"input_tokens": 3}
    assert "Gateway 未确认最终计量修订" in caplog.text
    reopened = UsageStore(tmp_path, "workspace-test", "gateway-test")
    try:
        page = reopened.page()
        assert (
            not page["has_gap"]
            and page["revision"] == 1
            and page["after_revision"] == 0
        )
        assert page["open_epoch"] == 2 and page["open_id"] != pages[0].open_id
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_gate_rejects_422_and_failed_final_write_keeps_abnormal_interval(
    tmp_path, make_attempt, monkeypatch
):
    async def reject(_transport, request):
        UsageSync.model_validate_json(request.content)
        return httpx.Response(422, json={"error": "rejected"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)
    scope = LifetimeScope("meter")
    metering = ProviderUsage(tmp_path, "workspace-test")
    with pytest.raises(RuntimeError, match="确认工作区计量区间") as rejected:
        await metering.start(
            gateway_id="gateway-test",
            gateway_url="http://gateway.test",
            headers={},
            scope=scope,
        )
    assert rejected.value.__cause__.response.status_code == 422
    await metering.aclose()
    metering = ProviderUsage(tmp_path, "workspace-test")
    await metering.start(
        gateway_id="gateway-test", gateway_url=None, headers={}, scope=scope
    )

    def fail(*_args, **_kwargs):
        raise sqlite3.OperationalError("fixture write failure")

    monkeypatch.setattr(metering.store, "commit", fail)
    metering.submit(make_attempt())
    with pytest.raises(RuntimeError, match="批次未结清"):
        await metering.aclose()
    await scope.close()
    reopened = UsageStore(tmp_path, "workspace-test", "gateway-test")
    try:
        assert reopened.page()["has_gap"] and reopened.page()["groups"] == []
    finally:
        reopened.close()


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    from app.services.infrastructure.provider_usage.capture import UsageTarget

    rows = []
    owner = ProviderUsage(tmp_path, "workspace")
    monkeypatch.setattr(owner, "submit", rows.append)

    def target(adapter="openai", purpose="agent"):
        return UsageTarget.resolve(
            {
                "_provider_usage": owner,
                "provider_id": "sample",
                "model_id": "m",
                "provider_source": "workspace:user_local",
                "model": "alias",
                "custom_llm_provider": adapter,
                "credential_source": "secret:ref",
                "credential_version": "4",
            },
            purpose,
        )

    return target, rows


@pytest.mark.parametrize(
    "first",
    [
        {"choices": [{"delta": {"reasoning_content": "private thought"}}]},
        {
            "choices": [
                {"delta": {"tool_calls": [{"function": {"arguments": "private tool"}}]}}
            ]
        },
        {
            "type": "response.function_call_arguments.delta",
            "delta": "private parameters",
        },
    ],
)
def test_stream_attempt_timing_cumulative_and_cancel(recorder, first, monkeypatch):
    from types import SimpleNamespace

    from app.services.infrastructure.provider_usage import capture as module

    target, rows = recorder
    now = 0.0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    with module.capture(target(purpose="composer_prediction")) as call:
        call.sent("proxy.example")
        call.observe(
            {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
            streaming=True,
        )
        call.observe({"usage": {"prompt_tokens": 100}}, streaming=True)
        now = 0.2
        call.observe(first, streaming=True)
        now = 0.5
        call.observe(
            {"choices": [{"delta": {"content": "private text"}}]}, streaming=True
        )
        usage = {
            "prompt_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 80},
            "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 5},
        }
        call.observe({"usage": usage}, streaming=True)
        call.observe({"usage": usage}, streaming=True)
    with pytest.raises(asyncio.CancelledError), module.capture(target()) as call:
        call.sent("proxy.example")
        raise asyncio.CancelledError
    with pytest.raises(TimeoutError), module.capture(target()) as call:
        call.sent("proxy.example")
        raise TimeoutError
    with module.capture(target()) as call:
        call.sent("proxy.example")
        call.observe({"response": {"status": "incomplete"}})
    assert [row.status for row in rows] == [
        "succeeded",
        "cancelled",
        "failed",
        "unknown",
    ]
    assert rows[0].first_output_ms == 200 and rows[0].elapsed_ms == 500
    assert rows[0].quantities == {
        "input_tokens": 100,
        "cache_read_tokens": 80,
        "output_tokens": 20,
        "reasoning_tokens": 5,
    }
    assert rows[0].session_id is None and rows[0].thread_id is None
    assert all("private" not in row.model_dump_json() for row in rows)
    assert all(row.first_output_ms is None and not row.quantities for row in rows[1:])


def test_verified_upstream_and_local_prices_are_independent(recorder, monkeypatch):
    from app.runtime import provider_pricing
    from app.services.infrastructure.provider_usage.capture import capture

    target, rows = recorder
    entry = {
        "litellm_provider": "openai",
        "mode": "chat",
        "input_cost_per_token": 0.000000001,
        "output_cost_per_token": 0.000000003,
        "supports_prompt_caching": True,
        "cache_read_input_token_cost": 0.0000000005,
    }
    monkeypatch.setattr(
        provider_pricing, "local_model_catalog", lambda **kw: {"real-model": entry}
    )
    usage = {
        "prompt_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 80},
        "completion_tokens": 20,
    }
    for host, adapter, cost in (
        ("openrouter.ai", "openrouter", "0.00"),
        ("proxy.example", "openai", "5.00"),
        ("api.openai.com", "openai", None),
    ):
        with capture(target(adapter)) as call:
            call.sent(host)
            call.observe(
                {
                    "model": "real-model",
                    "usage": {**usage, "cost": cost},
                    "_hidden_params": {"response_cost": 900},
                }
            )
    assert rows[0].upstream == {"USD": "0.00"} and not rows[0].reference
    assert not rows[1].upstream and not rows[1].reference
    assert not rows[2].upstream and rows[2].reference == {"USD": "0.0000001200"}
    entry["input_cost_per_token"] = 0.1
    with capture(target()) as call:
        call.sent("api.openai.com")
        call.observe({"model": "real-model", "usage": usage})
    assert rows[2].reference_source != rows[3].reference_source
    assert rows[2].reference != rows[3].reference
    for data in (
        {"model": "alias", "usage": usage},
        {"model": "real-model", "usage": {"prompt_tokens": 20, "completion_tokens": 4}},
        {"model": "real-model", "service_tier": "priority", "usage": usage},
    ):
        with capture(target()) as call:
            call.sent("api.openai.com")
            call.observe(data)
        assert not rows[-1].reference


@pytest.mark.asyncio
async def test_two_workspace_embedding_sdk_retries_do_not_cross(tmp_path, monkeypatch):
    import json
    from collections import Counter

    from app.runtime.embeddings import LiteLLMEmbeddingComputer
    from app.runtime.network_proxy import ProxyRoutes

    requests = Counter()

    async def send(_self, request):
        key = request.url.host
        requests[key] += 1
        assert request.url.path == "/v1/embeddings"
        assert set(json.loads(request.content)) <= {"input", "model", "encoding_format"}
        if key == "a.example" and requests[key] == 1:
            return httpx.Response(
                429,
                request=request,
                json={"error": {"message": "busy"}},
                headers={"retry-after-ms": "10"},
            )
        return httpx.Response(
            200,
            request=request,
            json={
                "object": "list",
                "model": "embed",
                "data": [{"object": "embedding", "index": 0, "embedding": [1.0]}],
                "usage": {
                    "prompt_tokens": 3 if key == "a.example" else 9,
                    "total_tokens": 3 if key == "a.example" else 9,
                },
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)

    async def compute(identity):
        scope = LifetimeScope(identity)
        owner = ProviderUsage(tmp_path / identity, identity)
        await owner.start(
            gateway_id="gateway", gateway_url=None, headers={}, scope=scope
        )
        try:
            model = LiteLLMEmbeddingComputer.from_model(
                {
                    "_provider_usage": owner,
                    "provider_id": "same",
                    "model_id": "same",
                    "model": "embed",
                    "endpoint": f"https://{identity}.example/v1",
                    "custom_llm_provider": "openai",
                    "api_key": "private-key",
                    "proxy_routes": ProxyRoutes(()),
                    "credential_source": "secret:ref",
                    "credential_version": "5",
                    "provider_source": "workspace:user_local",
                }
            )
            assert await model.compute([]) == []
            assert await model.compute(["private-input"]) == [[1.0]]
        finally:
            await owner.aclose()
            await scope.close()
        store = UsageStore(tmp_path / identity, identity, "gateway")
        try:
            page = store.page()
            day = page["groups"][0]["day"]
            rows = store.details(start_day=day, end_day=day)
            assert all(
                row.session_id is None and row.purpose == "embedding" for row in rows
            )
            assert all(
                row.credential_ref == "secret:ref" and row.credential_version == "5"
                for row in rows
            )
            with store.transaction(write=False) as db:
                assert "private" not in "\n".join(db.iterdump())
            return page["groups"][0]["metrics"]
        finally:
            store.close()

    a, b = await asyncio.gather(compute("a"), compute("b"))
    assert requests == {"a.example": 2, "b.example": 1}
    assert (
        a["attempts"],
        a["failed"],
        a["retries"],
        a["succeeded"],
        a["quantities"]["input_tokens"],
    ) == (2, 1, 1, 1, 3)
    assert (
        b["attempts"],
        b["failed"],
        b["retries"],
        b["succeeded"],
        b["quantities"]["input_tokens"],
    ) == (1, 0, 0, 1, 9)


@pytest.mark.asyncio
async def test_future_schema_versions_are_preserved(tmp_path, meter_store):
    from contextlib import closing

    from app.gateway.control.provider_usage import UsageLedger

    ledger = UsageLedger("gateway-test", tmp_path / "gateway.sqlite")
    page = UsageSync.model_validate(meter_store.page())
    await ledger.receive("workspace-test", page)
    local_path = meter_store.db.path
    meter_store.close()
    for path in (ledger.path, local_path):
        with closing(sqlite3.connect(path)) as db, db:
            assert db.execute("SELECT version FROM schema_migrations").fetchall() == [
                (1,)
            ]
            db.execute("INSERT INTO schema_migrations VALUES(2,'future')")
    with pytest.raises(RuntimeError, match="版本未知"):
        UsageStore(tmp_path, "workspace-test", "gateway-test")
    with pytest.raises(RuntimeError, match="版本未知"):
        await ledger.receive("workspace-test", page)
    for path in (ledger.path, local_path):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            ).fetchall() == [(1,), (2,)]


def test_route_skips_replay_and_marks_only_dispatched_fallback(recorder, monkeypatch):
    from types import SimpleNamespace

    from app.agents.model_capability_routing import _CandidateRoute
    from app.agents.model_retry_policy import ModelCooldown
    from app.runtime import model_stream
    from app.services.infrastructure.provider_usage.capture import (
        capture,
        observe_send,
        usage_purpose,
    )

    target, rows = recorder
    candidates = [SimpleNamespace(cooldown=ModelCooldown()) for _ in range(3)]
    route = _CandidateRoute(candidates)
    request = httpx.Request("POST", "https://proxy.example/v1/chat/completions")
    with route.attempt(0, candidates[0]), capture(target()) as call, call.sending():
        observe_send(httpx.Request("GET", "https://proxy.example/v1/models"))
    with usage_purpose("agent", "delegation"):
        with route.attempt(1, candidates[1]), capture(target()) as call, call.sending():
            observe_send(request)
            observe_send(request)
            call.finish("failed")
        with route.attempt(2, candidates[2]), capture(target()) as call, call.sending():
            observe_send(request)
    monkeypatch.setattr(model_stream, "is_model_stream_replay", lambda: True)
    with capture(target()) as call, call.sending():
        observe_send(request)
    assert [(row.retry, row.fallback, row.status) for row in rows] == [
        (False, False, "failed"),
        (True, False, "failed"),
        (False, True, "succeeded"),
    ]
    assert all(row.purpose == "delegation" for row in rows)
    assert len({row.attempt_id for row in rows}) == 3


@pytest.mark.asyncio
async def test_stream_collection_and_batch_storage_budget(
    tmp_path, monkeypatch, request
):
    """固定单日同组、同帧序列，计时只含协议消费与计量，不含模型或网络等待。"""
    import json
    from time import perf_counter_ns

    import psutil

    from app.services.infrastructure.provider_usage.capture import (
        UsageTarget,
        capture,
        observe_send,
    )
    from tests.harness.performance.resources import snapshot
    from tests.harness.python.run_context import TestRunContext

    process = psutil.Process()
    frames = [{"choices": [{"delta": {"content": "x"}}]}] * 1024
    wire = httpx.Request("POST", "https://proxy.example/v1/chat/completions")
    pages = []
    batches = []
    stats = {}
    scope = LifetimeScope("usage-budget")
    usage = ProviderUsage(tmp_path, "workspace")
    target = UsageTarget.resolve(
        {
            "_provider_usage": usage,
            "provider_id": "p",
            "model_id": "m",
            "model": "m",
            "provider_source": "workspace",
            "custom_llm_provider": "openai",
        },
        "agent",
    )

    async def accept(_self, request):
        page = UsageSync.model_validate_json(request.content)
        pages.append(
            {
                "bytes": len(request.content),
                "groups": len(page.groups),
                "revision": page.revision,
            }
        )
        return httpx.Response(
            200,
            request=request,
            json={"data": {"gateway_id": "gateway", "revision": page.revision}},
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", accept)
    await usage.start(
        gateway_id="gateway",
        gateway_url="https://gateway.example",
        headers={},
        scope=scope,
    )
    original = usage.store.commit

    def commit(rows, **kwargs):
        original(rows, **kwargs)
        batches.append(len(rows))

    monkeypatch.setattr(usage.store, "commit", commit)
    try:
        for name, binding in (("unbound", None), ("metered", target)):
            samples = []
            start_rss = snapshot(process)["rss_bytes"]
            for _ in range(21):
                start = perf_counter_ns()
                with capture(binding) as call:
                    with call.sending():
                        observe_send(wire)
                    first = None
                    for event in frames:
                        with call.sending():
                            chunk = event
                        call.observe(chunk, streaming=True)
                        if first is None:
                            first = perf_counter_ns()
                    finish = perf_counter_ns()
                    call.observe(
                        {"usage": {"prompt_tokens": 100, "completion_tokens": 1024}}
                    )
                end = perf_counter_ns()
                samples.append(
                    {
                        "first_ns": first - start,
                        "last_ns": finish - start,
                        "finish_ns": end - finish,
                    }
                )
            stats[name] = {
                "start_rss": start_rss,
                "end_rss": snapshot(process)["rss_bytes"],
                "samples": samples,
            }
        assert batches == [] and len(pages) == 1
        for _ in range(2048 - 21):
            with capture(target) as call:
                call.sent("proxy.example")
                call.observe(frames[0], streaming=True)
                call.observe(
                    {"usage": {"prompt_tokens": 100, "completion_tokens": 1024}}
                )
    finally:
        await usage.aclose()
        await scope.close()

    assert len(batches) == 16 and sum(batches) == 2048 and max(batches) == 128
    assert pages[-1]["revision"] == len(batches) and len(pages) < len(batches)
    sizes = []
    for limit in (10000, 128):
        monkeypatch.setattr(store_module, "DETAIL_LIMIT", limit)
        store = UsageStore(tmp_path, "workspace", "gateway")
        try:
            with store.transaction(write=False) as db:
                metrics = db.execute("SELECT metrics FROM usage_daily").fetchall()
                assert len(metrics) == 1
                totals = UsageMetrics.model_validate_json(metrics[0][0])
                assert totals.attempts == 2048 and sum(totals.first_output_ms) == 2048
                assert (
                    len(totals.elapsed_ms)
                    == len(totals.first_output_ms)
                    == len(BUCKETS_MS) + 1
                )
                sizes.append(
                    {
                        "rows": db.execute(
                            "SELECT count(*) FROM usage_attempt"
                        ).fetchone()[0],
                        "bytes": store.db.path.stat().st_size,
                        "free_pages": db.execute("PRAGMA freelist_count").fetchone()[0],
                        "page_size": db.execute("PRAGMA page_size").fetchone()[0],
                        "daily_bytes": len(metrics[0][0].encode()),
                        "rss": snapshot(process)["rss_bytes"],
                    }
                )
        finally:
            store.close()
    assert [s["rows"] for s in sizes] == [2048, 128]
    assert sizes[1]["free_pages"] > sizes[0]["free_pages"]
    assert sizes[1]["daily_bytes"] == sizes[0]["daily_bytes"]
    artifacts = TestRunContext.from_test_file(Path(request.node.path)).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "metering-budget.json").write_text(
        json.dumps(
            {
                "frames_per_stream": len(frames),
                "timings": stats,
                "batches": batches,
                "sync": pages,
                "storage": sizes,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
