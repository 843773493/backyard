"""在同一个未发布 SQLite 候选内完成 rollout v42／v43 到 v86 的升级。"""

import sqlite3
from pathlib import Path

from app.core.sqlite_state import utc_now_text
from app.services.infrastructure.rollout_context.storage.migrations.v42_sqlite_to_v43_sqlite import (
    upgrade_rollout_v42,
)
from app.services.infrastructure.rollout_context.storage.migrations.v43_sqlite_to_v44_sqlite import (
    upgrade_rollout_v43,
)
from app.services.infrastructure.rollout_context.storage.migrations.v44_sqlite_to_v45_sqlite import (
    upgrade_rollout_v44,
)
from app.services.infrastructure.rollout_context.storage.migrations.v45_sqlite_to_v46_sqlite import (
    upgrade_rollout_v45,
)
from app.services.infrastructure.rollout_context.storage.migrations.v46_sqlite_to_v47_sqlite import (
    upgrade_rollout_v46,
)
from app.services.infrastructure.rollout_context.storage.migrations.v47_sqlite_to_v48_sqlite import (
    upgrade_rollout_v47,
)
from app.services.infrastructure.rollout_context.storage.migrations.v48_sqlite_to_v49_sqlite import (
    upgrade_rollout_v48,
)
from app.services.infrastructure.rollout_context.storage.migrations.v49_sqlite_to_v50_sqlite import (
    upgrade_rollout_v49,
)
from app.services.infrastructure.rollout_context.storage.migrations.v50_sqlite_to_v51_sqlite import (
    upgrade_rollout_v50,
)
from app.services.infrastructure.rollout_context.storage.migrations.v51_sqlite_to_v52_sqlite import (
    upgrade_rollout_v51,
)
from app.services.infrastructure.rollout_context.storage.migrations.v52_sqlite_to_v53_sqlite import (
    upgrade_rollout_v52,
)
from app.services.infrastructure.rollout_context.storage.migrations.v53_sqlite_to_v54_sqlite import (
    upgrade_rollout_v53,
)
from app.services.infrastructure.rollout_context.storage.migrations.v54_sqlite_to_v55_sqlite import (
    upgrade_rollout_v54,
)
from app.services.infrastructure.rollout_context.storage.migrations.v55_sqlite_to_v56_sqlite import (
    upgrade_rollout_v55,
)
from app.services.infrastructure.rollout_context.storage.migrations.v56_sqlite_to_v57_sqlite import (
    upgrade_rollout_v56,
)
from app.services.infrastructure.rollout_context.storage.migrations.v57_sqlite_to_v58_sqlite import (
    upgrade_rollout_v57,
)
from app.services.infrastructure.rollout_context.storage.migrations.v58_sqlite_to_v59_sqlite import (
    upgrade_rollout_v58,
)
from app.services.infrastructure.rollout_context.storage.migrations.v59_sqlite_to_v60_sqlite import (
    upgrade_rollout_v59,
)
from app.services.infrastructure.rollout_context.storage.migrations.v60_sqlite_to_v61_sqlite import (
    upgrade_rollout_v60,
)
from app.services.infrastructure.rollout_context.storage.migrations.v61_sqlite_to_v62_sqlite import (
    upgrade_rollout_v61,
)
from app.services.infrastructure.rollout_context.storage.migrations.v62_sqlite_to_v63_sqlite import (
    upgrade_rollout_v62,
)
from app.services.infrastructure.rollout_context.storage.migrations.v63_sqlite_to_v64_sqlite import (
    upgrade_rollout_v63,
)
from app.services.infrastructure.rollout_context.storage.migrations.v64_sqlite_to_v65_sqlite import (
    upgrade_rollout_v64,
)
from app.services.infrastructure.rollout_context.storage.migrations.v65_sqlite_to_v66_sqlite import (
    upgrade_rollout_v65,
)
from app.services.infrastructure.rollout_context.storage.migrations.v66_sqlite_to_v67_sqlite import (
    upgrade_rollout_v66,
)
from app.services.infrastructure.rollout_context.storage.migrations.v67_sqlite_to_v68_sqlite import (
    upgrade_rollout_v67,
)
from app.services.infrastructure.rollout_context.storage.migrations.v68_sqlite_to_v69_sqlite import (
    upgrade_rollout_v68,
)
from app.services.infrastructure.rollout_context.storage.migrations.v69_sqlite_to_v70_sqlite import (
    upgrade_rollout_v69,
)
from app.services.infrastructure.rollout_context.storage.migrations.v70_sqlite_to_v71_sqlite import (
    upgrade_rollout_v70,
)
from app.services.infrastructure.rollout_context.storage.migrations.v71_sqlite_to_v72_sqlite import (
    upgrade_rollout_v71,
)
from app.services.infrastructure.rollout_context.storage.migrations.v72_sqlite_to_v73_sqlite import (
    upgrade_rollout_v72,
)
from app.services.infrastructure.rollout_context.storage.migrations.v73_sqlite_to_v74_sqlite import (
    upgrade_rollout_v73,
)
from app.services.infrastructure.rollout_context.storage.migrations.v74_sqlite_to_v75_sqlite import (
    upgrade_rollout_v74,
)
from app.services.infrastructure.rollout_context.storage.migrations.v75_sqlite_to_v76_sqlite import (
    upgrade_rollout_v75,
)
from app.services.infrastructure.rollout_context.storage.migrations.v76_sqlite_to_v77_sqlite import (
    upgrade_rollout_v76,
)
from app.services.infrastructure.rollout_context.storage.migrations.v77_sqlite_to_v78_sqlite import (
    upgrade_rollout_v77,
)
from app.services.infrastructure.rollout_context.storage.migrations.v78_sqlite_to_v79_sqlite import (
    upgrade_rollout_v78,
)
from app.services.infrastructure.rollout_context.storage.migrations.v79_sqlite_to_v80_sqlite import (
    upgrade_rollout_v79,
)
from app.services.infrastructure.rollout_context.storage.migrations.v80_sqlite_to_v81_sqlite import (
    upgrade_rollout_v80,
)
from app.services.infrastructure.rollout_context.storage.migrations.v81_sqlite_to_v82_sqlite import (
    upgrade_rollout_v81,
)
from app.services.infrastructure.rollout_context.storage.migrations.v82_sqlite_to_v83_sqlite import (
    upgrade_rollout_v82,
)
from app.services.infrastructure.rollout_context.storage.migrations.v83_sqlite_to_v84_sqlite import (
    upgrade_rollout_v83,
)
from app.services.infrastructure.rollout_context.storage.migrations.v84_sqlite_to_v85_sqlite import (
    ROLLOUT_V84_SOURCE_COMMIT,
    upgrade_rollout_v84,
)
from app.services.infrastructure.rollout_context.storage.migrations.v85_sqlite_to_v86_sqlite import (
    ROLLOUT_V85_SOURCE_COMMIT,
    upgrade_rollout_v85,
)
from app.services.infrastructure.rollout_context.storage.migrations.v86_sqlite_to_v87_sqlite import (
    ROLLOUT_V86_SOURCE_COMMIT,
    validate_rollout_v86,
)
from app.services.infrastructure.rollout_context.storage.migrations.v91_sqlite_to_v92_sqlite import (
    ROLLOUT_V91_SOURCE_COMMIT,
    upgrade_rollout_v91,
)
from app.services.infrastructure.rollout_context.storage.schema import (
    ROLLOUT_PAGE_SIZE,
    configure_rollout_pages,
)

