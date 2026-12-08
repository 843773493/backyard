"""Workspace Backend 的 catalog 组件构造；普通路径查询不装配持久 owner。"""

from __future__ import annotations

from pathlib import Path

from app.core.path_utils import SessionCatalogComponents
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_catalog_store import SessionCatalogStore
from app.core.session_creation import SessionCreationService
from app.core.session_subtree_delete import SessionSubtreeDeleteService
from app.core.workspace_identity import (
    load_or_create_workspace_id,
    read_workspace_id,
    validate_workspace_id,
)


def build_session_catalog_components(
    sessions_root: Path,
    workspace_id: str,
    *,
    read_only: bool = False,
) -> SessionCatalogComponents:
    """构造 SQLite catalog 的 resolver 与原子创建服务（共享同一 store）。

    探测逻辑（同一工作区单数据源，不做双读）：

    - ``navigation/session-catalog.sqlite`` 存在 → 构造 store（打开时
      fail-closed 校验 ``user_version``）→ creation/delete service → 新
      resolver；
    - SQLite catalog 不存在且旧 ``navigation/session-catalog-index.json``
      存在 → ``RuntimeError``（拒绝忽略旧权威索引并初始化空 catalog；此版本
      不提供旧 Session Catalog 迁移，也不双读旧 JSON）；
    - 两者都不存在（全新工作区）→ store 初始化建空 catalog → services →
      新 resolver。

    workspace_id 取自 ``app/core/workspace_identity.py`` 的
    ``load_or_create_workspace_id``（与 container 装配使用同一份
    ``.boxteam/workspace-identity.json``，保证同一工作区后端 UUID 一致）。
    返回的组件必须由显式 owner 持有并关闭；路径 helper 只委派 owner。
    """
    sessions_root = sessions_root.expanduser().resolve()
    if sessions_root.name == "sessions":
        navigation_root = sessions_root.parent / "navigation"
        if sessions_root.parent.name == ".boxteam":
            workspace_root = sessions_root.parent.parent
        else:
            # 非标准布局（如测试把 sessions 根直接放在临时目录下）：
            # 会话数据根的父目录即视作工作区根。
            workspace_root = sessions_root.parent
    else:
        # TODO: 测试与嵌入式调用仍允许传入任意 sessions 根目录；统一工作区
        # 根目录约定后删除该分支。
        navigation_root = (
            sessions_root.parent / f".{sessions_root.name}-session-navigation"
        )
        workspace_root = sessions_root.parent

    database_path = navigation_root / "session-catalog.sqlite"
    legacy_index_path = navigation_root / "session-catalog-index.json"
    if not database_path.is_file() and legacy_index_path.is_file():
        raise RuntimeError(
            "检测到旧形态会话目录权威索引但 SQLite session catalog 缺失，"
            "拒绝忽略旧数据并初始化空 catalog；此版本不提供旧 Session Catalog "
            "迁移，请从当前格式工作区恢复或人工处理旧数据: "
            f"legacy_index={legacy_index_path}, "
            f"catalog={database_path}"
        )
    # catalog 已存在时打开并 fail-closed 校验 user_version；全新工作区则
    # 建表初始化空 catalog（store 构造即完成建表与版本检查）。
    workspace_id = validate_workspace_id(workspace_id)
    actual_workspace_id = (
        read_workspace_id(workspace_root) if read_only else load_or_create_workspace_id(workspace_root)
    )
    if actual_workspace_id != workspace_id:
        raise RuntimeError(
            "会话 catalog workspace UUID 与工作区身份文件不一致: "
            f"expected={workspace_id}, actual={actual_workspace_id}"
        )
    store = SessionCatalogStore(database_path, sessions_root, read_only=read_only)
    try:
        creation_service = SessionCreationService(
            store=store,
            sessions_root=sessions_root,
            workspace_id=workspace_id,
        )
        delete_service = SessionSubtreeDeleteService(
            store=store,
            sessions_root=sessions_root,
            workspace_id=workspace_id,
        )
        resolver = SessionCatalogPathResolver(
            store=store,
            sessions_root=sessions_root,
            workspace_id=workspace_id,
            delete_service=delete_service,
        )
        return SessionCatalogComponents(sessions_root, resolver, creation_service)
    except BaseException as error:
        try:
            store.close()
        except Exception as close_error:  # noqa: BLE001 - 关闭失败须与原始失败一起暴露。
            raise BaseExceptionGroup(
                "Session catalog 构造失败且关闭失败", [error, close_error]
            ) from None
        raise
