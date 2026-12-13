from __future__ import annotations

import asyncio
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic.errors import PydanticInvalidForJsonSchema

import app.tool_testing.service as tool_test_service_module
from app.schemas.internal_v2.model_reference import ModelReferenceDTO
from app.schemas.internal_v2.tool_test import ToolTestRunDTO, ToolTestStartRequest
from app.tool_testing.cases.apply_patch_case import create_apply_patch_cases
from app.tool_testing.registry import ToolTestRegistry
from app.tool_testing.service import ToolTestService
from app.tool_testing.store import ToolTestStore
from tests.support.tool_test_faults import (
    RuntimeInjectedArgumentCase,
    RuntimeInjectedArgumentModel,
    SingleProviderRuntimeConfig,
)


class _TwoModelConfigService(SingleProviderRuntimeConfig):
    def resolve_agent_id(self, agent_id: str | None) -> str:
        return "coder" if agent_id is None else agent_id

    def list_llm_models(self) -> list[dict[str, Any]]:
        return [
            {"provider_id": "shared", "model_id": "model_a", "model": "model-a", "api_key": "secret-a"},
            {"provider_id": "shared", "model_id": "model_b", "model": "model-b", "api_key": "secret-b"},
        ]

    def get_agent_request_parameters(self, agent_id: str) -> dict[str, Any]:
        assert agent_id == "coder"
        return {
            "temperature": 0.2,
            "top_p": 1,
            "max_output_tokens": 1000,
        }


def test_apply_patch_defaults_to_ten_distinct_cases_and_one_repetition() -> None:
    cases = ToolTestRegistry().cases_for("apply_patch")

    assert ToolTestStartRequest().repetitions == 1
    assert ToolTestStartRequest().agent_id is None
    assert len(cases) == 10
    assert len({case.case_id for case in cases}) == 10


@pytest.mark.parametrize(
    ("agent_id", "expected_agent_id"),
    [(None, "coder"), ("default", "default")],
)
@pytest.mark.asyncio
async def test_tool_test_resolves_omitted_agent_but_preserves_explicit_id(
    tmp_path: Path,
    agent_id: str | None,
    expected_agent_id: str,
) -> None:
    class ConfigServiceStub(SingleProviderRuntimeConfig):
        def __init__(self) -> None:
            self.runtime_agent_ids: list[str] = []

        def resolve_agent_id(self, candidate: str | None) -> str:
            return "coder" if candidate is None else candidate

        def get_agent_request_parameters(self, resolved: str) -> dict[str, Any]:
            self.runtime_agent_ids.append(resolved)
            return {}

        def list_llm_models(self) -> list[dict[str, Any]]:
            return []

    config_service = ConfigServiceStub()
    service = ToolTestService(
        config_service=config_service,  # type: ignore[arg-type]
        registry=ToolTestRegistry(),
        store=ToolTestStore(root=tmp_path / ".boxteam" / "tool_tests"),
        workspace_root=tmp_path,
        asset_root=tmp_path / "assets",
    )

    with pytest.raises(ValueError, match="配置目录中不存在该模型"):
        await service.start(
            tool_name="apply_patch",
            request=ToolTestStartRequest(agent_id=agent_id, model_refs=[ModelReferenceDTO(provider_id="shared", model_id="model_a")]),
        )

    assert config_service.runtime_agent_ids == [expected_agent_id]


