from __future__ import annotations

from dataclasses import dataclass, field, replace
from threading import Lock
from typing import Literal

import httpx

from .assets import Interaction, ModelStreamCassette, load_cassette
from .context import current_model_call_identity
from .errors import ModelStreamMatchError
from .matcher import SemanticRequest, StrictRequestMatcher, request_summary
from .references import bind_tool_arguments

ReplayPolicyName = Literal["request_reusable", "call_identity", "semantic"]


@dataclass(slots=True)
class ReplayCoordinator:
    cassette: ModelStreamCassette
    scenario_id: str
    policy: ReplayPolicyName
    matcher: StrictRequestMatcher = field(default_factory=StrictRequestMatcher)
    _hit_counts: dict[int, int] = field(default_factory=dict)
    _owners: dict[tuple[str, str], str] = field(default_factory=dict)
    _calls: set[str] = field(default_factory=set)
    _steps: dict[str, int] = field(default_factory=dict)
    _lock: Lock = field(default_factory=Lock)

    def select(self, request: httpx.Request, semantic: SemanticRequest | None = None) -> Interaction:
        if self.policy == "semantic":
            if semantic is None:
                raise ModelStreamMatchError("缺少自动回放调用身份")
            with self._lock:
                return self._select_semantic(semantic)
        if self.policy == "request_reusable":
            interaction = self.matcher.require_one(self.cassette, request, scenario_id=self.scenario_id)
        else:
            identity = current_model_call_identity()
            with self._lock:
                if self.cassette.path is not None:
                    self.cassette = load_cassette(self.cassette.path, previous=self.cassette)
                cassette = self.cassette
            matches = tuple(
                entry
                for entry in self.matcher.matching_interactions(
                    cassette,
                    request,
                )
                if entry.identity == identity
            )
            if len(matches) != 1:
                raise ModelStreamMatchError(
                    "模型 stream call_identity 未唯一匹配: "
                    f"scenario={self.scenario_id!r}, identity={identity.to_dict()!r}, "
                    f"asset={self.cassette.path or '<memory>'!s}, matched={[entry.index for entry in matches]!r}, "
                    f"actual_keys={request_summary(request).body_keys!r}"
                )
            interaction = matches[0]
        self._hit_counts[interaction.index] = self._hit_counts.get(interaction.index, 0) + 1
        return interaction

    def _select_semantic(self, actual: SemanticRequest) -> Interaction:
        identity = actual.identity
        if identity.model_call_id in self._calls:
            raise ModelStreamMatchError("自动回放重复 model_call_id")
        owner = (identity.session_id, identity.thread_id)
        sequence = self._owners.get(owner)
        candidates = []
        differences: set[str] = set()
        for item in self.cassette.interactions:
            step = item.replay
            if step is None or item.index in self._hit_counts:
                continue
            if sequence is None and step.sequence_id in self._owners.values():
                continue
            if sequence is not None and step.sequence_id != sequence:
                continue
            if step.step != self._steps.get(step.sequence_id, 0):
                continue
            expected = item.request.match
            if all(expected.get(key) == value for key, value in actual.match.items()):
                candidates.append(item)
            else:
                for key, value in actual.match["semantic_sha256"].items():
                    if expected.get("semantic_sha256", {}).get(key) != value:
                        differences.add(key)
        if len(candidates) != 1:
            raise ModelStreamMatchError(
                f"场景 {self.scenario_id} 未唯一匹配，候选数 {len(candidates)}，"
                f"差异字段 {sorted(differences) or ['purpose/step']}"
            )
        item = candidates[0]
        frames = bind_tool_arguments(item.response.frames, actual.references, item.request.match["references"])
        self._owners[owner] = item.replay.sequence_id
        self._steps[item.replay.sequence_id] = item.replay.step + 1
        self._calls.add(identity.model_call_id)
        self._hit_counts[item.index] = 1
        return replace(item, response=replace(item.response, frames=frames))

    def hit_count(self, interaction_index: int) -> int:
        return self._hit_counts.get(interaction_index, 0)

    def hit_counts(self) -> dict[int, int]:
        return dict(self._hit_counts)
