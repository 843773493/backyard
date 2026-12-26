"""per-session session-control.sqlite 的 thread catalog 与 lifecycle fence owner。

本模块承载单一垂直链路的唯一实现：

- thread_catalog 的 main/child 权威指针（main row 唯一、child row 只由发布
  事务插入）；
- lifecycle_fence 的生命周期闸门（create-or-get、CAS 推进、读取）；
- 已发布 child thread 的冻结 locator 解析（thread_catalog 与
  thread_creation_records 交叉校验，任何不一致 fail closed）；
- 当前 thread_catalog GraphBinding 列完整性校验，不升级旧生成数据。

ThreadCatalogMixin 由 app.core.session_control_store.SessionControlStore 继承
装配；本模块不感知其余控制库职责（creation record / execution intent /
operation lease / owner binding / 跨 Session 通信账本）。错误分类沿用
session_control_store 约定：KeyError 目标行缺失、RuntimeError 库被外部改动或
语义冲突、ValueError 输入形态非法、TypeError 输入类型错误。

注意：会话位置与父子组织的唯一权威来源是工作区级
.bkyd/navigation/session-catalog.sqlite（session_catalog_store），本模块只保存
与其匹配的 per-session main thread 指针，不维护第二套会话层级。
"""

from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from app.abstractions.state_conflict import SessionArchiveConflictError
from app.core.identifier import validate_thread_id
from app.core.session_catalog_store.validators import (
    uuid7_embedded_utc_date,
)
from app.core.session_control_store.contracts import (
    ThreadGraphBindingRecord,
    ThreadSelection,
    ThreadSelectionChangedError,
)
from app.core.session_control_thread_catalog.search import (
    ThreadCatalogRevisionChangedError,
)
from app.core.sqlite_state import load_sql
from app.domain.reasoning_effort import REASONING_EFFORTS

__all__ = [
    "FENCE_ROW_ID",
    "LIFECYCLE_FENCE_TABLE_DDL",
    "THREAD_CATALOG_TABLE_DDL",
    "ChildThreadRow",
    "ThreadCatalogMixin",
    "fetch_fence_row",
    "read_fence_row",
    "validate_thread_relative_locator",
]


FENCE_ROW_ID = 1
logger = logging.getLogger(__name__)


def fetch_fence_row(connection: sqlite3.Connection) -> sqlite3.Row | None:
    """读取固定行 (state, generation)；缺失返回 None。

    session-control 各族的 fence 判态共用本查询，避免同一 SELECT 在
    thread catalog、operation lease 准入与宿主发布 CAS 中多处复制。
    """
    return connection.execute(
        "SELECT state, generation FROM lifecycle_fence WHERE id = ?",
        (FENCE_ROW_ID,),
    ).fetchone()


def read_fence_row(
    connection: sqlite3.Connection, *, database_path: object
) -> sqlite3.Row:
    """读取固定行；缺失抛 KeyError（fail closed，文案单点定义）。"""
    row = fetch_fence_row(connection)
    if row is None:
        raise KeyError(
            f"session control 缺少 lifecycle fence row: path={database_path}"
        )
    return row


# 当前 thread_catalog：main/child 共用唯一 catalog，旧生成数据不在此升级。
THREAD_CATALOG_TABLE_DDL = load_sql(__package__, "migrations/thread_catalog.sql")
THREAD_ARCHIVE_DDLS = tuple(
    load_sql(__package__, f"migrations/{name}.sql")
    for name in ("thread_archive_column", "thread_catalog_archived_index", "thread_catalog_metadata", "thread_catalog_revision_seed",
                 "thread_catalog_revision_insert", "thread_catalog_revision_archive",
                 "thread_archive_operations", "thread_archive_operation_target_index",
                 "thread_archive_operation_running_index")
)

LIFECYCLE_FENCE_TABLE_DDL = load_sql(__package__, "migrations/lifecycle_fence.sql")


_FENCE_STATES = ("active", "deleting")


