"""Context source delta 的正文校验、diff 与队列。"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Sequence
from typing import Literal

from app.core.text_diff import source_unified_diff
from app.domain.itemized.epoch.prefix_epoch import (
        ProviderProfileItemFrame,
        SourceFrames,
)
from app.prompting import internal_message_factory
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
        ContextSourceDelta,
        ContextSourceDescriptor,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.state import (
        SourceState,
)


def render_source_change(
    descriptor: ContextSourceDescriptor | None, revision: str, content: str,
    previous_revision: str | None, previous_content: str | None,
) -> tuple[Literal["activation", "delta"], str]:
    if descriptor is not None and revision == descriptor.inactive_revision:
        return "delta", "此来源已停止生效。此前内容仅代表当时的情况，不再作为当前指令、状态或授权。"
    if descriptor is not None and descriptor.inactive_revision is not None and (
        previous_revision == descriptor.inactive_revision or previous_content == ""
    ):
        return "activation", content
    if previous_content is None:
        return "delta", content
    render = descriptor.render_update if descriptor is not None else None
    return "delta", render(previous_content, content) if render else source_unified_diff(previous_content, content) or content


class SourceDeltaMixin:
        def _queue_source(self, state: SourceState) -> None:
            if state.latest_revision is None or state.latest_content is None:
                raise RuntimeError("Context source 缺少 latest revision/content")
            # 从未向模型发布过的空来源没有需要激活或撤销的正文。
            if state.latest_visible_committed_revision is None and not state.latest_content:
                state.pending_kind = None
                state.observed_revisions.clear()
                self._pending.pop(state.source_id, None)
                return
            if (
                state.pending_kind not in {"activation", "rebuild"}
                and state.latest_content == state.latest_visible_committed_content
            ):
                state.latest_content = state.latest_visible_committed_content
                state.pending_kind = None
                state.observed_revisions.clear()
                self._pending.pop(state.source_id, None)
                return
            # 观察只合并来源标记；中间版本不会发给模型，不提前计算其 diff。
            self._pending[state.source_id] = None

        def _build_source_delta(
            self, state: SourceState, inherited: tuple[str, str] | None = None,
        ) -> ContextSourceDelta:
            if state.latest_revision is None or state.latest_content is None:
                raise RuntimeError("Context source 缺少 latest revision/content")
            content = state.latest_content
            previous_content = state.latest_visible_committed_content
            inherited_revision = None
            kind: Literal["activation", "delta", "rebuild"] = state.pending_kind or (
                "activation" if previous_content is None else "delta"
            )
            if inherited is not None and inherited[0] != state.latest_revision:
                inherited_revision, previous_content = inherited
                kind = "delta"
            if kind != "rebuild" and state.source_kind == "csm_protocol":
                content = internal_message_factory.build(kind="csm_protocol_update", control=content).content
            elif kind == "delta":
                kind, content = render_source_change(
                    state.descriptor, state.latest_revision, content, inherited_revision or state.latest_visible_committed_revision, previous_content,
                )
            update_key = None
            if inherited_revision is not None:
                assert self._owner is not None
                update_key = f"{self._owner.thread_id}:{state.control_revision}"
            elif state.descriptor is not None and state.descriptor.replaces_retained_history:
                update_key = f"{state.selection_sequence}:{state.control_revision}"
            return ContextSourceDelta(
                source_id=state.source_id,
                source_name=state.name,
                source_kind=state.source_kind,
                revision=state.latest_revision,
                previous_revision=(
                    state.latest_visible_committed_revision
                ),
                content=content,
                content_hash=source_content_hash(content),
                observation_provenance=tuple(state.observed_revisions),
                kind=kind,
                selection_sequence=state.selection_sequence,
                control_revision=state.control_revision,
                update_key=update_key,
                inherited_base=inherited if inherited_revision is not None else None,
            )


def index_source_frames(
    frames: Sequence[ProviderProfileItemFrame], source_ids: Collection[str],
) -> dict[str, SourceFrames]:
    result: dict[str, SourceFrames] = {}
    for frame in frames:
        for ref in frame.item_refs:
            identity = ref.source_identity
            if identity is not None and identity in source_ids:
                result.setdefault(identity, []).append((frame, ref))
    return result


def _adopt_restored_baseline(
    state: SourceState,
    content: str,
    revision: str,
) -> bool:
    """重启恢复后的首帧：同一 revision 只重建 diff 基准，不重复注入。

    只作用于刚从持久化控制状态恢复、还没有内存正文的 registration；
    untracked 状态在 ``observe`` 之前就被拦截，因此不会走到这里。
    """
    if (
        state.latest_visible_committed_revision is None
        or state.latest_visible_committed_revision != revision
        or state.latest_revision != revision
        or state.latest_visible_committed_content is not None
        or state.latest_content is not None
        or state.pending_kind is not None
    ):
        return False
    state.latest_visible_committed_content = content
    state.latest_content = content
    return True


def source_content_hash(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


__all__ = [
        "SourceDeltaMixin",
        "_adopt_restored_baseline",
        "index_source_frames",
        "source_content_hash",
]