_ROLLOUT_STORAGE_V42_SOURCE = "1fc779962ab5c42223cb4572e068a35924602632"
_ROLLOUT_STORAGE_V43_SOURCE = "730cf86886a9650ab0ab281a244dc0fb2d036fd8"
_ROLLOUT_STORAGE_V82_SOURCE = "507c371a5d23640a00614d070fbc587c62909bbc"


# backyard.migrations:rollout.schema:42:86
# backyard.plan:rollout-storage
# backyard.source:_ROLLOUT_STORAGE_V42_SOURCE
def upgrade_rollout_v42_to_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    upgrade_rollout_v42(connection, jsonl=jsonl)
    upgrade_rollout_v43_to_v86(connection, jsonl=jsonl)


# backyard.migrations:rollout.schema:43:86
# backyard.plan:rollout-storage
# backyard.source:_ROLLOUT_STORAGE_V43_SOURCE
def upgrade_rollout_v43_to_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    for upgrade in (
        upgrade_rollout_v43,
        upgrade_rollout_v44,
        upgrade_rollout_v45,
        upgrade_rollout_v46,
        upgrade_rollout_v47,
        upgrade_rollout_v48,
        upgrade_rollout_v49,
        upgrade_rollout_v50,
        upgrade_rollout_v51,
        upgrade_rollout_v52,
        upgrade_rollout_v53,
        upgrade_rollout_v54,
        upgrade_rollout_v55,
        upgrade_rollout_v56,
        upgrade_rollout_v57,
        upgrade_rollout_v58,
        upgrade_rollout_v59,
        upgrade_rollout_v60,
        upgrade_rollout_v61,
        upgrade_rollout_v62,
        upgrade_rollout_v63,
        upgrade_rollout_v64,
        upgrade_rollout_v65,
        upgrade_rollout_v66,
        upgrade_rollout_v67,
        upgrade_rollout_v68,
        upgrade_rollout_v69,
        upgrade_rollout_v70,
        upgrade_rollout_v71,
        upgrade_rollout_v72,
        upgrade_rollout_v73,
        upgrade_rollout_v74,
        upgrade_rollout_v75,
        upgrade_rollout_v76,
        upgrade_rollout_v77,
        upgrade_rollout_v78,
        upgrade_rollout_v79,
        upgrade_rollout_v80,
        upgrade_rollout_v81,
    ):
        upgrade(connection, jsonl=jsonl)
    upgrade_rollout_v82_to_v86(connection, jsonl=jsonl)