# thread 最终 relative locator（相对 owner session 目录）：
# ``threads/YYYY/MM/DD/{thread_id}``，日期为 child UTC 创建日。
_THREAD_RELATIVE_LOCATOR_PATTERN = re.compile(
    r"^threads/(\d{4})/(\d{2})/(\d{2})/(thr_[0-9a-f]{32})$"
)


def validate_thread_relative_locator(value: str) -> None:
    """校验 thread 最终 relative locator（相对 owner session 目录）。

    形态 ``threads/YYYY/MM/DD/{thread_id}``：与
    ``validate_storage_relative_locator`` 同口径——YYYY 4 位数字、MM
    01-12、DD 按 ``calendar.monthrange`` 对应月份合法（含闰年），叶名
    thread_id 过完整验证器；child thread 按自身不可变 UTC ``created_at``
    分桶（design.md §9），不额外加 hash shard。日期段还必须与 thread_id
    内嵌的 48 bit 毫秒时间戳按 UTC 推导出的日期一致（design D4/§4.3）：
    只凭 locator 字符串自身推出，不一致即 fail-closed。
    """
    if not isinstance(value, str):
        raise TypeError(f"thread relative locator 必须是字符串: {value!r}")
    match = _THREAD_RELATIVE_LOCATOR_PATTERN.fullmatch(value)
    if match is None:
        raise ValueError(f"thread relative locator 形态非法: {value!r}")
    year_text, month_text, day_text, thread_id = match.groups()
    validate_thread_id(thread_id)
    month = int(month_text)
    if not 1 <= month <= 12:
        raise ValueError(f"thread relative locator 月份非法: {value!r}")
    day = int(day_text)
    _, last_day = calendar.monthrange(int(year_text), month)
    if not 1 <= day <= last_day:
        raise ValueError(f"thread relative locator 日期非法: {value!r}")
    locator_date = date(int(year_text), month, day)
    embedded_date = uuid7_embedded_utc_date(thread_id[4:])
    if locator_date != embedded_date:
        raise ValueError(
            "thread relative locator 日期段必须等于 thread_id 内嵌 48 bit "
            "毫秒时间戳的 UTC 日期（分桶与 id 漂移，fail-closed）: "
            f"locator={value!r}, locator_date={locator_date.isoformat()}, "
            f"embedded_date={embedded_date.isoformat()}"
        )


@dataclass(frozen=True, slots=True)
class ChildThreadRow:
    """thread_catalog child row 的只读投影（8.5-B API 投影用）。"""

    thread_id: str
    created_at: str
    title: str | None = None
    delegation_id: str | None = None
    subagent_type: str | None = None


def read_published_child_thread_locator(connection: sqlite3.Connection, thread_id: str) -> str:
    """共享已发布 child 的精确读取；维护预检不打开运行期控制库。"""
    validate_thread_id(thread_id)
    row = connection.execute(
        "SELECT tc.kind, tc.created_at, "
        "tcr.state, tcr.final_relative_locator, tcr.child_created_at "
        "FROM thread_catalog AS tc "
        "LEFT JOIN thread_creation_records AS tcr "
        "ON tcr.child_thread_id = tc.thread_id "
        "WHERE tc.thread_id = ?",
        (thread_id,),
    ).fetchone()
    if row is None:
        raise KeyError(
            "thread catalog 不存在目标 child thread: "
            f"thread_id={thread_id!r}"
        )
    if str(row["kind"]) != "child":
        raise RuntimeError(
            "目标 thread catalog 行不是 child（fail closed）: "
            f"thread_id={thread_id!r}, kind={row['kind']!r}"
        )
    if row["state"] is None:
        raise RuntimeError(
            "child thread 缺少 thread creation record（库被外部改动，"
            f"fail closed）: thread_id={thread_id!r}"
        )
    if str(row["state"]) != "published":
        raise RuntimeError(
            "child thread creation record 尚未 published（fail closed）: "
            f"thread_id={thread_id!r}, state={row['state']!r}"
        )
    locator = str(row["final_relative_locator"])
    validate_thread_relative_locator(locator)
    if str(row["created_at"]) != str(
        row["child_created_at"]
    ) or not locator.endswith(f"/{thread_id}"):
        raise RuntimeError(
            "child thread catalog 与 creation record 不一致（fail closed）: "
            f"thread_id={thread_id!r}, locator={locator!r}"
        )
    return locator


