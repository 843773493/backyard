"""原维护计划及冻结 Fork 共用的候选收尾，不为开发库开放额外来源。"""

import sqlite3
from pathlib import Path

from app.services.infrastructure.rollout_context.storage.migrations.v86_sqlite_to_v87_sqlite import (
    upgrade_rollout_v86,
)
from app.services.infrastructure.rollout_context.storage.migrations.v87_sqlite_to_v88_sqlite import (
    upgrade_rollout_v87,
)
from app.services.infrastructure.rollout_context.storage.migrations.v88_sqlite_to_v89_sqlite import (
    upgrade_rollout_v88,
)
from app.services.infrastructure.rollout_context.storage.migrations.v89_sqlite_to_v90_sqlite import (
    upgrade_rollout_v89,
)
from app.services.infrastructure.rollout_context.storage.migrations.v90_sqlite_to_v91_sqlite import (
    upgrade_rollout_v90,
)
from app.services.infrastructure.rollout_context.storage.migrations.v91_sqlite_to_v92_sqlite import (
    upgrade_rollout_v91,
)


def finish_rollout_upgrade(connection: sqlite3.Connection, *, jsonl: Path, destination: Path) -> None:
    upgrade_rollout_v86(connection, jsonl=jsonl)
    upgrade_rollout_v87(connection, jsonl=jsonl, destination=destination)
    upgrade_rollout_v88(connection, jsonl=destination)
    upgrade_rollout_v89(connection, jsonl=destination)
    upgrade_rollout_v90(connection, jsonl=destination)
    upgrade_rollout_v91(connection, jsonl=destination)
