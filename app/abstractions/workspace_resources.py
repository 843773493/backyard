"""领域 owner 共用的真实 Thread 准入与外部传输事实边界。"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from app.schemas.internal_v2.session import SessionDTO

RetentionScope = Literal["thread", "workspace"]
ResourceKind = Literal["terminal", "browser"]
ResourceSnapshot = dict[str, object]
# None 表示首次读取、重连或通知缺口，需要重读当前范围；集合只使指定资源失效。
ResourceChanges = frozenset[str] | None


class ResourceRequestNotDispatched(ValueError):
    """原传输在发出外部请求前明确拒绝了本次操作。"""


class ResourceRevisionRejected(ResourceRequestNotDispatched):
    """外部 owner 核实撤权前的冲突，原授权与资源保持不变。"""


class ResourceAlreadyDeleted(ResourceRequestNotDispatched):
    """资源已核实删除，早先观察到的待领取事件不再有效。"""


class ResourceAdmissionTimeout(TimeoutError):
    """本次资源操作未获准入，尚未派发到运行时。"""


class ResourceRequestError(RuntimeError):
    """保留原请求错误；创建回执是尚待领域 owner 核验的传输数据。"""

    creation_receipt: object = None
    operation_confirmed: bool = False
    resource_id: str | None = None


class ResourceTransportGrantRejected(RuntimeError):
    """传输方已确认没有签发授权，并返回本次拒绝时的资源快照。"""

    def __init__(self, message: str, *, snapshot: ResourceSnapshot) -> None:
        self.snapshot = snapshot
        super().__init__(message)


class ResourceSessionAccess(Protocol):
    """资源 owner 核定 Session 归属及取得写准入所需的能力。"""

    @property
    def workspace_id(self) -> str: ...

    def session_write_admission(
        self, session_id: str, *, new_operation: bool = False,
    ) -> AbstractAsyncContextManager[None]: ...

    def assert_new_work(self, session_id: str, thread_id: str) -> None: ...

    async def get(self, session_id: str) -> SessionDTO: ...


class ResourceThreadResolver(Protocol):
    def resolve_thread_node(self, session_id: str, thread_id: str) -> Path: ...


class ResourceActivity(Protocol):
    def use_resource(self, reason: str) -> AbstractAsyncContextManager[None]: ...

    async def wait_until_active(self, kind: str) -> None: ...


class ResourceTransport(Protocol):
    def use_runtime(self) -> AbstractAsyncContextManager[None]: ...

    async def cancel_creation(self, resource_id: str, *, owner_revision: int) -> ResourceSnapshot: ...

    async def get_resource(self, resource_id: str) -> ResourceSnapshot: ...

    async def list_resources(self, *, resource_ids: frozenset[str] | None = None) -> list[ResourceSnapshot]: ...

    async def stop_resource(self, resource_id: str, *, reason: str | None = None) -> ResourceSnapshot: ...

    async def delete_resource(self, resource_id: str) -> ResourceSnapshot: ...

    async def sync_owner_revision(
        self, resource_id: str, owner_revision: int, *, for_stop: bool, for_delete: bool = False,
    ) -> None: ...

    async def issue_transport_grant(self, resource_id: str, *, owner_revision: int) -> ResourceSnapshot: ...