class _ConcurrentApplyPatchBoundModel:
    def __init__(self, provider_id: str, concurrency: dict[str, int]) -> None:
        self._provider_id = provider_id
        self._concurrency = concurrency

    async def ainvoke(self, messages: list[object]) -> AIMessage:
        self._concurrency[self._provider_id] += 1
        self._concurrency["active"] += 1
        self._concurrency["max_active"] = max(
            self._concurrency["max_active"],
            self._concurrency["active"],
        )
        self._concurrency[f"max:{self._provider_id}"] = max(
            self._concurrency[f"max:{self._provider_id}"],
            self._concurrency[self._provider_id],
        )
        try:
            await asyncio.sleep(0.02)
            prompt = str(getattr(messages[-1], "content", ""))
            match = re.search(r"(target\.txt)", prompt)
            assert match is not None
            patch = (
                "*** Begin Patch\n"
                f"*** Update File: {match.group(1)}\n"
                "@@\n"
                " alpha\n"
                "-beta\n"
                "+gamma\n"
                "+delta\n"
                "*** End Patch"
            )
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "apply_patch",
                        "args": {
                            "input": patch,
                            "explanation": "测试补丁",
                        },
                        "id": f"call-{self._provider_id}",
                        "type": "tool_call",
                    }
                ],
            )
        finally:
            self._concurrency[self._provider_id] -= 1
            self._concurrency["active"] -= 1


class _ConcurrentApplyPatchModel:
    def __init__(self, provider_id: str, concurrency: dict[str, int]) -> None:
        self._provider_id = provider_id
        self._concurrency = concurrency

    def bind_tools(self, tools: list[object]) -> _ConcurrentApplyPatchBoundModel:
        assert len(tools) == 1
        return _ConcurrentApplyPatchBoundModel(self._provider_id, self._concurrency)