class ThreadCatalogMixin:
    """SessionControlStore 的 thread catalog 与 lifecycle fence 方法族。

    依赖宿主提供 SQLite 连接及提交后通知的事务。
    """

    database_path: Path
    _connection: sqlite3.Connection

    def _require_thread_catalog_columns(self) -> None:
        """核验 GraphBinding、Thread 选择与活动目录共同依赖的列。"""
        columns = {
            str(row["name"])
            for row in self._connection.execute(
                "PRAGMA table_xinfo(thread_catalog)"
            ).fetchall()
        }
        expected = {
            "graph_id",
            "graph_revision",
            "graph_schema_hash",
            "capability_profile_hash",
            "agent_id",
            "model_plan_id",
            "selection_revision",
            "archived_at",
            "display_title",
            "directory_pending", "directory_sort_at", "directory_accepted_at", "directory_turn_id", "directory_job_id",
            "directory_execution_id", "directory_phase", "directory_outcome", "directory_paused",
            "directory_report_id", "directory_report_outcome", "directory_report_turn_id",
        }
        present = columns & expected
        if present != expected:
            logger.error("thread_catalog 必需列不完整: path=%s missing=%s", self.database_path, sorted(expected - present))
            raise RuntimeError(
                "thread_catalog 必需列不完整: "
                f"artifact=session_control, stage=schema_columns, missing={sorted(expected - present)}"
            )

    def initialize_main_thread(
        self,
        thread_id: str,
        created_at: datetime,
        graph_binding: ThreadGraphBindingRecord,
        *,
        agent_id: str,
        model_plan_id: str,
    ) -> None:
        """create-or-get 唯一 main row：已存在且一致 → 幂等；不一致 → fail closed。

        ``thread_catalog`` 只允许 ``kind='main'``（CHECK 冻结）；main row
        的 thread_id 必须与 workspace catalog 冻结的 ``main_thread_id``
        一致（由 :meth:`verify_matches_catalog_main_thread` 复验），本方法
        保证同库内不会出现第二个 thread_id 的 main row。
        """
        validate_thread_id(thread_id)
        if not isinstance(created_at, datetime):
            raise TypeError(f"created_at 必须是 datetime: {created_at!r}")
        if not isinstance(graph_binding, ThreadGraphBindingRecord):
            raise TypeError(
                f"graph_binding 必须是 ThreadGraphBindingRecord: {graph_binding!r}"
            )
        if created_at.tzinfo is None:
            raise ValueError(f"created_at 必须带时区: {created_at!r}")
        created_at_text = created_at.isoformat()
        graph_binding_values = graph_binding.as_tuple()
        self._ensure_open()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            # R20：thread_catalog 现同时承载 child row（8.5-A），main row
            # 判定一律按 kind='main' 过滤——child row 的存在不影响 main
            # row 的 create-or-get 语义（唯一 main row 语义不变）。
            rows = self._connection.execute(
                "SELECT thread_id, kind, created_at, graph_id, graph_revision, "
                "graph_schema_hash, capability_profile_hash FROM thread_catalog "
                "WHERE kind = 'main'"
            ).fetchall()
            if not rows:
                self._connection.execute(
                    "INSERT INTO thread_catalog (thread_id, kind, created_at, "
                    "graph_id, graph_revision, graph_schema_hash, "
                    "capability_profile_hash, agent_id, model_plan_id) "
                    "VALUES (?, 'main', ?, ?, ?, ?, ?, ?, ?)",
                    (thread_id, created_at_text, *graph_binding_values, agent_id, model_plan_id),
                )
            else:
                if len(rows) > 1:
                    raise RuntimeError(
                        "session control 出现多个 main row（库被外部改动，"
                        f"fail closed）: path={self.database_path}, "
                        f"rows={[str(row['thread_id']) for row in rows]}"
                    )
                existing = rows[0]
                if (
                    str(existing["thread_id"]) != thread_id
                    or str(existing["kind"]) != "main"
                ):
                    raise RuntimeError(
                        "main row 已存在且与初始化参数不一致（拒绝覆盖，"
                        f"fail closed）: path={self.database_path}, "
                        f"existing_thread_id={existing['thread_id']!r}, "
                        f"existing_kind={existing['kind']!r}, "
                        f"requested_thread_id={thread_id!r}"
                    )
                existing_binding = self._graph_binding_record_from_row(
                    existing,
                    thread_id=thread_id,
                )
                if existing_binding is not None and existing_binding != graph_binding:
                    raise RuntimeError(
                        "main row 已存在且 GraphBinding 与初始化参数不一致"
                        "（拒绝覆盖，fail closed）: "
                        f"thread_id={thread_id!r}, existing={existing_binding!r}, "
                        f"requested={graph_binding!r}"
                    )
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")
        self._notify_committed()

    def get_thread_selection(self, thread_id: str) -> ThreadSelection:
        validate_thread_id(thread_id)
        self._ensure_open()
        row = self._connection.execute(
            "SELECT agent_id, model_plan_id, selection_revision, reasoning_effort "
            "FROM thread_catalog WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Thread 不存在: {thread_id}")
        return ThreadSelection(*row)

    def update_thread_selection(
        self, thread_id: str, expected_revision: int, *, agent_id: str, model_plan_id: str,
        reasoning_effort: str | None,
    ) -> ThreadSelection:
        self._ensure_open()
        if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"Thread 思考强度非法: {reasoning_effort!r}")
        with self._write_transaction(notify=False):
            current = self.get_thread_selection(thread_id)
            if current.revision != expected_revision:
                raise ThreadSelectionChangedError(
                    f"Thread 的 Agent 或模型方案已变更: thread_id={thread_id}, "
                    f"expected_revision={expected_revision}, revision={current.revision}"
                )
            if (current.agent_id, current.model_plan_id, current.reasoning_effort) == (
                agent_id, model_plan_id, reasoning_effort,
            ):
                return current
            fence = read_fence_row(self._connection, database_path=self.database_path)
            if fence["state"] != "active":
                raise RuntimeError(f"会话正在删除: thread_id={thread_id}")
            selection = ThreadSelection(agent_id, model_plan_id, current.revision + 1, reasoning_effort)
            self._connection.execute(
                "UPDATE thread_catalog SET agent_id = ?, model_plan_id = ?, selection_revision = ?, "
                "reasoning_effort = ? "
                "WHERE thread_id = ?",
                (selection.agent_id, selection.model_plan_id, selection.revision,
                 selection.reasoning_effort, thread_id),
            )
        self._notify_committed(thread_id=thread_id)
        return selection

    @staticmethod
    def _graph_binding_record_from_row(
        row: sqlite3.Row,
        *,
        thread_id: str,
    ) -> ThreadGraphBindingRecord | None:
        values = tuple(
            row[field]
            for field in (
                "graph_id",
                "graph_revision",
                "graph_schema_hash",
                "capability_profile_hash",
            )
        )
        missing = tuple(value is None for value in values)
        if all(missing):
            return None
        if any(missing):
            raise RuntimeError(
                "thread_catalog GraphBinding 四字段部分缺失（fail closed）: "
                f"thread_id={thread_id!r}, values={values!r}"
            )
        try:
            return ThreadGraphBindingRecord(
                graph_id=values[0],
                graph_revision=values[1],
                graph_schema_hash=values[2],
                capability_profile_hash=values[3],
            )
        except (TypeError, ValueError) as error:
            raise RuntimeError(
                "thread_catalog GraphBinding 字段非法（fail closed）: "
                f"thread_id={thread_id!r}, values={values!r}"
            ) from error

    def get_thread_graph_binding(
        self,
        thread_id: str,
    ) -> ThreadGraphBindingRecord | None:
        """读取 Thread 创建时记录的 selector；未绑定行返回 None。"""
        validate_thread_id(thread_id)
        self._ensure_open()
        row = self._connection.execute(
            "SELECT graph_id, graph_revision, graph_schema_hash, "
            "capability_profile_hash FROM thread_catalog WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            raise KeyError(
                "thread catalog 不存在目标 thread: "
                f"thread_id={thread_id!r}, path={self.database_path}"
            )
        return self._graph_binding_record_from_row(row, thread_id=thread_id)

    def initialize_fence(self, state: str = "active", generation: int = 1) -> None:
        """create-or-get 单行 fence（id=1）：已存在且一致 → no-op；不一致 → fail closed。"""
        if state not in _FENCE_STATES:
            raise ValueError(f"fence 状态非法: {state!r}")
        if not isinstance(generation, int) or isinstance(generation, bool):
            raise TypeError(f"fence generation 必须是整数: {generation!r}")
        if generation < 0:
            raise ValueError(f"fence generation 不能为负: {generation!r}")
        self._ensure_open()
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            row = fetch_fence_row(self._connection)
            if row is None:
                self._connection.execute(
                    "INSERT INTO lifecycle_fence (id, state, generation) "
                    "VALUES (?, ?, ?)",
                    (FENCE_ROW_ID, state, generation),
                )
            elif str(row["state"]) != state or int(row["generation"]) != generation:
                raise RuntimeError(
                    "fence 已存在且与初始化参数不一致（拒绝覆盖，fail closed）: "
                    f"path={self.database_path}, "
                    f"existing_state={row['state']!r}, "
                    f"existing_generation={row['generation']!r}, "
                    f"requested_state={state!r}, "
                    f"requested_generation={generation!r}"
                )
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")
        self._notify_committed()

    def cas_fence_transition(self, expected_generation: int, new_state: str) -> bool:
        """CAS 推进 fence 状态（语义对齐 R10
        ``SessionLifecycleFence.cas_transition``，8.1-B 删除流 drain 使用）。

        - ``active → deleting`` 且 ``generation`` 匹配 → 推进为
          ``deleting`` 并 generation+1，返回 ``True``；
        - ``deleting → active`` 恒拒绝（不可复活）返回 ``False``；
        - generation 不匹配返回 ``False``（fence 保持不变）；
        - 非法 ``new_state`` 抛 ``ValueError``；
        - fence row 缺失抛 ``KeyError``（fail closed，与 :meth:`get_fence`
          一致——缺失的 fence 不是可 CAS 的 active fence）。

        事务纪律（R14 审查 M1 修复）：先以只读查询判态，False / KeyError
        失败路径在开启任何写事务前返回或抛出，不遗留打开事务、不持有
        RESERVED 写锁；仅确定要推进时才 ``BEGIN IMMEDIATE``，并在写事务
        内复核判态后 UPDATE——复核不匹配时 ROLLBACK 后返回 ``False``，
        推进判定与写入始终同处一个写事务（CAS 原子性不受先读后写影响）。
        """
        if new_state not in _FENCE_STATES:
            raise ValueError(f"fence 目标状态非法: {new_state!r}")
        if not isinstance(expected_generation, int) or isinstance(
            expected_generation, bool
        ):
            raise TypeError(f"expected_generation 必须是整数: {expected_generation!r}")
        self._ensure_open()
        # 只读判态：连接为 isolation_level=None，裸 SELECT 不开启事务，
        # 失败路径因此天然无事务可泄漏（同实例可直接重试 CAS）。
        row = read_fence_row(self._connection, database_path=self.database_path)
        state = str(row["state"])
        generation = int(row["generation"])
        # active→deleting 是唯一合法转移（deleting→active 不可复活）。
        if state != "active" or new_state != "deleting":
            return False
        if generation != expected_generation:
            return False
        # 确定要推进才开写事务；事务内复核，防止只读判态与 BEGIN
        # IMMEDIATE 之间 fence 被其他写者改变导致误推进。
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            row = read_fence_row(self._connection, database_path=self.database_path)
            state = str(row["state"])
            generation = int(row["generation"])
            proceed = (
                state == "active"
                and new_state == "deleting"
                and generation == expected_generation
            )
            if proceed:
                self._connection.execute(
                    "UPDATE lifecycle_fence SET state = ?, generation = ? WHERE id = ?",
                    (new_state, generation + 1, FENCE_ROW_ID),
                )
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        if not proceed:
            # 复核不匹配（并发穿插）：整体回滚，fence 保持不变。
            self._connection.execute("ROLLBACK")
            return False
        self._connection.execute("COMMIT")
        self._notify_committed()
        return True

    def get_main_thread(self) -> sqlite3.Row:
        """返回唯一 main row；缺失抛 KeyError，多行抛 RuntimeError（库损坏）。

        R20：按 ``kind='main'`` 过滤——thread_catalog 现同时承载 child
        row（8.5-A），child row 的存在不改变 main row 读取语义。
        """
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT thread_id, kind, created_at FROM thread_catalog WHERE kind = 'main'"
        ).fetchall()
        if not rows:
            raise KeyError("session control 缺少 main row")
        if len(rows) > 1:
            raise RuntimeError(
                "session control 出现多个 main row（库被外部改动，fail closed）: "
                f"rows={[str(row['thread_id']) for row in rows]}"
            )
        return rows[0]

    def get_published_child_thread_locator(self, thread_id: str) -> str:
        """返回已发布 child thread 的冻结 locator。

        ``thread_catalog`` 只提供 child 的可见性提交点，物理定位必须继续
        读取同一发布事务冻结的 ``thread_creation_records``。缺少任一行、
        record 未发布或两者的创建时间不一致，都表示控制库被外部改动，
        解析器必须 fail closed。
        """
        self._ensure_open()
        return read_published_child_thread_locator(self._connection, thread_id)

    def get_fence(self) -> tuple[str, int]:
        """返回 (state, generation)；缺失抛 KeyError。"""
        self._ensure_open()
        row = read_fence_row(self._connection, database_path=self.database_path)
        return str(row["state"]), int(row["generation"])

    def verify_matches_catalog_main_thread(self, main_thread_id: str) -> None:
        """校验 main row thread_id == workspace catalog 冻结的 main_thread_id。

        design.md §9：workspace catalog 的 ``main_thread_id`` 是唯一对外
        权威指针，session-control 只保存与其匹配且 kind 唯一的 main row，
        不维护第二个可独立修改的 main pointer；不符即 fail closed。
        """
        validate_thread_id(main_thread_id)
        row = self.get_main_thread()
        actual = str(row["thread_id"])
        if actual != main_thread_id:
            raise RuntimeError(
                "session control main row 与 workspace catalog 冻结的 "
                "main_thread_id 不一致（fail closed）: "
                f"control_thread_id={actual!r}, catalog_main_thread_id={main_thread_id!r}"
            )

    def get_thread_catalog_revision(self) -> int:
        """读取与目录写入一起提交的单调版本。"""
        self._ensure_open()
        return int(self._connection.execute(
            "SELECT revision FROM thread_catalog_metadata WHERE id = 1"
        ).fetchone()[0])

    def queue_catalog_scope(self, main_thread_id: str) -> tuple[int, tuple[str, ...]]:
        """同次读取队列成员及聚合基数，已删除成员的最后贡献保留在基数中。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT thread.thread_id, thread.kind, metadata.revision + metadata.retired_queue_revision "
            "FROM thread_catalog AS thread CROSS JOIN thread_catalog_metadata AS metadata "
            "WHERE metadata.id=1 AND thread.deletion_revision IS NULL "
            "ORDER BY thread.kind DESC, thread.created_at, thread.thread_id",
        ).fetchall()
        if not rows or (rows[0][0], rows[0][1]) != (main_thread_id, "main"):
            raise RuntimeError(f"队列成员与工作区 catalog 冻结的主 Thread 不一致: {main_thread_id}")
        return rows[0][2], tuple(row[0] for row in rows)

    def maintenance_thread_range(self, *, after: str, limit: int) -> tuple[tuple[str, bool], ...]:
        """已有历史补登记按主键推进，包含归档 Thread。"""
        self._ensure_open()
        return tuple((row[0], bool(row[1])) for row in self._connection.execute(
            "SELECT thread_id, deletion_revision IS NULL FROM thread_catalog "
            "WHERE thread_id>? ORDER BY thread_id LIMIT ?",
            (after, limit),
        ))

    def thread_archive_state(self, thread_id: str) -> sqlite3.Row:
        self._ensure_open()
        row = self._connection.execute(
            "SELECT kind, archived_at, display_title, deletion_revision, EXISTS ("
            "SELECT 1 FROM thread_archive_operations AS operation "
            "WHERE operation.thread_id = target.thread_id AND operation.state = 'running'"
            ") AS pending FROM thread_catalog AS target WHERE target.thread_id = ?",
            (thread_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Thread 不存在: {thread_id}")
        return row

    def require_thread_present(self, session_id: str, thread_id: str) -> sqlite3.Row:
        """精确读入口和新工作准入共用逻辑存在性。"""
        state = self.thread_archive_state(thread_id)
        if state["deletion_revision"] is not None:
            raise SessionArchiveConflictError("thread_deleted", session_id, thread_id, "Thread 已删除")
        return state

    def require_thread_archive_open(
        self, session_id: str, thread_id: str, *, allow_archived: bool = False,
    ) -> sqlite3.Row:
        state = self.require_thread_present(session_id, thread_id)
        if not allow_archived and state["archived_at"] is not None:
            raise SessionArchiveConflictError("thread_archived", session_id, thread_id, "Thread 已归档，请先恢复 Thread")
        if state["pending"]:
            raise SessionArchiveConflictError("archive_in_progress", session_id, thread_id, "Thread 正在归档，请等待停止收尾")
        return state

    def protected_child_thread(self) -> tuple[str, bool] | None:
        row = self._connection.execute(
            "SELECT thread_id, 1 FROM thread_catalog WHERE kind = 'child' AND archived_at IS NOT NULL AND deletion_revision IS NULL "
            "UNION ALL SELECT thread_id, 0 FROM thread_archive_operations WHERE state = 'running' LIMIT 1"
        ).fetchone()
        return (row[0], bool(row[1])) if row is not None else None

    def thread_archive_operation(
        self, thread_id: str, *, identity: tuple[str, str, str] | None = None,
    ) -> sqlite3.Row | None:
        if identity is None:
            return self._connection.execute(
                "SELECT * FROM thread_archive_operations WHERE thread_id = ? ORDER BY sequence DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return self._connection.execute(
            "SELECT * FROM thread_archive_operations "
            "WHERE thread_id = ? AND gateway_id = ? AND actor = ? AND operation_id = ?",
            (thread_id, *identity),
        ).fetchone()

    def running_thread_archives(self) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT * FROM thread_archive_operations WHERE state = 'running'",
        ).fetchall()

    def latest_thread_archive_sequence(self, thread_id: str) -> int:
        """恢复 Thread 后仍可核对最后一次已生效的归档边界。"""
        return self._connection.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM thread_archive_operations "
            "WHERE thread_id=? AND archived=1 AND state='committed'",
            (thread_id,),
        ).fetchone()[0]

    def active_thread_archive_operations(self, thread_ids: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
        return self._connection.execute(
            "SELECT operation.* FROM thread_catalog AS target "
            "JOIN thread_archive_operations AS operation ON operation.sequence = ("
            "SELECT sequence FROM thread_archive_operations WHERE thread_id = target.thread_id "
            "ORDER BY sequence DESC LIMIT 1) WHERE target.kind = 'child' AND target.archived_at IS NULL "
            "AND target.deletion_revision IS NULL"
            + (" AND target.thread_id IN (SELECT value FROM json_each(?))" if thread_ids is not None else ""),
            (json.dumps(thread_ids),) if thread_ids is not None else (),
        ).fetchall()

    def begin_thread_archive(
        self, session_id: str, thread_id: str, *, identity: tuple[str, str, str],
        session_revision: int, thread_revision: int, archived: bool,
    ) -> sqlite3.Row:
        with self._write_transaction(notify=False):
            row = self.require_thread_archive_open(session_id, thread_id, allow_archived=True)
            revision = self.get_thread_catalog_revision()
            if thread_revision != revision:
                raise ThreadCatalogRevisionChangedError(session_id, thread_revision, revision)
            if row["kind"] != "child":
                raise ValueError(f"主 Thread 随会话归档与恢复: thread_id={thread_id}")
            state = "running" if archived and row["archived_at"] is None else "committed"
            if not archived and row["archived_at"] is not None:
                self._connection.execute("UPDATE thread_catalog SET archived_at = NULL WHERE thread_id = ?", (thread_id,))
            return self._connection.execute(
                "INSERT INTO thread_archive_operations "
                "(thread_id, gateway_id, actor, operation_id, archived, session_node_revision, thread_catalog_revision, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING *",
                (thread_id, *identity, archived, session_revision, thread_revision, state),
            ).fetchone()

    def update_thread_archive(self, sequence: int, *, state: str, error_detail: str | None = None) -> None:
        with self._write_transaction(notify=False):
            row = self._connection.execute(
                "UPDATE thread_archive_operations SET state = ?, error_detail = ?, receipt_revision = receipt_revision + 1 "
                "WHERE sequence = ? AND state = 'running' RETURNING thread_id",
                (state, error_detail, sequence),
            ).fetchone()
            if row is None:
                recorded = self._connection.execute(
                    "SELECT 1 FROM thread_archive_operations WHERE sequence = ?", (sequence,),
                ).fetchone()
                if recorded is None:
                    raise KeyError(f"Thread 归档操作不存在: sequence={sequence}")
                # 提交结果未知时按原序号核对，已提交终态不接受改写。
                return
            if state == "committed":
                self._connection.execute(
                    "UPDATE thread_catalog SET archived_at = ? WHERE thread_id = ?",
                    (datetime.now(UTC).isoformat(), row["thread_id"]),
                )

    def list_child_thread_rows(
        self, *, include_archived: bool = True, thread_ids: tuple[str, ...] | None = None,
    ) -> tuple[ChildThreadRow, ...]:
        """精确内部枚举默认包含归档，普通发现显式收窄。"""
        self._ensure_open()
        rows = self._connection.execute(
            "SELECT thread.thread_id, thread.created_at, thread.display_title, creation.delegation_id, "
            "json_extract(creation.task_seed, '$.subagent_type') AS subagent_type "
            "FROM thread_catalog AS thread "
            "LEFT JOIN thread_creation_records AS creation ON creation.child_thread_id=thread.thread_id "
            "WHERE thread.kind='child' AND thread.deletion_revision IS NULL AND (? OR thread.archived_at IS NULL)"
            + (" AND thread.thread_id IN (SELECT value FROM json_each(?))" if thread_ids is not None else "")
            + " ORDER BY thread.created_at, thread.thread_id",
            (include_archived,) if thread_ids is None else (include_archived, json.dumps(thread_ids)),
        ).fetchall()
        return tuple(
            ChildThreadRow(
                thread_id=str(row["thread_id"]),
                created_at=str(row["created_at"]),
                title=row["display_title"],
                delegation_id=row["delegation_id"],
                subagent_type=row["subagent_type"],
            )
            for row in rows
        )

    def apply_auto_child_title(self, thread_id: str, *, creation_key: str,
                               expected_title: str, title: str) -> None:
        """由原 Session 准入保护父生命周期；普通 child 名称只由本事务写入。"""
        with self._write_transaction(notify=False):
            updated = self._connection.execute(
                "UPDATE thread_catalog SET display_title=? WHERE thread_id=? AND kind='child' "
                "AND archived_at IS NULL AND deletion_revision IS NULL AND display_title=? AND display_title IS NOT ? "
                "AND EXISTS (SELECT 1 FROM thread_creation_records creation WHERE creation.child_thread_id=thread_catalog.thread_id "
                "AND creation.thread_creation_idempotency_key=? AND creation.state='published' AND creation.purpose='fork' "
                "AND json_extract(creation.request_intent_json,'$.request.naming_intent')='after_publish') "
                "AND NOT EXISTS (SELECT 1 FROM thread_archive_operations operation "
                "WHERE operation.thread_id=thread_catalog.thread_id AND operation.archived=1 "
                "AND operation.state IN ('running','committed'))",
                (title, thread_id, expected_title, title, creation_key),
            ).rowcount
        if updated:
            self.notify_thread_directory_change(self.database_path, affected=(thread_id,))
