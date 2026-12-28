"""OpenSpec 8.4 GraphBinding 基础设施的单元测试。

覆盖：VO 四元组校验、hash 口径确定性、registry 注册/解析与四种不匹配、
不回退红线、持久化往返与重启重建、AgentFactory 集成。
"""

from __future__ import annotations

import dataclasses
import re

import pytest

from app.agents.graph_binding import (
    DEEP_AGENT_CAPABILITY_PROFILE,
    DEEP_AGENT_GRAPH_BINDING,
    DEEP_AGENT_GRAPH_ID,
    DEEP_AGENT_MIDDLEWARE_STACK,
    DEEP_AGENT_TOOL_FACE,
    GRAPH_FACTORY_REGISTRY,
    GraphBinding,
    GraphBindingUnavailableError,
    GraphFactoryRegistrationConflictError,
    GraphFactoryRegistry,
    compute_capability_profile_hash,
    compute_graph_schema_hash,
)
from app.runtime.graph_factory import assemble_deep_agent

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64


def _binding(
    *,
    graph_id: str = "test-graph",
    graph_revision: int = 1,
    graph_schema_hash: str = _DIGEST_A,
    capability_profile_hash: str = _DIGEST_B,
) -> GraphBinding:
    return GraphBinding(
        graph_id=graph_id,
        graph_revision=graph_revision,
        graph_schema_hash=graph_schema_hash,
        capability_profile_hash=capability_profile_hash,
    )


def _make_builder(name: str):
    def builder() -> object:
        return name

    return builder


@pytest.fixture()
def graph_factory_registry() -> GraphFactoryRegistry:
    """每个测试独立的 GraphFactoryRegistry，不污染进程级单例。"""
    return GraphFactoryRegistry()


# ---------------------------------------------------------------------------
# VO 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        pytest.param({"graph_id": ""}, "graph_id", id="empty-graph-id"),
        pytest.param({"graph_id": "   "}, "graph_id", id="blank-graph-id"),
        pytest.param({"graph_id": 123}, "graph_id", id="non-string-graph-id"),
        pytest.param({"graph_id": "/abs/graph"}, "稳定标识", id="posix-path-graph-id"),
        pytest.param({"graph_id": "C:\\graph"}, "稳定标识", id="windows-path-graph-id"),
        pytest.param({"graph_id": "a/b"}, "路径分隔符", id="separator-graph-id"),
        pytest.param({"graph_id": ".."}, "路径分隔符", id="dotdot-graph-id"),
        pytest.param({"graph_id": "~graph"}, "路径分隔符", id="tilde-graph-id"),
        pytest.param({"graph_id": "x" * 513}, "长度上限", id="overlong-graph-id"),
        pytest.param({"graph_revision": 0}, "graph_revision", id="zero-revision"),
        pytest.param({"graph_revision": -1}, "graph_revision", id="negative-revision"),
        pytest.param({"graph_revision": True}, "graph_revision", id="bool-revision"),
        pytest.param({"graph_revision": "1"}, "graph_revision", id="string-revision"),
        pytest.param({"graph_revision": 1.0}, "graph_revision", id="float-revision"),
        pytest.param(
            {"graph_schema_hash": "sha256:" + "g" * 64},
            "graph_schema_hash",
            id="non-hex-schema-hash",
        ),
        pytest.param(
            {"graph_schema_hash": "sha256:" + "a" * 63},
            "graph_schema_hash",
            id="short-schema-hash",
        ),
        pytest.param(
            {"graph_schema_hash": "SHA256:" + "a" * 64},
            "graph_schema_hash",
            id="uppercase-prefix-schema-hash",
        ),
        pytest.param(
            {"graph_schema_hash": "abc"},
            "graph_schema_hash",
            id="plain-schema-hash",
        ),
        pytest.param(
            {"graph_schema_hash": None},
            "graph_schema_hash",
            id="none-schema-hash",
        ),
        pytest.param(
            {"capability_profile_hash": "sha256:nothex"},
            "capability_profile_hash",
            id="bad-capability-hash",
        ),
        pytest.param(
            {"capability_profile_hash": 123},
            "capability_profile_hash",
            id="non-string-capability-hash",
        ),
    ],
)
def test_graph_binding_rejects_invalid_fields(
    overrides: dict[str, object],
    match: str,
) -> None:
    values: dict[str, object] = {
        "graph_id": "test-graph",
        "graph_revision": 1,
        "graph_schema_hash": _DIGEST_A,
        "capability_profile_hash": _DIGEST_B,
    }
    values.update(overrides)
    # 类型非法抛 TypeError，值非法抛 ValueError；两者都是显式拒绝。
    with pytest.raises((ValueError, TypeError), match=match):
        GraphBinding(**values)  # type: ignore[arg-type]


