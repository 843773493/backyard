"""v2 executions 的显式持久化 owner；只通过注入的基础存储与兄弟 owner 工作。"""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from app.core.session_control_thread_catalog import activity
from app.services.infrastructure.rollout_context.execution.composer_queue import (
    RolloutComposerQueueMixin,
)
from app.services.infrastructure.rollout_context.execution.directory import (
    read_directory_activity,
)
from app.services.infrastructure.rollout_context.execution.dispatch import (
    RolloutExecutionDispatchMixin,
)
from app.services.infrastructure.rollout_context.execution.executions import (
    RolloutExecutionsMixin,
)
from app.services.infrastructure.rollout_context.execution.internal_admission import (
    RolloutInternalExecutionAdmissionMixin,
)
from app.services.infrastructure.rollout_context.execution.internal_control import (
    InternalExecutionControlMixin,
)
from app.services.infrastructure.rollout_context.execution.internal_convergence import (
    RolloutInternalConvergenceMixin,
)
from app.services.infrastructure.rollout_context.execution.item_commits import (
    CanonicalItemCommitMixin,
)
from app.services.infrastructure.rollout_context.execution.lifecycle import (
    RolloutTurnLifecycleMixin,
)
from app.services.infrastructure.rollout_context.execution.model_calls import (
    RolloutModelCallsMixin,
)
from app.services.infrastructure.rollout_context.execution.queue import (
    RolloutExecutionQueueMixin,
)
from app.services.infrastructure.rollout_context.execution.recovery import (
    RolloutExecutionRecoveryMixin,
)
from app.services.infrastructure.rollout_context.execution.replay import (
    RolloutReplayMixin,
)
from app.services.infrastructure.rollout_context.execution.runtime_wakeup import (
    RuntimeWakeupStorageMixin,
)
from app.services.infrastructure.rollout_context.execution.terminal_helpers import (
    RolloutTerminalProjectionMixin,
)
from app.services.infrastructure.rollout_context.execution.turn_index import (
    RolloutTurnIndexMixin,
)
from app.services.infrastructure.rollout_context.execution.turns import (
    RolloutTurnsMixin,
)

if TYPE_CHECKING:
    from sqlite3 import Connection

    from app.services.infrastructure.rollout_context.store import RolloutContextStore


class RolloutExecutionStore(
    InternalExecutionControlMixin,
    RuntimeWakeupStorageMixin,
    RolloutTurnsMixin,
    RolloutExecutionQueueMixin,
    RolloutComposerQueueMixin,
    RolloutReplayMixin,
    RolloutTurnIndexMixin,
    RolloutExecutionsMixin,
    RolloutInternalExecutionAdmissionMixin,
    RolloutExecutionDispatchMixin,
    RolloutExecutionRecoveryMixin,
    RolloutTerminalProjectionMixin,
    RolloutInternalConvergenceMixin,
    RolloutModelCallsMixin,
    RolloutTurnLifecycleMixin,
    CanonicalItemCommitMixin,
):
    def __init__(self, context: RolloutContextStore) -> None:
        self.on_input_accepted: Callable[[str, str, str, str], None] | None = None
        self.on_collaboration_settled: Callable[[str, tuple[str, ...]], None] | None = None
        self.on_composer_adopted: Callable[[str, str], None] | None = None
        self.on_turn_finished: Callable[[str, str, str, str], None] | None = None
        self._context = context
        self._storage = context.storage

    def commit_execution(self, connection: Connection, session_id: str, thread_id: str, *, settling: bool = False) -> None:
        """原写锁覆盖三次提交。用本事务即将提交的事实排除幂等重试和队尾变化。"""
        with self._storage._path_resolver.control_access.open(session_id) as control:
            current = activity.current_activity(control, thread_id, settling=settling)
            token = None
            if current is not None:
                pending, report_id, previous = current
                updated = read_directory_activity(connection, session_id, thread_id, report_id)
                if pending is not None or previous != updated:
                    token = activity.register_activity(control, thread_id, report_id, settling)
            self._storage._commit_connection(connection)
            if token is not None:
                activity.settle_activity(control, thread_id, token, report_id, updated, settling)