# backyard.migrations:rollout.schema:82:86
# backyard.plan:rollout-storage
# backyard.source:_ROLLOUT_STORAGE_V82_SOURCE
def upgrade_rollout_v82_to_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    upgrade_rollout_v82(connection, jsonl=jsonl)
    upgrade_rollout_v83(connection, jsonl=jsonl)
    upgrade_rollout_v84_to_v86(connection, jsonl=jsonl)

    # 工作区升级与冻结 Fork 都在私有候选中执行。清理和页大小切换只做一次。
    if connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0] != "delete":
        raise RuntimeError("rollout 候选未能切换 SQLite 日志，保留原件")
    # VACUUM 可能重排用于历史标记续页的隐式 rowid，发布时统一使旧游标失效。
    with connection:
        connection.execute(
            "UPDATE checkpoint_namespace_state SET projection_epoch=projection_epoch+1,updated_at=?",
            (utc_now_text(),),
        )
    configure_rollout_pages(connection)
    connection.execute("VACUUM")
    if connection.execute("PRAGMA page_size").fetchone()[0] != ROLLOUT_PAGE_SIZE:
        raise RuntimeError("rollout 候选页大小校验失败，保留原件")


# backyard.migrations:rollout.schema:84:86
# backyard.plan:rollout-storage
# backyard.source:ROLLOUT_V84_SOURCE_COMMIT
def upgrade_rollout_v84_to_v86(connection: sqlite3.Connection, *, jsonl: Path) -> None:
    upgrade_rollout_v84(connection, jsonl=jsonl)
    upgrade_rollout_v85(connection, jsonl=jsonl)


ROLLOUT_STORAGE_UPGRADES = {
    42: (_ROLLOUT_STORAGE_V42_SOURCE, upgrade_rollout_v42_to_v86),
    43: (_ROLLOUT_STORAGE_V43_SOURCE, upgrade_rollout_v43_to_v86),
    82: (_ROLLOUT_STORAGE_V82_SOURCE, upgrade_rollout_v82_to_v86),
    84: (ROLLOUT_V84_SOURCE_COMMIT, upgrade_rollout_v84_to_v86),
    85: (ROLLOUT_V85_SOURCE_COMMIT, upgrade_rollout_v85),
    86: (ROLLOUT_V86_SOURCE_COMMIT, validate_rollout_v86),
    91: (ROLLOUT_V91_SOURCE_COMMIT, upgrade_rollout_v91),
}