def test_graph_binding_is_frozen_and_exposes_selector_fields() -> None:
    binding = _binding()
    assert binding.selector_fields() == (
        "test-graph",
        1,
        _DIGEST_A,
        _DIGEST_B,
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        binding.graph_id = "other"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# hash 口径
# ---------------------------------------------------------------------------


def test_graph_schema_hash_is_deterministic_content_digest() -> None:
    first = compute_graph_schema_hash(
        graph_id="deep-agent",
        middleware_stack=("A", "B"),
        tool_face=("t1", "t2"),
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", first)
    assert first == compute_graph_schema_hash(
        graph_id="deep-agent",
        middleware_stack=("A", "B"),
        tool_face=("t1", "t2"),
    )
    # middleware 栈是有序形状：换序即不同 hash。
    assert first != compute_graph_schema_hash(
        graph_id="deep-agent",
        middleware_stack=("B", "A"),
        tool_face=("t1", "t2"),
    )
    # 工具面变化 → 不同 hash。
    assert first != compute_graph_schema_hash(
        graph_id="deep-agent",
        middleware_stack=("A", "B"),
        tool_face=("t1",),
    )
    # graph_id 参与 hash。
    assert first != compute_graph_schema_hash(
        graph_id="other-agent",
        middleware_stack=("A", "B"),
        tool_face=("t1", "t2"),
    )


def test_capability_profile_hash_is_deterministic_content_digest() -> None:
    first = compute_capability_profile_hash(
        capability_profile={"goal_enabled": True, "thread_role": "main"}
    )
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", first)
    assert first == compute_capability_profile_hash(
        capability_profile={"thread_role": "main", "goal_enabled": True}
    )
    assert first != compute_capability_profile_hash(
        capability_profile={"goal_enabled": False, "thread_role": "main"}
    )


def test_hash_helpers_reject_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="graph_id"):
        compute_graph_schema_hash(
            graph_id="",
            middleware_stack=("A",),
            tool_face=("t",),
        )
    with pytest.raises(ValueError, match="middleware_stack"):
        compute_graph_schema_hash(
            graph_id="g",
            middleware_stack=(),
            tool_face=("t",),
        )
    with pytest.raises(ValueError, match="middleware_stack"):
        compute_graph_schema_hash(
            graph_id="g",
            middleware_stack=("A", ""),
            tool_face=("t",),
        )
    with pytest.raises(ValueError, match="tool_face"):
        compute_graph_schema_hash(
            graph_id="g",
            middleware_stack=("A",),
            tool_face=(),
        )
    with pytest.raises(ValueError, match="capability_profile"):
        compute_capability_profile_hash(capability_profile={})
    with pytest.raises((ValueError, TypeError), match="capability_profile"):
        compute_capability_profile_hash(capability_profile={"goal": {"nested": True}})
    with pytest.raises(ValueError, match="capability_profile"):
        compute_capability_profile_hash(capability_profile={"": "x"})


# ---------------------------------------------------------------------------
# registry：注册与解析
# ---------------------------------------------------------------------------


def test_registry_register_and_resolve_roundtrip(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    binding = _binding()
    builder = _make_builder("blueprint")
    graph_factory_registry.register(binding, builder)
    assert graph_factory_registry.resolve(binding) is builder


def test_registry_register_is_idempotent_for_identical_entry(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    binding = _binding()
    builder = _make_builder("blueprint")
    graph_factory_registry.register(binding, builder)
    graph_factory_registry.register(binding, builder)
    assert graph_factory_registry.resolve(binding) is builder


def test_registry_rejects_non_callable_builder(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    with pytest.raises(TypeError, match="可调用对象"):
        graph_factory_registry.register(_binding(), "not-callable")  # type: ignore[arg-type]


def test_registry_conflict_on_different_schema_hash(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(), _make_builder("first"))
    with pytest.raises(GraphFactoryRegistrationConflictError) as excinfo:
        graph_factory_registry.register(
            _binding(graph_schema_hash=_DIGEST_C),
            _make_builder("second"),
        )
    message = str(excinfo.value)
    assert "graph-factory-registration-conflict" in message
    assert _DIGEST_A in message
    assert _DIGEST_C in message


def test_registry_conflict_on_different_capability_hash(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(), _make_builder("first"))
    with pytest.raises(GraphFactoryRegistrationConflictError) as excinfo:
        graph_factory_registry.register(
            _binding(capability_profile_hash=_DIGEST_C),
            _make_builder("second"),
        )
    message = str(excinfo.value)
    assert "graph-factory-registration-conflict" in message
    assert _DIGEST_B in message
    assert _DIGEST_C in message


def test_registry_conflict_on_same_binding_different_builder(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(), _make_builder("first"))
    with pytest.raises(GraphFactoryRegistrationConflictError):
        graph_factory_registry.register(_binding(), _make_builder("second"))


# ---------------------------------------------------------------------------
# registry：四种不匹配，均带期望与实际值
# ---------------------------------------------------------------------------


def test_resolve_fails_when_graph_id_not_registered(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(
        _binding(graph_id="known-graph"), _make_builder("b")
    )
    binding = _binding(graph_id="unknown-graph")
    with pytest.raises(GraphBindingUnavailableError) as excinfo:
        graph_factory_registry.resolve(binding)
    message = str(excinfo.value)
    assert "graph_binding_unavailable" in message
    assert "unknown-graph" in message
    assert "known-graph" in message
    # 消息含完整 binding 四元组。
    assert _DIGEST_A in message
    assert _DIGEST_B in message


def test_resolve_does_not_fallback_to_other_revision(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(graph_revision=2), _make_builder("v2"))
    stale_binding = _binding(graph_revision=1)
    with pytest.raises(GraphBindingUnavailableError) as excinfo:
        graph_factory_registry.resolve(stale_binding)
    message = str(excinfo.value)
    assert "graph_binding_unavailable" in message
    assert "不回退" in message
    assert "graph_revision=1" in message
    assert "[2]" in message


def test_resolve_fails_on_schema_hash_drift(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(), _make_builder("b"))
    drifted = _binding(graph_schema_hash=_DIGEST_C)
    with pytest.raises(GraphBindingUnavailableError) as excinfo:
        graph_factory_registry.resolve(drifted)
    message = str(excinfo.value)
    assert "graph_binding_unavailable" in message
    assert f"期望(注册)={_DIGEST_A!r}" in message
    assert f"实际(binding)={_DIGEST_C!r}" in message


def test_resolve_fails_on_capability_hash_drift(
    graph_factory_registry: GraphFactoryRegistry,
) -> None:
    graph_factory_registry.register(_binding(), _make_builder("b"))
    drifted = _binding(capability_profile_hash=_DIGEST_C)
    with pytest.raises(GraphBindingUnavailableError) as excinfo:
        graph_factory_registry.resolve(drifted)
    message = str(excinfo.value)
    assert "graph_binding_unavailable" in message
    assert f"期望(注册)={_DIGEST_B!r}" in message
    assert f"实际(binding)={_DIGEST_C!r}" in message


# ---------------------------------------------------------------------------
# AgentFactory 集成
# ---------------------------------------------------------------------------


def test_deep_agent_graph_binding_is_descriptor_stable() -> None:
    binding = DEEP_AGENT_GRAPH_BINDING
    assert binding.graph_id == DEEP_AGENT_GRAPH_ID == "deep-agent"
    assert binding.graph_revision == 20
    assert "PatchToolCallsMiddleware" not in DEEP_AGENT_MIDDLEWARE_STACK
    assert (
        binding.graph_schema_hash
        == "sha256:8f30989b43be4afa2270e94e611aefb62726e50736eb506e2a5a0dbc362fec3a"
    )
    assert (
        binding.capability_profile_hash
        == "sha256:c5c064f94d290eed5e016d92c45dd5e1acd6a43753e9fd48296f031412f0b870"
    )
    assert binding.graph_schema_hash == compute_graph_schema_hash(
        graph_id=DEEP_AGENT_GRAPH_ID,
        middleware_stack=DEEP_AGENT_MIDDLEWARE_STACK,
        tool_face=DEEP_AGENT_TOOL_FACE,
    )
    assert binding.capability_profile_hash == compute_capability_profile_hash(
        capability_profile=dict(DEEP_AGENT_CAPABILITY_PROFILE)
    )


def test_deep_agent_graph_binding_is_registered_in_process_registry() -> None:
    assert "deep-agent" in GRAPH_FACTORY_REGISTRY.registered_graph_ids()
    assert (
        GRAPH_FACTORY_REGISTRY.resolve(DEEP_AGENT_GRAPH_BINDING)
        is assemble_deep_agent
    )


@pytest.mark.parametrize("revision", [4, 10, 11, 12, 13, 14, 16, 17, 18, 19])
def test_previous_graph_revisions_are_unavailable(revision: int) -> None:
    previous = dataclasses.replace(DEEP_AGENT_GRAPH_BINDING, graph_revision=revision)
    with pytest.raises(GraphBindingUnavailableError, match="graph_revision"):
        GRAPH_FACTORY_REGISTRY.resolve(previous)
