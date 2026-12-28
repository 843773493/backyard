"""冻结资源的正文沿正常 CSM 观察和封存路径采用。"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial

from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.resource_activation import (
    ResourceActivationSnapshotRef,
    ResourceProvenanceRef,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_control_state import (
    ContextSourceRebuildState,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    ContextSourceDescriptor,
)

ReadActivationPayload = Callable[[ResourceActivationSnapshotRef, ResourceProvenanceRef], object]
ReadAppliedSource = Callable[[ContextSourceDescriptor, str | None], tuple[str, object] | None]
ABSENT_SOURCE = ("", sha256_jcs({"content": ""}))


def contributed_resource_ids(snapshot: ContextAssemblySnapshot, kinds: frozenset[str]) -> frozenset[str]:
    """选入封存的资源身份，包括已用空修订结清的历史来源。"""
    return frozenset(source.source_binding.source_ref for source in snapshot.selected_contributions
                     if source.source_kind in kinds and source.source_binding is not None)


def sealed_resource_revisions(snapshot: ContextAssemblySnapshot, ids: frozenset[str]) -> dict[str, str]:
    """按实际发送顺序定位来源最后一次生效或撤回的版本。"""
    seal = snapshot.seal_binding
    if not ids or seal is None:
        return {}
    revisions = {source.source_identity: source.revision for source in seal.root.sources
                 if source.source_identity in ids} if seal.root is not None else {}
    revisions.update((ref.source_identity, ref.source_revision) for frame in seal.prefix.state.source_frames
                     for ref in frame.item_refs if ref.source_identity in ids and ref.source_revision is not None)
    return revisions


def sealed_resource_source_ids(snapshot: ContextAssemblySnapshot, kinds: frozenset[str]) -> frozenset[str]:
    """只对仍在生效的来源复查当前访问权。"""
    revisions = sealed_resource_revisions(snapshot, contributed_resource_ids(snapshot, kinds))
    return frozenset(source for source, revision in revisions.items() if revision != ABSENT_SOURCE[1])


@dataclass(frozen=True, slots=True)
class FrozenResourceContextSource:
    descriptor: ContextSourceDescriptor
    read_content: Callable[[object], str]

    def read(
        self, activation: ResourceActivationSnapshotRef, read_payload: ReadActivationPayload,
    ) -> tuple[str, str]:
        for binding in activation.bindings:
            if binding.resource_id == self.descriptor.internal_locator:
                return self.read_content(read_payload(activation, binding)), binding.revision
        return ABSENT_SOURCE


@dataclass(frozen=True, slots=True)
class FrozenResourceContextFamily:
    """一个贡献发布的多个冻结来源，资源 ID 同时是 CSM 来源 ID。"""

    source_kind: str
    describe: Callable[[str], ContextSourceDescriptor]
    read_content: Callable[[object], str]

    def select(
        self, activation: ResourceActivationSnapshotRef, known_source_ids: tuple[str, ...],
        visible_resource_ids: frozenset[str], read_payload: ReadActivationPayload,
    ) -> tuple[tuple[FrozenResourceContextSource, tuple[str, str]], ...]:
        active = {binding.resource_id: binding for binding in activation.bindings
                  if binding.resource_kind == self.source_kind and binding.resource_id in visible_resource_ids}
        result = []
        for source_id in sorted(active.keys() | set(known_source_ids)):
            source = FrozenResourceContextSource(self.describe(source_id), self.read_content)
            binding = active.get(source_id)
            frozen = ABSENT_SOURCE if binding is None else (
                self.read_content(read_payload(activation, binding)), binding.revision,
            )
            result.append((source, frozen))
        return tuple(result)


def install_frozen_resource_sources(
    manager: ContextSourceManager,
    sources: tuple[tuple[FrozenResourceContextSource, tuple[str, str]], ...],
    read_committed_source: ReadAppliedSource,
    *,
    rebuild: ContextSourceRebuildState | None,
    fork_history: ContextAssemblySnapshot | None,
    families: tuple[FrozenResourceContextFamily, ...],
) -> dict[str, tuple[str, str]]:
    active = [(source, content, revision) for source, (content, revision) in sources
              if content or manager.has_source(source.descriptor.source_id)]
    inherited = {}
    if fork_history is not None:
        # 只读获准复制的本地切点。未在目标激活的来源用空修订结清，不向原团队查询现状。
        current = {source.descriptor.source_id for source, _, _ in active}
        for family in families:
            identities = sealed_resource_source_ids(fork_history, frozenset({family.source_kind}))
            for identity in sorted(identities - current):
                descriptor = family.describe(identity)
                prior = read_committed_source(descriptor, None)
                if prior is not None:
                    inherited[identity] = (prior[0], family.read_content(prior[1]))
                    active.append((FrozenResourceContextSource(descriptor, family.read_content), *ABSENT_SOURCE))
    if not active:
        return {}
    manager.register(*(replace(source.descriptor, inactive_revision=ABSENT_SOURCE[1]) for source, _, _ in active),
                     tracking_status="tracked", rebuild=rebuild)

    def read_committed_content(
        source: FrozenResourceContextSource, content: str, revision: str, applied_revision: str,
    ) -> str | None:
        if revision == applied_revision:
            return content

        if applied_revision == ABSENT_SOURCE[1]:
            return ""
        prior = read_committed_source(source.descriptor, applied_revision)
        return None if prior is None else source.read_content(prior[1])

    for source, content, revision in active:
        source_id = source.descriptor.source_id
        if rebuild is None and content:
            manager.restore_committed_baseline(source_id, partial(read_committed_content, source, content, revision))
        manager.observe(source_id, content, revision=revision, rebuild=rebuild).require_tracked()
    return inherited
