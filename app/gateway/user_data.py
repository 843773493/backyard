"""消费端 Gateway 的生效选择。资源正文、读写权限和就绪状态由各资源发布方确认。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.core.identifier import create_uuid_hex
from app.gateway.config import GatewayUserDataConfig, GatewayUserDataSource
from app.gateway.registry import GatewayWorkspaceRegistry
from app.schemas.gateway.management_targets import (
    GatewayManagementDirectoryDTO,
    GatewayUserDataResourceDTO,
    GatewayUserDataSourceDTO,
    GatewayUserDataStatusDTO,
)

UserDataKind = Literal["memory", "skills", "instructions"]
_KINDS: tuple[UserDataKind, ...] = ("memory", "skills", "instructions")


class UserDataDisabled(ValueError):
    """消费者停用了此类个人数据。"""


class UserDataUnavailable(LookupError):
    """所选来源未登记、选路歧义、断开或已撤权。"""


@dataclass(frozen=True, slots=True)
class UserDataBinding:
    gateway_id: str
    connection_id: str | None
    generation: str


def _connection(registry: GatewayWorkspaceRegistry, source: GatewayUserDataSource) -> str | None:
    if source.gateway_id is None or source.gateway_id == registry.gateway_id:
        if source.connection_id is not None:
            raise ValueError("本机用户数据来源不能指定远端连接")
        return None
    return registry.connection_for_gateway(source.gateway_id, connection_id=source.connection_id).connection_id


def validate_user_data_source(registry: GatewayWorkspaceRegistry, source: GatewayUserDataSource) -> None:
    """只校验本端登记。切换来源不能等待远端上线。"""
    try:
        _connection(registry, source)
    except LookupError as error:
        raise ValueError(str(error)) from error


class GatewayUserData:
    def __init__(self, registry: GatewayWorkspaceRegistry, config: GatewayUserDataConfig) -> None:
        self._registry = registry
        self._config = config
        self._observers: dict[UserDataKind, set[Callable[[], None]]] = {kind: set() for kind in _KINDS}
        self._status_observers: set[Callable[[], None]] = set()
        self._status: dict[UserDataKind, GatewayUserDataResourceDTO] = {}
        self._generations = {kind: create_uuid_hex() for kind in _KINDS}
        self._route = self._resolve_route()
        registry.add_directory_observer(self._directory_changed)

    def close(self) -> None:
        self._registry.remove_directory_observer(self._directory_changed)
        self._status_observers.clear()
        for observers in self._observers.values():
            observers.clear()

    def _resolve_route(self) -> tuple[str | None, int, str | None]:
        try:
            connection_id = _connection(self._registry, self._config.shared_source)
        except (ValueError, LookupError) as error:
            return None, 0, str(error)
        if connection_id is None:
            return None, 0, None
        state = self._registry.connection_state(connection_id)
        reason = None if state.status == "connected" else state.connection_error or f"来源连接不可用（{state.status}）"
        return connection_id, state.generation, reason

    def _directory_changed(self) -> None:
        self.apply(self._config)

    def apply(self, config: GatewayUserDataConfig) -> None:
        previous = self._config
        self._config = config
        route = self._resolve_route()
        switched = previous.shared_source != config.shared_source or self._route != route
        self._route = route
        changed = [kind for kind in _KINDS if switched or getattr(previous, kind) != getattr(config, kind)]
        # 先废止全部旧资格，再允许某一资源的回调读取其他资源。
        for kind in changed:
            self._generations[kind] = create_uuid_hex()
            self._status.pop(kind, None)
        for kind in changed:
            for callback in tuple(self._observers[kind]):
                callback()

        if changed:
            self._notify_status()

    def _notify_status(self) -> None:
        for callback in tuple(self._status_observers):
            callback()

    def subscribe_status(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._status_observers.add(callback)
        return lambda: self._status_observers.discard(callback)

    def subscribe(self, kind: UserDataKind, callback: Callable[[], None]) -> Callable[[], None]:
        observers = self._observers[kind]
        observers.add(callback)
        return lambda: observers.discard(callback)

    @property
    def selected_gateway_id(self) -> str:
        return self._config.shared_source.gateway_id or self._registry.gateway_id

    def resolve(self, kind: UserDataKind) -> UserDataBinding:
        if not getattr(self._config, kind).enabled:
            raise UserDataDisabled("此类用户数据已停用")
        connection_id, _, reason = self._route
        if reason is not None:
            raise UserDataUnavailable(reason)
        return UserDataBinding(self.selected_gateway_id, connection_id, self._generations[kind])

    def publish(self, kind: UserDataKind, binding: UserDataBinding, status: GatewayUserDataResourceDTO) -> bool:
        """只收当前绑定的资源结论。连接可用不代表内容与权限已经就绪。"""
        if binding.generation != self._generations[kind] or binding != self.resolve(kind):
            return False
        if not status.enabled or status.state == "disabled":
            raise ValueError("类别开关由消费端配置决定")
        if self._status.get(kind) != status:
            self._status[kind] = status
            self._notify_status()
        return True

    def file_writable(self, kind: UserDataKind) -> bool:
        """只读观察不赋予写权，管理入口按目标文件的实际权限发布本代结论。"""
        status = self._status.get(kind)
        return status is not None and status.writable

    def publish_file_access(self, kind: UserDataKind, binding: UserDataBinding, *, writable: bool) -> None:
        # 管理读取可建立首次基线，不能用一次文件读取覆盖原观察已报告的失效。
        if self._resource(kind).state != "unavailable":
            self.publish(kind, binding, GatewayUserDataResourceDTO(
                enabled=True, state="ready", readable=True, writable=writable, reason=None,
            ))

    def _resource(self, kind: UserDataKind) -> GatewayUserDataResourceDTO:
        if not getattr(self._config, kind).enabled:
            return GatewayUserDataResourceDTO(enabled=False, state="disabled", readable=False, writable=False, reason=None)
        if kind in self._status:
            return self._status[kind]
        reason = self._route[2]
        return GatewayUserDataResourceDTO(enabled=True, state="unavailable" if reason else "pending",
                                          readable=False, writable=False, reason=reason)

    def status(self, directory: GatewayManagementDirectoryDTO) -> GatewayUserDataStatusDTO:
        return GatewayUserDataStatusDTO(
            directory=directory, source=GatewayUserDataSourceDTO.model_validate(self._config.shared_source.model_dump()),
            memory=self._resource("memory"), skills=self._resource("skills"), instructions=self._resource("instructions"),
        )
