"""通过本机访问第三台 Gateway 的显式授权快照。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast


@dataclass(frozen=True, slots=True)
class TransitRule:
    effect: Literal["allow", "deny"]
    origin_gateway_id: str | None = None
    principal_ref: str | None = None


@dataclass(frozen=True, slots=True)
class FederationPolicySnapshot:
    revision: int
    rules: tuple[TransitRule, ...]

    def allows_transit(self, *, origin_gateway_id: str, principal_ref: str) -> bool:
        allowed = False
        for rule in self.rules:
            if rule.origin_gateway_id not in (None, origin_gateway_id):
                continue
            if rule.principal_ref not in (None, principal_ref):
                continue
            if rule.effect == "deny":
                allowed = False
            elif rule.principal_ref == principal_ref:
                allowed = True
        return allowed


def normalize_policy(raw: Mapping[str, object] | None, *, revision: int = 0) -> FederationPolicySnapshot:
    payload = dict(raw or {})
    if payload.keys() - {"rules"}:
        raise ValueError("permissions.federation 仅支持第三台 Gateway 的中继规则")
    raw_rules = payload.get("rules", [])
    if not isinstance(raw_rules, list):
        raise TypeError("permissions.federation.rules 必须是数组")
    rules: list[TransitRule] = []
    for item in raw_rules:
        if not isinstance(item, Mapping) or item.get("capability") != "transit":
            raise ValueError("permissions.federation.rules 只允许 transit")
        effect = item.get("effect", "deny")
        if effect not in ("allow", "deny"):
            raise ValueError(f"联邦中继 effect 非法: {effect!r}")
        origin = item.get("origin_gateway_id")
        principal = item.get("principal_ref")
        for name, value in (("origin_gateway_id", origin), ("principal_ref", principal)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"联邦中继 {name} 必须是非空字符串或 null")
        rules.append(TransitRule(effect, cast(str | None, origin), cast(str | None, principal)))
    return FederationPolicySnapshot(revision, tuple(rules))


class FederationPolicyStore:
    """Gateway 按配置提交原子替换中继策略。"""

    def __init__(self, *, initial: Mapping[str, object] | None = None) -> None:
        self._snapshot = normalize_policy(initial)

    @property
    def snapshot(self) -> FederationPolicySnapshot:
        return self._snapshot

    def publish(self, raw: Mapping[str, object]) -> FederationPolicySnapshot:
        self._snapshot = normalize_policy(raw, revision=self._snapshot.revision + 1)
        return self._snapshot
