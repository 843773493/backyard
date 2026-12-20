"""Execution admission 的唯一读取与因果游标校验。"""

from __future__ import annotations

import json
import sqlite3

from app.domain.itemized.enums import CommitKind, SemanticKind, TurnScope
from app.domain.itemized.execution_admission import (
    ExecutionAdmission,
    ExecutionAdmissionCursor,
    internal_execution_request_preimage,
    turn_admission_payload_hash,
)
from app.domain.itemized.hashing import sha256_jcs, validate_hash_token
from app.domain.itemized.records import CanonicalItemRecord
from app.services.infrastructure.rollout_context.storage.catalog.history_scope import (
    current_scope,
    require_historical_scope,
)
from app.services.infrastructure.rollout_context.storage.primitives import (
    RolloutNotMaterializedError,
    RolloutReadSnapshot,
)
from app.services.infrastructure.rollout_context.storage.serialization import (
    json_mapping,
)
from app.services.infrastructure.rollout_context.storage.transaction import (
    load_committed_idempotency_commit,
    read_committed_item_identities,
    strict_optional_text,
    strict_text,
)


def acceptance_metadata(
    connection: sqlite3.Connection, *, turn_id: str, ingress_id: str | None, acceptance_key: str,
) -> tuple[dict[str, object], int] | None:
    rows = connection.execute(
        "SELECT metadata_json FROM storage_commits WHERE commit_kind=? AND subject_id=? AND idempotency_key=?",
        (CommitKind.ACCEPTANCE.value, turn_id, acceptance_key),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError("acceptance commit 不唯一")
    metadata = dict(json_mapping(rows[0][0], field="acceptance.metadata"))
    identity = {"accepted_ingress_id": ingress_id, "turn_id": turn_id}
    # TODO：旧已封存准入的可选选集仅参与原提交校验，历史保留期间不改写。
    if {key: value for key, value in metadata.items() if key != "runtime_notice_selection"} != identity:
        raise RuntimeError("acceptance metadata identity 不一致")
    commit = load_committed_idempotency_commit(
        connection, commit_kind=CommitKind.ACCEPTANCE.value, subject_id=turn_id,
        idempotency_key=acceptance_key, commit_mode="item_bearing", outcome=None, metadata=metadata, item_count=1,
    )
    if commit is None:
        raise RuntimeError("acceptance 未提交")
    return metadata, commit.commit_id


class RolloutExecutionAdmissionReadMixin:
    """Execution admission 的唯一读取与因果游标校验。"""

    def internal_execution_admission_preimage(
        self, connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        checkpoint_ns: str, execution_id: str, job_id: str, admission_key: str,
        admission_hash: str,
    ) -> dict[str, object]:
        """本地与历史 execution 共用原始 admission commit 和原 scope 的冻结 preimage。"""
        require_historical_scope(connection, session_id, thread_id)
        metadata_rows = connection.execute(
            "SELECT metadata_json FROM storage_commits WHERE commit_kind = ? "
            "AND subject_id = ? AND idempotency_key = ?",
            (CommitKind.EXECUTION_ADMISSION.value, execution_id, f"internal-admission:{admission_key}"),
        ).fetchall()
        if len(metadata_rows) != 1:
            raise RuntimeError("fork source internal execution 缺少唯一 request admission commit")
        metadata = json_mapping(metadata_rows[0][0], field="source.internal.admission.metadata")
        request_input = metadata.get("request_input")
        if not isinstance(request_input, dict):
            raise RuntimeError("fork source internal admission 缺少冻结 request input")  # noqa: TRY004
        preimage = internal_execution_request_preimage(
            session_id=session_id, thread_id=thread_id, execution_id=execution_id,
            job_id=job_id, admission_idempotency_key=admission_key,
            request_input=request_input,
        )
        expected_hash = sha256_jcs(preimage)
        if expected_hash != validate_hash_token(admission_hash, "source.internal.admission_hash"):
            raise RuntimeError("fork source internal admission hash 与冻结 request 不一致")
        notice_id = strict_optional_text(metadata.get("notice_item_id"), field="source.internal.notice_item_id")
        is_notice = request_input["kind"] == "runtime_notice"
        if is_notice != (notice_id is not None):
            raise RuntimeError("fork source internal input kind 与 notice identity 不一致")
        commit = load_committed_idempotency_commit(
            connection, commit_kind=CommitKind.EXECUTION_ADMISSION.value,
            subject_id=execution_id, idempotency_key=f"internal-admission:{admission_key}",
            commit_mode="item_bearing" if is_notice else "metadata_only", outcome=None,
            metadata={"execution_id": execution_id, "job_id": job_id,
                      "notice_item_id": notice_id, "request_input": request_input},
            item_count=1 if is_notice else 0,
        )
        if commit is None:
            raise RuntimeError("fork source internal request 与冻结 admission commit 不一致")
        committed_items = read_committed_item_identities(connection, commit_id=commit.commit_id)
        if not is_notice:
            if committed_items:
                raise RuntimeError("fork source 引用型 internal admission 不得含 canonical item")
            return preimage
        storage_session, storage_thread = current_scope(connection)
        notice = self._storage._read_canonical_item_from_catalog(
            connection, session_id=storage_session, thread_id=storage_thread,
            checkpoint_ns=checkpoint_ns, item_id=notice_id,
        )
        binding = connection.execute(
            "SELECT execution_id FROM item_catalog WHERE item_id = ?", (notice_id,),
        ).fetchone()
        if (notice.semantic_kind != SemanticKind.RUNTIME_NOTICE or notice.turn_id is not None
            or notice.turn_scope != TurnScope.PENDING_NEXT_TURN
            or request_input != {"kind": "runtime_notice", "payload": notice.payload}
            or binding != (execution_id,)
            or committed_items
            != ((notice_id, notice.content_hash, notice.item_sequence),)):
            raise RuntimeError("fork source internal notice 与冻结 admission commit 不一致")
        return preimage


    def execution_admission_cursor(
        self, admission: ExecutionAdmission, *, connection: sqlite3.Connection,
        checkpoint_ns: str = "",
    ) -> ExecutionAdmissionCursor:
        """由唯一准入提交冻结 typed fence，不把 item 或任意 commit 当作准入顺序。"""
        stored = self._read_execution_admission_connection(
            connection, session_id=admission.session_id, thread_id=admission.thread_id,
            execution_id=admission.execution_id, checkpoint_ns=checkpoint_ns,
        )
        if stored != admission:
            raise ValueError("准入游标与权威 execution identity 不一致")
        resumed = connection.execute(
            "SELECT resumed_from_execution_id FROM executions WHERE execution_id=?", (admission.execution_id,),
        ).fetchone()
        if admission.execution_origin == "turn" and resumed[0] is not None:
            kind, subject, key = CommitKind.EXECUTION_ADMISSION.value, admission.execution_id, admission.admission_idempotency_key
            metadata = {"job_id": admission.job_id, "turn_id": admission.turn_id, "previous_execution_id": resumed[0]}
            mode, item_ids = "metadata_only", ()
        elif admission.execution_origin == "turn":
            root = connection.execute(
                "SELECT acceptance.accepted_ingress_id, acceptance.acceptance_idempotency_key, "
                "acceptance.payload_hash, turn.root_input_item_id, item.content_hash, item.item_sequence "
                "FROM turn_acceptances AS acceptance JOIN turn_records AS turn "
                "ON turn.session_id=acceptance.session_id AND turn.thread_id=acceptance.thread_id "
                "AND turn.turn_id=acceptance.turn_id LEFT JOIN item_catalog AS item "
                "ON item.item_id=turn.root_input_item_id AND item.turn_id=turn.turn_id "
                "WHERE turn.session_id=? AND turn.thread_id=? AND turn.turn_id=?",
                (admission.session_id, admission.thread_id, admission.turn_id),
            ).fetchone()
            if root is None or root[2] != root[4]:
                raise RuntimeError("准入游标缺少一致的 acceptance/root")
            kind, subject, key = CommitKind.ACCEPTANCE.value, admission.turn_id, strict_text(
                root[1], field="turn_acceptances.acceptance_idempotency_key",
            )
            frozen = acceptance_metadata(
                connection, turn_id=admission.turn_id, ingress_id=root[0], acceptance_key=key,
            )
            if frozen is None:
                raise RuntimeError("准入游标缺少冻结 acceptance commit")
            metadata = frozen[0]
            item_ids = ((root[3], root[4], root[5]),)
            mode = "item_bearing"
        else:
            kind, subject, key = CommitKind.EXECUTION_ADMISSION.value, admission.execution_id, f"internal-admission:{admission.admission_idempotency_key}"
            rows = connection.execute(
                "SELECT metadata_json FROM storage_commits WHERE commit_kind=? AND subject_id=? AND idempotency_key=?",
                (kind, subject, key),
            ).fetchall()
            if len(rows) != 1:
                raise RuntimeError(f"internal 准入游标缺少唯一提交: execution_id={admission.execution_id}")
            metadata = json.loads(strict_text(rows[0][0], field="storage_commits.metadata_json"))
            if not isinstance(metadata, dict):
                raise RuntimeError("internal 准入提交 metadata 必须是对象")
            request_input = metadata.get("request_input")
            if not isinstance(request_input, dict):
                raise RuntimeError("internal 准入提交缺少冻结 request input")
            expected_hash = connection.execute(
                "SELECT admission_payload_hash FROM executions WHERE execution_id=?",
                (admission.execution_id,),
            ).fetchone()[0]
            self.internal_execution_admission_preimage(
                connection, session_id=admission.session_id, thread_id=admission.thread_id,
                checkpoint_ns=checkpoint_ns, execution_id=admission.execution_id,
                job_id=admission.job_id, admission_key=admission.admission_idempotency_key,
                admission_hash=expected_hash,
            )
            notice_id = strict_optional_text(metadata.get("notice_item_id"), field="internal.notice_item_id")
            is_notice = request_input["kind"] == "runtime_notice"
            if is_notice != (notice_id is not None) or metadata != {
                "execution_id": admission.execution_id, "job_id": admission.job_id,
                "notice_item_id": notice_id, "request_input": request_input,
            }:
                raise RuntimeError("internal 准入提交与 execution/notice identity 不一致")
            mode = "item_bearing" if is_notice else "metadata_only"
            item_ids = ()
            if notice_id is not None:
                notice = connection.execute(
                    "SELECT item_id,content_hash,item_sequence FROM item_catalog "
                    "WHERE item_id=? AND execution_id=? AND semantic_kind='runtime_notice' "
                    "AND turn_scope='pending_next_turn' AND turn_id IS NULL",
                    (notice_id, admission.execution_id),
                ).fetchone()
                if notice is None:
                    raise RuntimeError("internal 准入游标缺少同 execution 的 notice")
                storage_session, storage_thread = current_scope(connection)
                item = self._storage._read_canonical_item_from_catalog(
                    connection, session_id=storage_session, thread_id=storage_thread,
                    checkpoint_ns=checkpoint_ns, item_id=notice_id,
                )
                if request_input != {"kind": "runtime_notice", "payload": item.payload}:
                    raise RuntimeError("internal 准入游标与本地冻结 notice payload 不一致")
                item_ids = (tuple(notice),)
        rows = connection.execute(
            "SELECT commit_id FROM storage_commits WHERE commit_kind=? AND subject_id=? AND idempotency_key=?",
            (kind, subject, key),
        ).fetchall()
        if len(rows) != 1:
            raise RuntimeError(f"准入游标缺少唯一 typed commit: execution_id={admission.execution_id}")
        commit = load_committed_idempotency_commit(
            connection, commit_kind=kind, subject_id=subject, idempotency_key=key,
            commit_mode=mode, outcome=None, metadata=metadata, item_count=len(item_ids),
        )
        if commit is None or read_committed_item_identities(connection, commit_id=commit.commit_id) != item_ids:
            raise RuntimeError("准入游标提交与 root/notice item binding 不一致")
        return ExecutionAdmissionCursor(admission, commit.commit_id, kind)


    def execution_context_fence(
        self, admission: ExecutionAdmission, *, connection: sqlite3.Connection,
        checkpoint_ns: str = "",
    ) -> tuple[ExecutionAdmissionCursor, frozenset[str]]:
        """一次核验准入游标与未来排除集，供上下文选择共用同一因果边界。"""
        cursor = self.execution_admission_cursor(admission, connection=connection, checkpoint_ns=checkpoint_ns)
        dispatch = connection.execute(
            "SELECT dispatch_order FROM execution_queue WHERE execution_id=?", (admission.execution_id,),
        ).fetchone()
        excluded: set[str] = set()
        if dispatch is not None:
            if dispatch[0] is None:
                raise RuntimeError("执行尚未领取，不能组装上下文")
            # 因果边界跟随实际领取顺序；尚未消费的早到输入也必须排除。
            rows = connection.execute(
                "WITH future AS (SELECT execution_id FROM execution_queue WHERE checkpoint_ns=? AND dispatch_order IS NULL "
                "UNION ALL SELECT execution_id FROM execution_queue WHERE checkpoint_ns=? AND dispatch_order>?) "
                "SELECT item.item_id FROM future f JOIN item_catalog item ON item.execution_id=f.execution_id "
                "WHERE f.execution_id<>? UNION SELECT item.item_id FROM future f "
                "JOIN executions e ON e.execution_id=f.execution_id JOIN item_catalog item ON item.turn_id=e.turn_id "
                "WHERE f.execution_id<>? AND e.resumed_from_execution_id IS NULL",
                (checkpoint_ns, checkpoint_ns, dispatch[0], admission.execution_id, admission.execution_id),
            ).fetchall()
            excluded.update(row[0] for row in rows)
        else:
            # 按提交主键定位未来准入，再核候选的正文与身份；不为排除未来输入重读全部旧准入。
            # NOT INDEXED 保持主键范围读取，避免按 commit_kind 索引扫描全部同类历史提交。
            rows = connection.execute(
                "SELECT execution.execution_id FROM storage_commits AS commit_record NOT INDEXED "
                "CROSS JOIN executions AS execution ON execution.execution_id IN ("
                "SELECT execution_id FROM executions WHERE execution_id=commit_record.subject_id "
                "AND execution_origin='internal' AND commit_record.commit_kind='execution_admission' "
                "UNION ALL SELECT execution_id FROM executions WHERE turn_id=commit_record.subject_id "
                "AND execution_origin='turn' AND commit_record.commit_kind='acceptance') "
                "LEFT JOIN turn_records AS turn ON turn.turn_id=execution.turn_id "
                "AND turn.session_id=execution.session_id AND turn.thread_id=execution.thread_id "
                "WHERE commit_record.commit_id>? AND commit_record.commit_kind IN ('execution_admission','acceptance') "
                "AND execution.session_id=? AND execution.thread_id=? "
                "AND (execution.execution_origin='internal' OR execution.execution_id=turn.initial_execution_id OR turn.turn_id IS NULL)",
                (cursor.commit_id, admission.session_id, admission.thread_id),
            ).fetchall()
            for row in rows:
                # 当前准入已在本次排除计算开始时核验，不在历史枚举中再次读取正文与提交。
                if row[0] == admission.execution_id:
                    continue
                future = self._read_execution_admission_connection(
                    connection, session_id=admission.session_id, thread_id=admission.thread_id,
                    execution_id=strict_text(row[0], field="executions.execution_id"),
                    checkpoint_ns=checkpoint_ns,
                )
                future_cursor = self.execution_admission_cursor(future, connection=connection, checkpoint_ns=checkpoint_ns)
                if future_cursor.commit_id <= cursor.commit_id:
                    continue
                items = connection.execute(
                    "SELECT item_id FROM item_catalog WHERE execution_id=? "
                    "OR (? IS NOT NULL AND turn_id=?)",
                    (future.execution_id, future.turn_id, future.turn_id),
                ).fetchall()
                excluded.update(strict_text(item[0], field="item_catalog.item_id") for item in items)
        return cursor, frozenset(excluded)


    def accepted_user_input(
        self, session_id: str, *, thread_id: str, job_id: str, checkpoint_ns: str = "",
        snapshot: RolloutReadSnapshot | None = None,
    ) -> tuple[ExecutionAdmission, CanonicalItemRecord]:
        """读取 acceptance 已冻结的任务根输入，包括用户与自动任务。"""
        session_id = strict_text(session_id, field="session_id")
        thread_id = self._storage.fork_paths.thread_identity(session_id, strict_text(thread_id, field="thread_id"))
        job_id = strict_text(job_id, field="job_id")
        checkpoint_ns = strict_text(checkpoint_ns, field="checkpoint_ns", allow_empty=True)
        try:
            with self._storage.read_connection(session_id, thread_id, checkpoint_ns, snapshot=snapshot) as connection:
                admission = self._read_execution_admission_for_job_connection(
                    connection, session_id=session_id, thread_id=thread_id,
                    job_id=job_id, checkpoint_ns=checkpoint_ns,
                )
                if admission.execution_origin != "turn" or admission.turn_id is None:
                    raise ValueError("读取任务根输入必须提供已准入的任务 Turn")
                root = connection.execute(
                    "SELECT turn.root_input_item_id, acceptance.payload_hash "
                    "FROM turn_records AS turn JOIN turn_acceptances AS acceptance "
                    "ON acceptance.session_id=turn.session_id AND acceptance.thread_id=turn.thread_id "
                    "AND acceptance.turn_id=turn.turn_id WHERE turn.session_id=? AND turn.thread_id=? AND turn.turn_id=?",
                    (admission.session_id, admission.thread_id, admission.turn_id),
                ).fetchone()
                if root is None:
                    raise RuntimeError("任务执行缺少同 owner 的 acceptance/root")
                item = self._storage.read_items(
                    admission.session_id, admission.thread_id, checkpoint_ns=checkpoint_ns,
                    item_ids=(strict_text(root[0], field="turn_records.root_input_item_id"),),
                    connection=connection,
                )[0]
                if (item.semantic_kind not in {SemanticKind.USER_INPUT, SemanticKind.TASK_INPUT} or item.turn_scope != TurnScope.TURN_ROOT
                        or item.turn_id != admission.turn_id or item.content_hash != root[1]):
                    raise RuntimeError("已接受的任务根输入与 Turn/acceptance 不一致")
                return admission, item
        except RolloutNotMaterializedError as error:
            raise KeyError(f"Job execution admission 不存在: session_id={session_id!r}, thread_id={thread_id!r}, job_id={job_id!r}, checkpoint_ns={checkpoint_ns!r}") from error


    def execution_admission_for_job(
        self,
        session_id: str,
        *,
        thread_id: str,
        job_id: str,
        checkpoint_ns: str = "",
    ) -> ExecutionAdmission:
        """按精确 owner 和 Job 查唯一准入，不从 trace 或 main 别名补身份。"""
        session_id = strict_text(session_id, field="session_id")
        owner_thread_id = self._storage.fork_paths.thread_identity(session_id, strict_text(thread_id, field="thread_id"))
        job_id = strict_text(job_id, field="job_id")
        checkpoint_ns = strict_text(
            checkpoint_ns, field="checkpoint_ns", allow_empty=True
        )
        owner = (
            f"session_id={session_id!r}, thread_id={owner_thread_id!r}, "
            f"job_id={job_id!r}, checkpoint_ns={checkpoint_ns!r}"
        )
        try:
            with self._storage.read_connection(
                session_id, owner_thread_id, checkpoint_ns, stable_metadata=True,
            ) as connection:
                return self._read_execution_admission_for_job_connection(
                    connection, session_id=session_id, thread_id=owner_thread_id,
                    job_id=job_id, checkpoint_ns=checkpoint_ns,
                )
        except RolloutNotMaterializedError as error:
            raise KeyError(f"Job execution admission 不存在: {owner}") from error

    def _read_execution_admission_for_job_connection(
        self, connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        job_id: str, checkpoint_ns: str,
    ) -> ExecutionAdmission:
        """Job 定位和完整准入校验共用当前事务，正文 reader 直接复用。"""
        rows = connection.execute(
            "SELECT execution_id FROM executions "
            "WHERE session_id = ? AND thread_id = ? AND job_id = ? "
            "ORDER BY execution_id LIMIT 2", (session_id, thread_id, job_id),
        ).fetchall()
        owner = f"session_id={session_id!r}, thread_id={thread_id!r}, job_id={job_id!r}, checkpoint_ns={checkpoint_ns!r}"
        if not rows:
            raise KeyError(f"Job execution admission 不存在: {owner}")
        if len(rows) != 1:
            raise RuntimeError(f"Job execution admission 不唯一: {owner}")
        return self._read_execution_admission_connection(
            connection, session_id=session_id, thread_id=thread_id,
            execution_id=strict_text(rows[0][0], field="executions.execution_id"),
            checkpoint_ns=checkpoint_ns,
        )


    def execution_admission(
        self,
        session_id: str,
        *,
        thread_id: str,
        execution_id: str,
        checkpoint_ns: str = "",
        writer_connection: sqlite3.Connection | None = None,
    ) -> ExecutionAdmission:
        """读取并核验指定 owner 下的执行准入。"""
        session_id = strict_text(session_id, field="session_id")
        owner_thread_id = self._storage.fork_paths.thread_identity(session_id, strict_text(thread_id, field="thread_id"))
        execution_id = strict_text(execution_id, field="execution_id")
        checkpoint_ns = strict_text(
            checkpoint_ns,
            field="checkpoint_ns",
            allow_empty=True,
        )
        with self._storage.read_connection(session_id, owner_thread_id, checkpoint_ns, connection=writer_connection) as connection:
            return self._read_execution_admission_connection(
                connection, session_id=session_id, thread_id=owner_thread_id,
                execution_id=execution_id, checkpoint_ns=checkpoint_ns,
            )


    def _read_execution_admission_connection(
        self, connection: sqlite3.Connection, *, session_id: str, thread_id: str,
        execution_id: str, checkpoint_ns: str = "",
    ) -> ExecutionAdmission:
        """同一只读 loader 核当前或本地冻结历史 scope；不借历史身份取得 writer。"""
        require_historical_scope(connection, session_id, thread_id)
        self._storage._require_current_rollout_format(connection)
        row = connection.execute(
            "SELECT turn_id, execution_origin, job_id, "
            "admission_idempotency_key, admission_payload_hash, accepted_ingress_id "
            "FROM executions WHERE session_id = ? AND thread_id = ? AND execution_id = ?",
            (session_id, thread_id, execution_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"execution admission 不存在: {execution_id}")
        turn_id = strict_optional_text(row[0], field="executions.turn_id")
        origin = strict_text(row[1], field="executions.execution_origin")
        job_id = strict_text(row[2], field="executions.job_id")
        admission_key = strict_text(
            row[3],
            field="executions.admission_idempotency_key",
        )
        admission_payload_hash = validate_hash_token(
            row[4],
            "executions.admission_payload_hash",
        )
        accepted_ingress_id = strict_optional_text(
            row[5],
            field="executions.accepted_ingress_id",
        )
        if origin == "internal":
            if turn_id is not None or accepted_ingress_id is not None:
                raise RuntimeError(
                    "internal execution 不得绑定 Turn 或 accepted ingress: "
                    f"execution_id={execution_id}"
                )
        elif origin == "turn":
            if turn_id is None:
                raise RuntimeError(
                    "任务执行缺少 Turn: "
                    f"execution_id={execution_id}"
                )
            acceptance = connection.execute(
                "SELECT tr.accepted_ingress_id, ta.accepted_ingress_id, ta.payload_hash "
                "FROM turn_records AS tr JOIN turn_acceptances AS ta "
                "ON ta.session_id = tr.session_id AND ta.thread_id = tr.thread_id "
                "AND ta.turn_id = tr.turn_id "
                "WHERE tr.session_id = ? AND tr.thread_id = ? AND tr.turn_id = ?",
                (session_id, thread_id, turn_id),
            ).fetchone()
            if acceptance is None:
                raise RuntimeError(
                    "任务执行缺少对应的 Turn acceptance: "
                    f"execution_id={execution_id}"
                )
            turn_ingress_id = strict_optional_text(
                acceptance[0],
                field="turn_records.accepted_ingress_id",
            )
            acceptance_ingress_id = strict_optional_text(
                acceptance[1],
                field="turn_acceptances.accepted_ingress_id",
            )
            acceptance_payload_hash = validate_hash_token(
                acceptance[2],
                "turn_acceptances.payload_hash",
            )
            if (
                turn_ingress_id != accepted_ingress_id
                or acceptance_ingress_id != accepted_ingress_id
            ):
                raise RuntimeError(
                    "任务执行与 Turn acceptance 的 ingress 不一致: "
                    f"execution_id={execution_id}"
                )
            expected_admission_hash = turn_admission_payload_hash(
                session_id=session_id,
                thread_id=thread_id,
                turn_id=turn_id,
                execution_id=execution_id,
                job_id=job_id,
                accepted_ingress_id=accepted_ingress_id,
                admission_idempotency_key=admission_key,
                payload_hash=acceptance_payload_hash,
            )
            if admission_payload_hash != expected_admission_hash:
                raise RuntimeError(
                    "任务执行 admission preimage 与 acceptance 不一致: "
                    f"execution_id={execution_id}"
                )
        else:
            raise RuntimeError(f"未知 execution_origin: {origin!r}")
        return ExecutionAdmission(
            session_id=session_id,
            thread_id=thread_id,
            execution_id=execution_id,
            job_id=job_id,
            admission_idempotency_key=admission_key,
            execution_origin=origin,
            turn_id=turn_id,
        )
