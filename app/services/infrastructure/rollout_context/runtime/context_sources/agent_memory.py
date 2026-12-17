"""将记忆 owner 的受众视图作为普通 Thread 的 CSM 数据来源。"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING

from app.domain.itemized.epoch.prefix_epoch import ProviderProfileItemFrame
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

if TYPE_CHECKING:
    from app.services.infrastructure.agent_memory.store import MemoryView

MEMORY_CONTEXT_SOURCE = ContextSourceDescriptor(
    source_id="agent-memory",
    source_kind="agent_memory",
    name="长期记忆",
    description="当前工作区获准读取的长期偏好、约定与经验",
    internal_locator="agent-memory",
    replaces_retained_history=True,
    full_updates=True,
)


def install_memory_context_source(
    manager: ContextSourceManager, view: MemoryView, rebuild: ContextSourceRebuildState | None,
) -> None:
    descriptor = MEMORY_CONTEXT_SOURCE
    if not view.entries and not manager.has_source(descriptor.source_id):
        return
    manager.register(descriptor, tracking_status="tracked", rebuild=rebuild)
    content = json.dumps({entry.memory_id: entry.text for entry in view.entries}, ensure_ascii=False) if view.entries else ""
    manager.observe(descriptor.source_id, content, revision=view.revision, rebuild=rebuild).require_tracked()


def withdrawn_memory_frame_refs(
    frames: Iterable[ProviderProfileItemFrame], view: MemoryView,
) -> frozenset[tuple[str, str]]:
    """比对待发送的完整条目。新增条目不会撤回已发送的内容。"""
    effective = {entry.memory_id: entry.text for entry in view.entries}
    withdrawn = set()
    for frame in frames:
        for ref in frame.item_refs:
            if ref.source_identity != MEMORY_CONTEXT_SOURCE.source_id or ref.source_revision == view.revision:
                continue
            assert frame.source_protocol is not None and ref.source_revision is not None
            block, = (part for part in parse_source_blocks(frame.content, expected_version=frame.source_protocol)
                      if part.source_identity == ref.source_identity)
            assert block.representation == "full"
            if any(
                effective.get(memory_id) != content for memory_id, content in json.loads(block.body or "{}").items()
            ):
                withdrawn.add((ref.ref_id, ref.source_revision))
    return frozenset(withdrawn)
