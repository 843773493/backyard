"""设置草稿只暴露稳定字段引用和脱敏的参数错误。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agents.tools.settings import SettingsChange, create_preview_settings_tool
from app.services.infrastructure.config.assisted_settings import _projection
from app.services.infrastructure.config.assisted_settings_drafts import (
    SettingsDraft,
    remove_settings_field,
)


def test_draft_fields_show_null_and_redact_prompt_without_inventing_missing_fields() -> None:
    draft = SettingsDraft("a" * 32, ("s", "t", "a", "g", "w"), "baseline", 1, {
        "agents": {"writer": {"system_prompt": "private prompt marker", "name": None}},
    })

    fields = {item["path"]: item["value"] for item in draft.fields()}
    assert fields["agents/writer/name"] is None
    assert fields["agents/writer/system_prompt"]["length"] == len("private prompt marker")
    assert len(fields["agents/writer/system_prompt"]["digest"]) == 64
    assert "agents/writer/model_plan_id" not in fields
    assert "private prompt marker" not in repr(fields)


def test_draft_model_and_fallback_undo_use_stable_identities() -> None:
    change = {
        "models": [
            {"provider_id": "primary", "model_id": "one", "model": "model-one"},
            {"provider_id": "primary", "model_id": "two", "model": "model-two"},
        ],
        "model_plans": {"default": {"fallbacks": [
            {"provider_id": "primary", "model_id": "one"},
            {"provider_id": "primary", "model_id": "two"},
        ]}},
    }
    draft = SettingsDraft("b" * 32, ("s", "t", "a", "g", "w"), "baseline", 1, change)
    paths = {item["path"] for item in draft.fields()}
    assert "models/primary/one/model" in paths and "models/primary/two/model" in paths
    assert "model_plans/default/fallbacks/primary/one/reference" in paths

    without_model = remove_settings_field(change, "models/primary/one/model")
    assert [(item["provider_id"], item["model_id"]) for item in without_model["models"]] == [("primary", "two")]
    without_fallback = remove_settings_field(change, "model_plans/default/fallbacks/primary/one/reference")
    assert without_fallback["model_plans"]["default"]["fallbacks"] == [{"provider_id": "primary", "model_id": "two"}]
    with pytest.raises(ValueError, match="草稿字段不存在"):
        remove_settings_field(change, "models/primary/not-present/model")


def test_source_and_effective_projection_keep_inheritance_and_masking_distinct() -> None:
    paths = {
        ("agents", "writer", "instructions", "system_prompt"): "replacement prompt marker",
        ("agents", "writer", "model_plan_id"): "default",
    }
    source = {"agents": {"writer": {"instructions": {"system_prompt": "replacement prompt marker"}}}}
    effective = {"agents": {"writer": {
        "instructions": {"system_prompt": "replacement prompt marker"}, "model_plan_id": "default",
    }}}
    source_projection = _projection(source, paths, source=True)
    effective_projection = _projection(effective, paths, source=False)
    assert source_projection["agents/writer/instructions/system_prompt"]["length"] == len("replacement prompt marker")
    assert "agents/writer/model_plan_id" not in source_projection
    assert effective_projection["agents/writer/model_plan_id"] == "default"
    assert "replacement prompt marker" not in repr((source_projection, effective_projection))


def test_preview_projection_keeps_explicit_null_distinct_from_removed_override() -> None:
    paths = {
        ("agents", "writer", "model_plan_id"): None,
        ("agents", "writer", "name"): None,
    }
    source = {"agents": {"writer": {"model_plan_id": None}}}
    effective = {"agents": {"writer": {"model_plan_id": None, "name": "Writer"}}}

    source_projection = _projection(source, paths, source=True)
    effective_projection = _projection(effective, paths, source=False)

    assert source_projection == {"agents/writer/model_plan_id": None}
    assert effective_projection == {"agents/writer/model_plan_id": None, "agents/writer/name": "Writer"}


@pytest.mark.asyncio
async def test_draft_validation_error_does_not_echo_private_input() -> None:
    marker = "private-schema-value-marker"

    class Session:
        async def run(self, _name: str, arguments: dict, _context: object) -> dict:
            SettingsChange.model_validate(arguments["draft_change"])
            return {}

    context = SimpleNamespace(settings_session=Session())
    result = await create_preview_settings_tool(context).ainvoke({
        "draft_action": "stage",
        "draft_change": {"providers": {"sample": {"name": "sample", "api_key": marker}}},
    })
    assert result["reason"] == "invalid_setting"
    assert marker not in str(result)
    assert "校验" in result["message"]


@pytest.mark.asyncio
async def test_nested_draft_action_is_rejected_without_creating_draft() -> None:
    from app.agents.tools.settings import SettingsSession, SettingsToolError
    from app.services.infrastructure.config.assisted_settings import WORKSPACE_SOURCE

    session = SettingsSession(SimpleNamespace(), "writer", SimpleNamespace())
    document = SimpleNamespace(source_baseline={}, active_revision="r1", active_digest="d1",
                               source_key=WORKSPACE_SOURCE, writable=True, workspace_id="workspace")
    admission = SimpleNamespace(session_id="session", thread_id="thread", execution_id="execution")
    arguments = {"draft_action": "stage", "draft_change": {
        "draft_action": "stage", "draft_change": {"models": [
            {"provider_id": "primary", "model_id": "nested", "model": "nested-model"},
        ]},
    }}
    with pytest.raises(SettingsToolError, match="独立动作和嵌套草稿不能进入配置草稿") as failure:
        await session._run_draft(arguments, document, admission, "gateway", lambda _: True)
    assert failure.value.reason == "independent_action_not_draftable"
    assert session.draft is None


@pytest.mark.asyncio
async def test_finalize_rejects_draft_when_source_baseline_changed() -> None:
    from app.agents.tools.settings import SettingsSession, SettingsToolError
    from app.core.config_sources import config_revision
    from app.services.infrastructure.config.assisted_settings import WORKSPACE_SOURCE

    session = SettingsSession(SimpleNamespace(), "writer", SimpleNamespace())
    binding = ("session", "thread", "writer", "gateway", "workspace")
    session.draft = SettingsDraft("d" * 32, binding, "old-baseline", 1,
                                  {"model_plans": {"default": {"name": "candidate"}}})
    document = SimpleNamespace(source_baseline={}, active_revision="new-revision", active_digest="new-digest",
                               source_key=WORKSPACE_SOURCE, writable=True, workspace_id="workspace",
                               effective={"llm": {"model_plans": {}}})
    admission = SimpleNamespace(session_id="session", thread_id="thread", execution_id="execution")
    baseline = config_revision({"source_baseline": {}, "active_revision": "new-revision",
                                "active_digest": "new-digest"})

    with pytest.raises(SettingsToolError, match="来源 .* 已变化") as failure:
        await session._run_draft({"draft_action": "finalize", "draft_id": "d" * 32,
                                  "draft_revision": 1}, document, admission, "gateway", lambda _: True)

    assert failure.value.reason == "source_baseline_conflict"
    assert session.draft is not None
    assert session.draft.baseline != baseline
    assert session.pending is None
    assert session.finalized_draft is None


@pytest.mark.asyncio
async def test_draft_lives_with_reused_thread_runtime_and_is_released_on_rebuild() -> None:
    from app.agents.tools.settings import SettingsSession
    from app.domain.itemized.execution_admission import ExecutionAdmission
    from app.domain.itemized.mutation_intents import MutationIntentOwner
    from app.services.orchestration.thread_residency import ThreadResidencyTracker

    tracker = ThreadResidencyTracker()
    builds = 0

    def build(_session_id: str, _thread_id: str, _scope: object) -> SimpleNamespace:
        nonlocal builds
        builds += 1
        session = SettingsSession(SimpleNamespace(), "writer", SimpleNamespace())
        return SimpleNamespace(settings_session=session)

    def admission(execution_id: str) -> ExecutionAdmission:
        return ExecutionAdmission(
            session_id="session", thread_id="thread", execution_id=execution_id,
            job_id=f"job-{execution_id}", admission_idempotency_key=f"admission-{execution_id}",
            execution_origin="turn", turn_id=f"turn-{execution_id}",
        )

    owner = MutationIntentOwner("session", "thread")
    first = await tracker.acquire(owner, admission("first"), "generation-one", build)
    first_session = first.runtime.settings_session
    first_session.draft = SettingsDraft(
        "c" * 32, ("session", "thread", "writer", "gateway", "workspace"),
        "baseline", 1, {"model_plans": {"default": {"name": "runtime draft"}}},
    )
    first.release()

    reused = await tracker.acquire(owner, admission("next-turn"), "generation-one", build)
    assert reused.runtime.settings_session is first_session
    assert reused.runtime.settings_session.draft.draft_id == "c" * 32
    reused.release()

    rebuilt = await tracker.acquire(owner, admission("new-generation"), "generation-two", build)
    assert rebuilt.runtime.settings_session is not first_session
    assert rebuilt.runtime.settings_session.draft is None
    assert builds == 2
    rebuilt.release()
