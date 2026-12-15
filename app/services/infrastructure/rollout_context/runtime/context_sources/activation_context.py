"""冻结资源的正文沿正常 CSM 观察和封存路径采用。"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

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
        return "", sha256_jcs({"content": ""})


def install_frozen_resource_sources(
    manager: ContextSourceManager,
    sources: tuple[tuple[FrozenResourceContextSource, tuple[str, str]], ...],
    read_payload: ReadActivationPayload,
    read_committed_activation: Callable[[], ResourceActivationSnapshotRef],
    *,
    rebuild: ContextSourceRebuildState | None,
) -> None:
    active = tuple((source, content, revision) for source, (content, revision) in sources
                   if content or manager.has_source(source.descriptor.source_id))
    if not active:
        return
    manager.register(*(source.descriptor for source, _, _ in active), tracking_status="tracked", rebuild=rebuild)

    def read_committed_content(
        source: FrozenResourceContextSource, content: str, revision: str, applied_revision: str,
    ) -> str:
        if revision == applied_revision:
            return content
        prior, prior_revision = source.read(read_committed_activation(), read_payload)
        if prior_revision != applied_revision:
            raise RuntimeError("resource-activation-snapshot-conflict: 已采用版本与封存资源不一致: "
                               + source.descriptor.source_id)
        return prior

    for source, content, revision in active:
        source_id = source.descriptor.source_id
        manager.restore_committed_baseline(source_id, partial(read_committed_content, source, content, revision))
        manager.observe(source_id, content, revision=revision, rebuild=rebuild).require_tracked()
