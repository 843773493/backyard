"""Owner session 级 ThreadCreationService 工厂（OpenSpec 8.5-B，R25）。

``SessionSubagentService``` 经本工厂取得绑定 owner Session 的
``ThreadCreationService```：workspace catalog store 来自新 catalog
resolver 单例（``SessionCatalogPathResolver.store```），control store 按
owner Session 目录在显式操作作用域内建立并关闭，gate 为工厂级共享实例（同进程内 delegate
与其它 thread 创建操作互斥）。

红线：

- child thread 创建必须绑定 catalog resolver；取得 owner Session 的
  ThreadCreationService 时直接校验，不做降级、不扫盘、不猜测目录。
- control store 只按 owner Session 的 ``session-control.sqlite``` 建立
  （8.5-A 契约），不触碰 workspace 级其他状态。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from app.agents.graph_binding import compute_capability_profile_hash
from app.core.path_utils import get_session_path_resolver
from app.core.session_catalog_resolver import SessionCatalogPathResolver
from app.core.session_catalog_store import SessionCreationRecord
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.core.session_control_thread_catalog.search import read_thread_name_page
from app.core.session_lifecycle_gate import NavigationTopologyGate
from app.core.thread_creation import ThreadCreationService
from app.services.infrastructure.rollout_context.fork.numbering import (
    allocate_fork_title,
    next_fork_number,
)

__all__ = ["OwnerThreadCreationFactory"]


class OwnerThreadCreationFactory:
    """按 owner Session 为一次操作持有 Thread 创建依赖。"""

    def __init__(
        self,
        *,
        sessions_root: Path,
        workspace_id: str,
        path_resolver: SessionCatalogPathResolver | None = None,
        on_thread_created: Callable[[str, str, str], None] | None = None,
    ) -> None:
        if not isinstance(sessions_root, Path):
            raise TypeError(f"sessions_root 必须是 Path: {sessions_root!r}")
        if not isinstance(workspace_id, str) or not workspace_id:
            raise ValueError(f"workspace_id 不能为空: {workspace_id!r}")
        if path_resolver is not None and not isinstance(
            path_resolver, SessionCatalogPathResolver
        ):
            raise TypeError(
                f"path_resolver 必须是 SessionCatalogPathResolver: "
                f"{path_resolver!r}"
            )
        self._sessions_root = sessions_root.expanduser().resolve()
        self._workspace_id = workspace_id
        self._on_thread_created = on_thread_created
        self._resolver = (
            path_resolver
            if path_resolver is not None
            else get_session_path_resolver(self._sessions_root)
        )
        self._gate = NavigationTopologyGate(self._sessions_root)

    @contextmanager
    def for_owner_session(
        self, session_id: str, *, read_only: bool = False,
        prepared_copy: SessionCreationRecord | None = None,
    ) -> Iterator[ThreadCreationService]:
        """连接覆盖本次查询或完整创建，成功、异常和取消都显式关闭。"""
        resolver = self._require_catalog_resolver()
        if prepared_copy is None:
            prepared_owner = None
            scope = resolver.control_access.open(session_id, read_only)
        else:
            session_dir = resolver.resolve_prepared_session_node(prepared_copy)
            prepared_owner = (prepared_copy, session_dir)
            scope = closing(SessionControlStore(session_dir / CONTROL_DATABASE_NAME, read_only=read_only))
        with scope as control:
            yield ThreadCreationService(
                store=resolver.catalog_store,
                control_store=control,
                sessions_root=self._sessions_root,
                workspace_id=self._workspace_id,
                compute_capability_profile_hash=compute_capability_profile_hash,
                gate=self._gate,
                prepared_owner=prepared_owner,
                on_thread_created=self._on_thread_created,
            )

    def validate_owner_thread(self, session_id: str, thread_id: str) -> None:
        self._require_catalog_resolver().resolve_thread_node(session_id, thread_id)

    def branch_labels(
        self, session_id: str, thread_id: str, *, operation_key: str | None = None, reset: bool = False,
    ) -> tuple[str, str, str]:
        """从同一个来源 Thread 预览或分配分支名。"""
        resolver = self._require_catalog_resolver()
        node = resolver.catalog_store.get_node(session_id)
        with resolver.control_access.open(session_id, read_only=True) as control, control.read_transaction():
            # 分配编号前，在读取标题和选择的同一事务内确认来源仍可读。
            control.require_thread_present(session_id, thread_id)
            thread_node = resolver.resolve_thread_node(session_id, thread_id, control=control)
            selection = control.get_thread_selection(thread_id)
            rows, _ = read_thread_name_page(
                control.connection, after_thread_id=None, limit=1, scope="all",
                only_thread_ids=(thread_id,), main_title=node.display_name,
            )
        source_title = rows[0].title or thread_id
        title = (
            f"{source_title}-{next_fork_number(thread_node)}" if operation_key is None
            else allocate_fork_title(thread_node, operation_key, source_title, reset=reset)
        )
        return source_title, title, selection.agent_id

    def _require_catalog_resolver(self) -> SessionCatalogPathResolver:
        """child thread 唯一入口的 resolver 模式校验（fail closed）。"""
        if not isinstance(self._resolver, SessionCatalogPathResolver):
            # 运行时模式错误，不是参数类型错误，不适用 TypeError。
            raise RuntimeError(  # noqa: TRY004
                "child thread 创建要求 catalog resolver: "
                f"sessions_root={self._sessions_root}"
            )
        return self._resolver
