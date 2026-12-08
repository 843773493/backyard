"""确定性的 SQLite catalog 会话测试资源播种器。

该模块只服务测试数据准备，不模拟产品创建流程。需要验证
``SessionCreationService`` 的测试应直接调用该服务；依赖固定 canonical
``session_id`` 的存量基础设施测试则通过这里一次性写入完整的 catalog、
剥离 manifest 和 session-control 数据。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.core.identifier import to_epoch_ms, validate_session_id, validate_thread_id
from app.core.session_catalog_store import (
    SessionCatalogNode,
    SessionCatalogStore,
)
from app.core.session_control_store import SessionControlStore, ThreadGraphBindingRecord
from app.core.workspace_identity import load_or_create_workspace_id
from app.domain.session_catalog import (
    SessionGenerationOriginDTO,
    SessionKind,
)
from tests.support.canonical_id_at import thread_id_at, thread_id_for_name_at
from tests.support.graph_binding import TEST_THREAD_GRAPH_BINDING


@dataclass(frozen=True, slots=True)
class CatalogSessionBundleSpec:
    """固定会话资源的完整输入字段。"""

    sessions_root: Path
    session_id: str
    workspace_id: str
    title: str
    parent_node_id: str | None = None
    created_at: datetime | None = None
    main_thread_id: str | None = None
    current_agent_id: str = "default"
    current_model_plan_id: str = "default"
    session_kind: SessionKind = "normal"
    context_source_session_id: str | None = None
    generation_origin: SessionGenerationOriginDTO | None = None
    updated_at: datetime | None = None
    graph_binding: ThreadGraphBindingRecord = TEST_THREAD_GRAPH_BINDING


@dataclass(frozen=True, slots=True)
class CatalogSessionBundle:
    """已播种会话资源及其权威节点投影。"""

    session_id: str
    main_thread_id: str
    directory: Path
    node: SessionCatalogNode


def _workspace_root(sessions_root: Path) -> Path:
    resolved = sessions_root.expanduser().resolve()
    if resolved.name == "sessions" and resolved.parent.name == ".boxteam":
        return resolved.parent.parent
    return resolved.parent


def _navigation_root(sessions_root: Path) -> Path:
    resolved = sessions_root.expanduser().resolve()
    if resolved.name == "sessions":
        return resolved.parent / "navigation"
    return resolved.parent / f".{resolved.name}-session-navigation"


def _created_at_from_session_id(session_id: str) -> datetime:
    """从 canonical v7 session_id 内嵌的 48 bit 毫秒时间戳推出 created_at。"""
    embedded_ms = int(session_id[4:16], 16)
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=embedded_ms)


def fixture_main_thread_id(session_id: str) -> str:
    """为需要稳定 owner 的测试会话生成与其创建毫秒相同的 canonical ID。"""
    return thread_id_for_name_at(session_id, _created_at_from_session_id(session_id))


def seed_catalog_session(spec: CatalogSessionBundleSpec) -> CatalogSessionBundle:
    """写入一个固定 ID 的完整测试会话资源。

    该函数只使用 catalog store 的节点写入 API；不会调用已经下线的
    resolver allocate/register 接口，也不创建 staging 或 marker。
    """

    sessions_root = spec.sessions_root.expanduser().resolve()
    validate_session_id(spec.session_id)
    if not isinstance(spec.workspace_id, str) or not spec.workspace_id:
        raise ValueError("workspace_id 不能为空")
    if not isinstance(spec.title, str) or not spec.title:
        raise ValueError("title 不能为空")
    # 固定 id 的夹具：created_at 缺省时由 id 内嵌时间推出，保证分桶日期自洽。
    created_at = spec.created_at or _created_at_from_session_id(spec.session_id)
    if created_at.tzinfo is None:
        raise ValueError("created_at 必须带时区")
    session_id_ms = int(spec.session_id[4:16], 16)
    created_at_ms = to_epoch_ms(created_at)
    if created_at_ms != session_id_ms:
        raise ValueError(
            "固定会话夹具 created_at 必须与 session_id 内嵌毫秒一致: "
            f"created_at_ms={created_at_ms}, session_id_ms={session_id_ms}"
        )
    # main thread 与 session 同源同一冻结毫秒，便于断言与解析一致。
    main_thread_id = spec.main_thread_id or thread_id_at(created_at)
    validate_thread_id(main_thread_id)
    locator = f"sessions/{created_at.astimezone(UTC):%Y/%m/%d}/{spec.session_id}"
    directory = sessions_root / locator.removeprefix("sessions/")
    directory.parent.mkdir(parents=True, exist_ok=True)

    navigation_root = _navigation_root(sessions_root)
    store = SessionCatalogStore(
        navigation_root / "session-catalog.sqlite",
        sessions_root,
    )
    try:
        try:
            node = store.get_node(spec.session_id)
        except KeyError:
            node = store.create_session_node(
                spec.session_id,
                spec.workspace_id,
                spec.parent_node_id,
                spec.title,
                created_at,
                locator,
                main_thread_id,
                session_kind=spec.session_kind,
                context_source_session_id=spec.context_source_session_id,
                generation_origin_json=(
                    json.dumps(spec.generation_origin.model_dump(mode="json"),
                               ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    if spec.generation_origin is not None else None
                ),
                updated_at=spec.updated_at,
            )
        else:
            if node.storage_relative_locator != locator:
                raise RuntimeError(
                    "固定会话 ID 已存在但 locator 不一致: "
                    f"session_id={spec.session_id}, "
                    f"existing={node.storage_relative_locator}, expected={locator}"
                )
            main_thread_id = node.main_thread_id or main_thread_id

        directory.mkdir(parents=True, exist_ok=True)
        (directory / "threads" / main_thread_id).mkdir(parents=True, exist_ok=True)
        manifest = {
            "session_id": spec.session_id,
            "workspace_id": spec.workspace_id,
            "created_at": node.created_at or created_at.isoformat(),
        }
        (directory / "session.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        control = SessionControlStore(directory / "session-control.sqlite")
        try:
            control.initialize_main_thread(
                main_thread_id,
                datetime.fromisoformat(str(manifest["created_at"])),
                spec.graph_binding,
                agent_id=spec.current_agent_id,
                model_plan_id=spec.current_model_plan_id,
            )
            control.initialize_fence("active", 1)
            control.verify_matches_catalog_main_thread(main_thread_id)
        finally:
            control.close()
        return CatalogSessionBundle(
            session_id=spec.session_id,
            main_thread_id=main_thread_id,
            directory=directory,
            node=node,
        )
    finally:
        store.close()


def seed_catalog_session_bundle(
    sessions_root: Path,
    session_id: str,
    *,
    workspace_id: str | None = None,
    title: str | None = None,
    parent_node_id: str | None = None,
    main_thread_id: str | None = None,
    current_agent_id: str = "default",
    current_model_plan_id: str = "default",
    session_kind: SessionKind = "normal",
    context_source_session_id: str | None = None,
    updated_at: datetime | None = None,
    graph_binding: ThreadGraphBindingRecord = TEST_THREAD_GRAPH_BINDING,
) -> CatalogSessionBundle:
    """按测试常用参数构造并播种一个固定 ID 会话。"""

    resolved_root = sessions_root.expanduser().resolve()
    resolved_workspace_id = workspace_id or load_or_create_workspace_id(
        _workspace_root(resolved_root)
    )
    return seed_catalog_session(
        CatalogSessionBundleSpec(
            sessions_root=resolved_root,
            session_id=session_id,
            workspace_id=resolved_workspace_id,
            title=title or f"测试会话 {session_id}",
            parent_node_id=parent_node_id,
            main_thread_id=main_thread_id,
            current_agent_id=current_agent_id,
            current_model_plan_id=current_model_plan_id,
            session_kind=session_kind,
            context_source_session_id=context_source_session_id,
            updated_at=updated_at,
            graph_binding=graph_binding,
        )
    )


__all__ = [
    "CatalogSessionBundle",
    "CatalogSessionBundleSpec",
    "fixture_main_thread_id",
    "seed_catalog_session",
    "seed_catalog_session_bundle",
]
