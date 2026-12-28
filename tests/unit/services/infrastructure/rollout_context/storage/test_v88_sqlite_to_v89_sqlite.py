"""核验私有候选的最后一步。v88 不作为独立升级来源。"""

import sqlite3
from contextlib import closing

import pytest

from app.core.execution_admission_context import execution_admission_scope
from app.core.session_thread_context import session_thread_owner_scope
from app.domain.itemized.epoch.tool_set import ToolSetSnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.domain.itemized.mutation_intents import MutationIntentOwner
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
from tests.support.rollout.context_registry import restore_rollout_v86


def test_exact_and_ordinary_requests_after_failed_candidate_audit(source_seal_case, tmp_path):
    case = source_seal_case
    saver, owner = case.saver, case.owner
    session, thread = owner.session_id, owner.thread_id
    admission = saver.execution_admission(session, thread_id=thread, execution_id=case.accepted["initial_execution_id"])

    def prepare(key, *, exact):
        with (
            session_thread_owner_scope(MutationIntentOwner(session, thread), langgraph_thread_id=thread),
            execution_admission_scope(admission, langgraph_thread_id=thread),
        ):
            return saver.prepare_context_for_provider(
                session, thread, turn_id=admission.turn_id, execution_id=admission.execution_id,
                plan_creation_idempotency_key=key, seal_idempotency_key=f"seal:{key}", exact_replay=exact,
                context_source_manager=case.manager(),
                tool_set_supplier=lambda: ToolSetSnapshot(selection_revision=sha256_jcs({}), tools=()),
                **case.wire_contract("migration", "chat_completions"),
                **case.activation_contract(saver, plan_creation_idempotency_key=key),
            )["assembly_id"]

    exact = prepare("old", exact=True)
    index = saver._storage.storage.index_path(session, thread_id=thread)
    body = index.with_name("rollout.jsonl")
    candidate = tmp_path / "candidate.jsonl"
    query = "SELECT assembly_id,seal_sequence,plan_hash,request_hash FROM context_assemblies ORDER BY seal_sequence"
    with closing(sqlite3.connect(index)) as db:
        with db:
            restore_rollout_v86(db)
        upgrade_rollout_v86(db, jsonl=body)
        upgrade_rollout_v87(db, jsonl=body, destination=candidate)
        original, = db.execute(query)
        assert original[0] == exact and all(original[2:])
        # 末尾正文审计在 DDL 与迁移账本写入之后，失败必须一并回滚。
        damaged = tmp_path / "damaged.jsonl"
        damaged.write_bytes(b"{")
        with pytest.raises(RuntimeError, match="JSONL 无法解码"):
            upgrade_rollout_v88(db, jsonl=damaged)
        assert db.execute("SELECT schema_version FROM database_meta").fetchone() == (88,)
        assert not db.execute("SELECT 1 FROM schema_migrations WHERE to_version=89").fetchall()
        assert db.execute("SELECT 1 FROM pragma_table_info('messages') WHERE name='content_hash'").fetchone()
        assert db.execute(query).fetchall() == [original]
        upgrade_rollout_v88(db, jsonl=candidate)
        assert db.execute("SELECT schema_version,rollout_format_version FROM database_meta").fetchone() == (89, 5)
        assert not db.execute(
            "SELECT name FROM pragma_table_info('messages') WHERE name IN ('content_hash','content_length') "
            "UNION ALL SELECT name FROM pragma_table_info('tool_calls') "
            "WHERE name IN ('argument_length','argument_hash','result_length','result_hash')"
        ).fetchall()
        assert db.execute(query).fetchall() == [original]
        explicit = db.execute("SELECT * FROM context_assembly_selections ORDER BY plan_ordinal").fetchall()
        with pytest.raises(RuntimeError, match="JSONL 无法解码"):
            upgrade_rollout_v89(db, jsonl=damaged)
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='context_assembly_ranges'").fetchall()
        upgrade_rollout_v89(db, jsonl=candidate)
        assert db.execute("SELECT schema_version FROM database_meta").fetchone() == (90,)
        assert db.execute("SELECT * FROM context_assembly_selections ORDER BY plan_ordinal").fetchall() == explicit
        assert not db.execute("SELECT 1 FROM model_calls WHERE provider_received IS NOT NULL").fetchall()
        with pytest.raises(RuntimeError, match="JSONL 无法解码"):
            upgrade_rollout_v90(db, jsonl=damaged)
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='context_range_roots'").fetchall()
        upgrade_rollout_v90(db, jsonl=candidate)
        assert db.execute("SELECT schema_version FROM database_meta").fetchone() == (91,)
        assert db.execute("SELECT * FROM context_assembly_selections ORDER BY plan_ordinal").fetchall() == explicit
    candidate.replace(body)
    sealed = saver.get_context_assembly(session, thread, assembly_id=exact)
    sealed.validate_hashes()
    assert (sealed.plan_hash, sealed.request_hash) == original[2:]
    ordinary = prepare("new", exact=False)
    with closing(sqlite3.connect(index)) as db:
        assert db.execute(query).fetchall() == [original, (ordinary, original[1] + 1, None, None)]
        assert db.execute(
            "SELECT creation_manifest,draft_manifest,creation_hash,draft_hash,seal_hash,seal_input_hash "
            "FROM context_plans WHERE assembly_id=?", (ordinary,),
        ).fetchone() == (None,) * 6
