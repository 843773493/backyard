"""将记忆 owner 的受众视图作为普通 Thread 的 CSM 数据来源。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

from app.domain.itemized.epoch.prefix_epoch import ProviderProfileItemFrame
from app.domain.itemized.epoch.source_protocol import parse_source_blocks
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.agent_memory.view import EMPTY_MEMORY_VIEW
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
    from app.services.infrastructure.agent_memory.view import CombinedMemoryView

_UNAVAILABLE = "暂时不可用"
_STOPPED = "已停止生效"


def _memory_update(previous: str, current: str) -> str:
    before, after = json.loads(previous), json.loads(current)
    old_unavailable = before.pop(_UNAVAILABLE, ())
    unavailable = after.pop(_UNAVAILABLE, ())
    removed = sorted((before.keys() | set(old_unavailable)) - after.keys() - set(unavailable))
    if not removed and not unavailable:
        return current
    # 仅撤回时复用原正文。同一轮有新增或更正时，完整替换也须点明哪些旧条目停止生效。
    update = {"仍有效": list(after)} if all(before.get(key) == value for key, value in after.items()) else after
    if removed:
        update[_STOPPED] = removed
    if unavailable:
        update[_UNAVAILABLE] = unavailable
    return json.dumps(update, ensure_ascii=False)


MEMORY_CONTEXT_SOURCE = ContextSourceDescriptor(
    source_id="agent-memory",
    source_kind="agent_memory",
    name="长期记忆",
    description="当前工作区获准读取的长期偏好、约定与经验",
    internal_locator="agent-memory",
    replaces_retained_history=True,
    inactive_revision=EMPTY_MEMORY_VIEW.revision, render_update=_memory_update, read_frozen="special",
)


def install_memory_context_source(
    manager: ContextSourceManager, view: CombinedMemoryView, rebuild: ContextSourceRebuildState | None,
    frames: Sequence[ProviderProfileItemFrame] = (),
) -> None:
    descriptor = MEMORY_CONTEXT_SOURCE
    if not view.entries and not manager.has_source(descriptor.source_id):
        return
    manager.register(descriptor, tracking_status="tracked", rebuild=rebuild)
    current: dict[str, str | list[str]] = {entry.identity: entry.text for entry in view.entries}
    content = json.dumps(current, ensure_ascii=False) if current else ""
    revision = view.revision
    if rebuild is None:
        def read_prior(revision: str) -> str | None:
            if revision == view.revision:
                return content
            if revision == EMPTY_MEMORY_VIEW.revision:
                return ""
            entries = _memory_entries(frames, revision)
            return json.dumps(entries, ensure_ascii=False)

        prior = manager.restore_committed_baseline(descriptor.source_id, read_prior)
        if prior and (view.unavailable_personal is None or view.unavailable_personal):
            # 仅说明原切点已经采用的身份。失联或旧写入回执不能撤回个人条目，
            # 也不能把受限正文复制到新帧。已经失联的条目在重开后仍沿用同一状态。
            previous = json.loads(prior)
            known = set(previous.pop(_UNAVAILABLE, ())) | previous.keys()
            blocked = sorted(key for key in known if "//" in key and (
                view.unavailable_personal is None or key in view.unavailable_personal
            ))
            if blocked:
                current[_UNAVAILABLE] = blocked
                revision = sha256_jcs(current)
                content = json.dumps(current, ensure_ascii=False)
    manager.observe(descriptor.source_id, content, revision=revision, rebuild=rebuild).require_tracked()


def _memory_entries(frames: Sequence[ProviderProfileItemFrame], revision: str) -> dict[str, str | list[str]]:
    """局部停用只需最后的有效名单和最近一份完整基准，不重放中间变化。"""
    active = None
    unavailable = None
    for frame in reversed(frames):
        if not any(ref.source_identity == MEMORY_CONTEXT_SOURCE.source_id for ref in frame.item_refs):
            continue
        block, = (part for part in parse_source_blocks(frame.content, expected_version=frame.source_protocol)
                  if part.source_identity == MEMORY_CONTEXT_SOURCE.source_id)
        entries = json.loads(block.body)
        # 停用说明是本次变化的回执，不属于当前有效集合或它的版本摘要。
        entries.pop(_STOPPED, None)
        if "仍有效" in entries:
            if active is None:
                active = entries["仍有效"]
                unavailable = entries.get(_UNAVAILABLE)
            continue
        if active is not None:
            entries = {key: entries[key] for key in active}
            if unavailable:
                entries[_UNAVAILABLE] = unavailable
        if sha256_jcs(entries) == revision:
            return entries
        break
    raise ValueError("source-cut-frontier-conflict: 记忆基准与切点版本不一致")


def memory_is_current(frames: Sequence[ProviderProfileItemFrame], view: CombinedMemoryView) -> bool:
    """只核对已选前缀最后生效的集合，新增条目不改变原请求资格。"""
    revision = next((ref.source_revision for frame in reversed(frames) for ref in frame.item_refs
                     if ref.source_identity == MEMORY_CONTEXT_SOURCE.source_id), None)
    if revision is None:
        raise ValueError("source-mismatch: 封存记忆缺少来源帧")
    if revision in {view.revision, EMPTY_MEMORY_VIEW.revision}:
        return True
    current = {entry.identity: entry.text for entry in view.entries}
    selected = _memory_entries(frames, revision)
    selected.pop(_UNAVAILABLE, None)
    return all(current.get(key) == text for key, text in selected.items())
