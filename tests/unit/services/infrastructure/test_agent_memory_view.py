"""模型可见记忆以库和条目为身份，共用一次预算。"""

import json
from dataclasses import replace

import pytest

from app.domain.itemized.epoch.prefix_epoch import (
    AppendedItemRef,
    ProviderProfileItemFrame,
)
from app.domain.itemized.epoch.source_protocol import (
    CURRENT_SOURCE_PROTOCOL_VERSION,
    SourceModelBlock,
    render_source_blocks,
)
from app.schemas.internal_v2.agent_memory import MemoryTarget
from app.services.infrastructure.agent_memory.store import MemoryView, PublishedMemory
from app.services.infrastructure.agent_memory.view import combine_memory_views
from app.services.infrastructure.rollout_context.runtime.context_sources.agent_memory import (
    memory_is_current,
)


@pytest.fixture
def targets():
    return (
        MemoryTarget(gateway_id="gateway_" + "a" * 32, workspace_id="01a298b2-bc0a-7d70-9c72-1e6f378cd2cc"),
        MemoryTarget(gateway_id="gateway_" + "b" * 32, connection_id="route-1"),
    )


def test_equal_ids_keep_both_owners_and_only_content_affects_revision(targets):
    project, home = targets
    local = MemoryView("local", (PublishedMemory("same", "约定", 1),))
    personal = MemoryView("remote", (PublishedMemory("same", "偏好", 2),))
    view = combine_memory_views(local, project, personal, home)
    assert [entry.identity for entry in view.entries] == [
        f"{home.gateway_id}//same", f"{project.gateway_id}/{project.workspace_id}/same",
    ]
    changed = replace(personal, entries=(replace(personal.entries[0], version=3),))
    rebound = combine_memory_views(local, project, changed, home.model_copy(update={"connection_id": "route-2"}))
    assert rebound.revision == view.revision
    assert rebound.entries[0].version == 3
    assert rebound.entries[0].target.connection_id == "route-2"
    block = SourceModelBlock("agent-memory", "长期记忆", "agent_memory", "activate", "full", "tracked",
                             "tail_only", json.dumps({entry.identity: entry.text for entry in view.entries}))
    frame = ProviderProfileItemFrame(
        1, "chat", "user", "text", render_source_blocks((block,)),
        (AppendedItemRef("source_item", "f", "agent-memory", view.revision, "tracked"),),
        CURRENT_SOURCE_PROTOCOL_VERSION,
    )
    extended = replace(local, entries=(*local.entries, PublishedMemory("new", "新增", 1)))
    assert memory_is_current((frame,), combine_memory_views(extended, project, personal, home))
    for current in (
        combine_memory_views(local, project, None, None),
        combine_memory_views(local, project, personal, MemoryTarget(gateway_id="gateway_" + "c" * 32)),
        combine_memory_views(local, project, replace(personal, entries=(PublishedMemory("same", "更正", 3),)), home),
    ):
        assert not memory_is_current((frame,), current)


@pytest.mark.parametrize("body", ["短", "长" * 682 + "ab"])
def test_two_libraries_share_one_ordered_utf8_budget(targets, body):
    project, home = targets
    libraries = [MemoryView(str(i), tuple(PublishedMemory(f"{n:02}", body, 1) for n in range(i, 64, 2)))
                 for i in range(2)]
    view = combine_memory_views(libraries[0], project, libraries[1], home)
    size = sum(len(entry.identity.encode()) + len(entry.text.encode()) for entry in view.entries)
    assert size <= 16384
    assert len(view.entries) == (32 if body == "短" else 7)
    assert [entry.memory_id for entry in view.entries] == [f"{n:02}" for n in range(len(view.entries))]
    assert combine_memory_views(libraries[0], project, libraries[1], home) == view


def test_reject_invalid_personal_view(targets):
    project, home = targets
    empty = MemoryView("empty", ())
    bad = MemoryView("bad", (PublishedMemory("a", "长" * 683, 1),))
    with pytest.raises(ValueError, match="无效正文"):
        combine_memory_views(empty, project, bad, home)
    with pytest.raises(ValueError, match="来源不匹配"):
        combine_memory_views(empty, project, empty, project)
