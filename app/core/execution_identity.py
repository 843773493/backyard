"""Gateway 与操作者在当前执行作用域中的身份。"""

from contextvars import ContextVar, Token

from app.core.identifier import validate_gateway_id
from app.protocol.gateway_http import GATEWAY_ID_HEADER, NAVIGATION_ACTOR_HEADER

# 未绑定身份的执行作用域保留 None，由需要该身份的消费方明确拒绝。
_CURRENT_GATEWAY_ID: ContextVar[str | None] = ContextVar(
    "backyard_current_gateway_id",
    default=None,
)
_CURRENT_NAVIGATION_ACTOR: ContextVar[str | None] = ContextVar(
    "backyard_current_navigation_actor",
    default=None,
)


def set_current_gateway_id(gateway_id: str | None) -> Token[str | None]:
    """在当前执行作用域内绑定 gateway_id；返回 token 用于恢复。"""
    return _CURRENT_GATEWAY_ID.set(gateway_id)


def reset_current_gateway_id(token: Token[str | None]) -> None:
    """恢复先前的 gateway_id 绑定。"""
    _CURRENT_GATEWAY_ID.reset(token)


def get_current_gateway_id() -> str | None:
    """读取当前作用域绑定的 gateway_id；未绑定时返回 None。

    请求作用域由 TraceMiddleware 写入；请求级之外（例如独立执行根的后台任务）
    必须由创建方显式随任务传递，MUST NOT 依赖任何进程级「当前 gateway」单例。
    """
    gateway_id = _CURRENT_GATEWAY_ID.get()
    return validate_gateway_id(gateway_id) if gateway_id is not None else None


def require_current_gateway_id(consumer: str) -> str:
    """读取当前作用域的 gateway_id；缺失或非法即 fail-closed 显式拒绝。

    MUST NOT 回退 ``local`` 或任何虚假默认值（AGENTS.md「永不返回虚假的默认值」）。
    """
    gateway_id = get_current_gateway_id()
    if not isinstance(gateway_id, str) or not gateway_id:
        raise RuntimeError(
            f"{consumer} 需要真实的 gateway_id，但当前作用域未绑定：请求未携带 "
            f"{GATEWAY_ID_HEADER} 头，且创建方未显式传递 gateway 身份"
        )
    return gateway_id


def set_current_navigation_actor(actor: str | None) -> Token[str | None]:
    """在当前执行作用域绑定 Gateway 认证后的 navigation actor。"""
    return _CURRENT_NAVIGATION_ACTOR.set(actor)


def reset_current_navigation_actor(token: Token[str | None]) -> None:
    """恢复先前的 navigation actor 绑定。"""
    _CURRENT_NAVIGATION_ACTOR.reset(token)


def get_current_navigation_actor() -> str | None:
    """读取当前执行作用域中的 navigation actor；未绑定时返回 None。"""
    return _CURRENT_NAVIGATION_ACTOR.get()


def require_current_navigation_actor(consumer: str) -> str:
    """读取 Gateway 已认证的 navigation actor，缺失时显式失败。"""
    actor = _CURRENT_NAVIGATION_ACTOR.get()
    if not isinstance(actor, str) or not actor:
        raise RuntimeError(
            f"{consumer} 需要 Gateway 已认证的 navigation actor，但当前作用域未绑定："
            f"请求未携带 {NAVIGATION_ACTOR_HEADER} 头，且创建方未显式传递身份"
        )
    return actor