@pytest.fixture
def apply_patch_test_roots(tmp_path: Path) -> tuple[Path, Path]:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    asset_root = tmp_path / "assets"
    seed_root = asset_root / "apply_patch" / "update"
    seed_root.mkdir(parents=True)
    (seed_root / "target.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    return workspace_root, asset_root


@pytest.mark.asyncio
async def test_tool_test_uses_public_schema_and_injects_runtime_only_at_execution(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    store = ToolTestStore(root=workspace_root / ".boxteam" / "tool_tests")
    model = RuntimeInjectedArgumentModel()
    case = RuntimeInjectedArgumentCase()
    prepared = case.prepare(
        workspace_root=workspace_root,
        attempt_root=tmp_path / "schema-check",
        asset_root=tmp_path / "assets",
    )
    with pytest.raises(PydanticInvalidForJsonSchema):
        prepared.tool.args_schema.model_json_schema()

    service = ToolTestService(
        config_service=SingleProviderRuntimeConfig(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=[case]),
        store=store,
        workspace_root=workspace_root,
        asset_root=tmp_path / "assets",
        model_builder=lambda **_: model,
    )
    started = await service.start(
        tool_name=case.tool_name,
        request=ToolTestStartRequest(),
    )
    for _ in range(100):
        result = service.get(started.run_id)
        if result.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.01)
    else:
        raise TimeoutError("隐藏参数工具测试没有在预期时间内结束")

    assert result.status == "completed"
    assert result.attempts[0].passed is True
    expected_parameters = {
        "value": {"title": "Value", "type": "string"},
    }
    assert model.bound_parameters is not None
    assert model.bound_parameters["properties"] == expected_parameters
    request_path = (
        store.attempt_dir(case.tool_name, result.run_id, result.attempts[0].attempt_id) / "request.json"
    )
    request_payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert request_payload["tool"]["parameters"]["properties"] == expected_parameters
    assert "callback" not in request_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_cold_model_construction_does_not_block_workspace_event_loop(
    tmp_path: Path,
) -> None:
    entered, release = threading.Event(), threading.Event()
    def build_model(**_: object) -> RuntimeInjectedArgumentModel:
        entered.set()
        if not release.wait(timeout=2):
            raise TimeoutError("事件循环未能在模型构造期间继续处理请求")
        return RuntimeInjectedArgumentModel()

    case = RuntimeInjectedArgumentCase()
    service = ToolTestService(
        config_service=SingleProviderRuntimeConfig(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=[case]),
        store=ToolTestStore(root=tmp_path / ".boxteam" / "tool_tests"),
        workspace_root=tmp_path,
        asset_root=tmp_path / "assets",
        model_builder=build_model,
    )
    started = await service.start(tool_name=case.tool_name, request=ToolTestStartRequest())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        # 构造仍未完成时，原运行状态读取和事件循环必须保持可用。
        assert service.get(started.run_id).status == "running"
        release.set()
        async with asyncio.timeout(2):
            while service.get(started.run_id).status not in {"completed", "failed"}:
                await asyncio.sleep(0.01)
        result = service.get(started.run_id)
        assert result.status == "completed"
        assert len(result.attempts) == 1 and result.attempts[0].passed
    finally:
        release.set()
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("repeat_cancel", [False, True])
@pytest.mark.parametrize("build_fails", [False, True])
async def test_shutdown_keeps_provider_lock_until_model_construction_finishes(
    tmp_path: Path, repeat_cancel: bool, build_fails: bool,
) -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release, finished = threading.Event(), threading.Event()
    model = RuntimeInjectedArgumentModel()
    builds: list[int] = []

    def build_model(**_: object) -> RuntimeInjectedArgumentModel:
        builds.append(threading.get_ident())
        loop.call_soon_threadsafe(entered.set)
        try:
            if not release.wait(timeout=3):
                raise TimeoutError("模型构造屏障未释放")
            if build_fails:
                raise RuntimeError("模型构造失败")
            return model
        finally:
            finished.set()

    case = RuntimeInjectedArgumentCase()
    service = ToolTestService(
        config_service=SingleProviderRuntimeConfig(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=[case]),
        store=ToolTestStore(root=tmp_path / ".boxteam" / "tool_tests"),
        workspace_root=tmp_path,
        asset_root=tmp_path / "assets",
        model_builder=build_model,
    )
    started = await service.start(tool_name=case.tool_name, request=ToolTestStartRequest(repetitions=2))
    closing: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        closing = asyncio.create_task(service.shutdown())
        done, _ = await asyncio.wait({closing}, timeout=0.02)
        assert not done, "构造线程尚未退出，关闭就提前完成"
        assert not finished.is_set()
        assert service._provider_locks[ModelReferenceDTO(provider_id="provider_only", model_id="general")].locked()
        if repeat_cancel:
            closing.cancel("重复取消关闭等待")
            done, _ = await asyncio.wait({closing}, timeout=0.02)
            assert not done, "重复取消遗弃了仍在运行的构造线程"
            assert service._provider_locks[ModelReferenceDTO(provider_id="provider_only", model_id="general")].locked()

        release.set()
        async with asyncio.timeout(1):
            if repeat_cancel:
                with pytest.raises(asyncio.CancelledError):
                    await closing
            else:
                await closing
        assert finished.is_set()
        assert not service._provider_locks[ModelReferenceDTO(provider_id="provider_only", model_id="general")].locked()
        assert not service._tasks
        assert len(builds) == 1, "取消后不应因构造失败而继续下一次尝试"
        assert model.bound_parameters is None, "关闭后不应继续发起模型调用"
        result = service.get(started.run_id)
        assert len(result.attempts) == int(build_fails)
        if build_fails:
            assert result.attempts[0].error == "工具测试失败: stage=model_build, type=RuntimeError"
    finally:
        release.set()
        if closing is not None:
            await asyncio.gather(closing, return_exceptions=True)
        await service.shutdown()


@pytest.mark.asyncio
async def test_tool_tests_run_models_concurrently_and_each_model_serially(
    apply_patch_test_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root, asset_root = apply_patch_test_roots
    concurrency = {
        "model_a": 0,
        "model_b": 0,
        "active": 0,
        "max_active": 0,
        "max:model_a": 0,
        "max:model_b": 0,
    }
    model_builds = {"model_a": 0, "model_b": 0}
    redacted_provider_count = 0
    redact_secrets = tool_test_service_module._redact_secrets

    def count_provider_redaction(value: object) -> object:
        nonlocal redacted_provider_count
        if isinstance(value, dict) and value.get("model_id") in {
            "model_a",
            "model_b",
        }:
            redacted_provider_count += 1
        return redact_secrets(value)

    monkeypatch.setattr(
        tool_test_service_module, "_redact_secrets", count_provider_redaction
    )

    def build_model(
        *, provider: dict[str, Any], request_overrides: dict[str, Any]
    ) -> _ConcurrentApplyPatchModel:
        assert request_overrides["temperature"] == 0.2
        provider_id = str(provider["model_id"])
        model_builds[provider_id] += 1
        return _ConcurrentApplyPatchModel(provider_id, concurrency)

    store = ToolTestStore(root=workspace_root / ".boxteam" / "tool_tests")
    read_run_calls = 0
    read_run = store.read_run

    def count_run_reads(run_id: str) -> dict[str, Any]:
        nonlocal read_run_calls
        read_run_calls += 1
        return read_run(run_id)

    monkeypatch.setattr(store, "read_run", count_run_reads)
    service = ToolTestService(
        config_service=_TwoModelConfigService(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=[create_apply_patch_cases()[0]]),
        store=store,
        workspace_root=workspace_root,
        asset_root=asset_root,
        model_builder=build_model,
    )
    started = await service.start(
        tool_name="apply_patch",
        request=ToolTestStartRequest(repetitions=2),
    )
    for _ in range(100):
        result = service.get(started.run_id)
        if result.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.01)
    else:
        raise TimeoutError("工具测试没有在预期时间内结束")

    assert result.status == "completed"
    assert result.progress == 100
    assert len(result.attempts) == 4
    assert all(attempt.passed for attempt in result.attempts)
    assert all(attempt.model_calls == 1 for attempt in result.attempts)
    assert all(attempt.reasoning_only_calls == 0 for attempt in result.attempts)
    assert [model.model_ref for model in result.models] == [ModelReferenceDTO(provider_id="shared", model_id=name) for name in ("model_a", "model_b")]
    assert {attempt.model_ref for attempt in result.attempts} == {model.model_ref for model in result.models}
    assert all(provider.success_rate == 100 for provider in result.models)
    assert all(provider.model_calls == 2 for provider in result.models)
    assert all(provider.reasoning_only_calls == 0 for provider in result.models)
    assert concurrency["max_active"] >= 2
    assert concurrency["max:model_a"] == 1
    assert concurrency["max:model_b"] == 1
    assert model_builds == {"model_a": 1, "model_b": 1}
    assert redacted_provider_count == 2
    assert read_run_calls <= 1
    assert (store.tool_dir("apply_patch") / "run.json").is_file()
    stored_attempt = next(
        attempt for attempt in result.attempts
        if attempt.model_ref.model_id == "model_a" and attempt.case_id == "apply_patch_update_single_file"
    )
    case_dir = store.attempt_dir("apply_patch", result.run_id, stored_attempt.attempt_id)
    assert (case_dir / "request.json").is_file()
    assert (case_dir / "response.json").is_file()
    assert (case_dir / "result.json").is_file()
    response_payload = json.loads(
        (case_dir / "response.json").read_text(encoding="utf-8")
    )
    request_payload = json.loads(
        (case_dir / "request.json").read_text(encoding="utf-8")
    )
    assert request_payload["provider"]["api_key"] == "***REDACTED***"
    assert request_payload["messages"][-1]["content"].startswith(
        "必须真实调用一次 apply_patch"
    )
    assert response_payload["calls"][0]["response"]["tool_calls"][0]["name"] == (
        "apply_patch"
    )


@pytest.mark.asyncio
async def test_active_run_cache_serves_copies_and_recovers_after_write_failure(
    apply_patch_test_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root, asset_root = apply_patch_test_roots
    store = ToolTestStore(root=workspace_root / ".boxteam" / "tool_tests")
    store.reset_tool("apply_patch")
    now = datetime.now(UTC)
    run = ToolTestRunDTO(
        run_id="tooltest_write_failure",
        tool_name="apply_patch",
        status="running",
        created_at=now,
        updated_at=now,
        repetitions=1,
    )
    store.write_run(run.run_id, run.model_dump(mode="json"))
    service = ToolTestService(
        config_service=SingleProviderRuntimeConfig(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=create_apply_patch_cases()[:1]),
        store=store,
        workspace_root=workspace_root,
        asset_root=asset_root,
    )
    service._active_run_states[run.run_id] = run.model_copy(deep=True)

    persisted_read_run = store.read_run
    read_run_calls = 0

    def count_run_reads(run_id: str) -> dict[str, Any]:
        nonlocal read_run_calls
        read_run_calls += 1
        return persisted_read_run(run_id)

    monkeypatch.setattr(store, "read_run", count_run_reads)

    returned_run = service.get(run.run_id)
    returned_run.progress = 90

    assert service.get(run.run_id).progress == 0
    assert read_run_calls == 0

    write_run = store.write_run
    write_attempts = 0

    def fail_first_write(run_id: str, payload: dict[str, Any]) -> None:
        nonlocal write_attempts
        write_attempts += 1
        if write_attempts == 1:
            raise OSError("模拟 run 状态写入失败")
        write_run(run_id, payload)

    monkeypatch.setattr(store, "write_run", fail_first_write)

    def increment_progress(state: ToolTestRunDTO) -> None:
        state.progress += 1

    with pytest.raises(OSError, match="模拟 run 状态写入失败"):
        await service._mutate_run(run.run_id, increment_progress)

    assert run.run_id not in service._active_run_states
    assert service.get(run.run_id).progress == 0
    assert read_run_calls == 1

    await service._mutate_run(run.run_id, increment_progress)

    assert service.get(run.run_id).progress == 1
    assert read_run_calls == 2
    assert persisted_read_run(run.run_id)["progress"] == 1


@pytest.mark.asyncio
async def test_failed_model_construction_is_retried_on_next_attempt(
    apply_patch_test_roots: tuple[Path, Path],
) -> None:
    workspace_root, asset_root = apply_patch_test_roots
    concurrency = {
        "model_a": 0,
        "active": 0,
        "max_active": 0,
        "max:model_a": 0,
    }
    model_builds = 0

    def build_model(
        *, provider: dict[str, Any], request_overrides: dict[str, Any]
    ) -> _ConcurrentApplyPatchModel:
        nonlocal model_builds
        assert request_overrides["temperature"] == 0.2
        model_builds += 1
        if model_builds == 1:
            raise RuntimeError("模型客户端暂时不可用")
        return _ConcurrentApplyPatchModel(str(provider["model_id"]), concurrency)

    store = ToolTestStore(root=workspace_root / ".boxteam" / "tool_tests")
    service = ToolTestService(
        config_service=_TwoModelConfigService(),  # type: ignore[arg-type]
        registry=ToolTestRegistry(cases=[create_apply_patch_cases()[0]]),
        store=store,
        workspace_root=workspace_root,
        asset_root=asset_root,
        model_builder=build_model,
    )
    started = await service.start(
        tool_name="apply_patch",
        request=ToolTestStartRequest(model_refs=[ModelReferenceDTO(provider_id="shared", model_id="model_a")], repetitions=2),
    )
    for _ in range(100):
        result = service.get(started.run_id)
        if result.status in {"completed", "failed"}:
            break
        await asyncio.sleep(0.01)
    else:
        raise TimeoutError("工具测试没有在预期时间内结束")

    assert result.status == "completed"
    assert model_builds == 2
    assert [attempt.status for attempt in result.attempts] == ["failed", "completed"]
    assert result.attempts[0].error == "工具测试失败: stage=model_build, type=RuntimeError"
    assert result.attempts[1].passed is True
