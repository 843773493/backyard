"""固定旧产品提供附件输入，当前产品提供仍受支持的会话存储。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from app.container import AppContainer
from app.core.identifier import create_prefixed_id
from app.core.resource_uri import session_artifact_uri
from app.domain.itemized.execution_admission import TurnExecutionIdentity
from app.domain.itemized.execution_queue import ExecutionQueueInput
from app.domain.itemized.records import user_input_payload
from app.schemas.internal_v2.message import (
    AttachmentRef,
    MessageCreateRequest,
    MessageDTO,
)
from app.schemas.internal_v2.session import SessionCreateRequest
from app.services.business.user_content_builder import build_human_response_metadata
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    message_annotations,
)
from tests.harness.python.run_context import TestRunContext

LEGACY_COMMIT = "cb90835523b9ff6d91e3f8dfaf3491855d55191d"
CASES_MODULE = "tests/integration/backend/sessions/attachment_migration/legacy_cases.py"
BODY = b"original attachment for offline directory migration\n"


@dataclass(frozen=True)
class BackupCase:
    workspace: Path
    output: Path
    index_path: Path
    original: Path
    session_id: str
    thread_id: str
    message_id: str
    canonical_items: tuple[tuple[object, ...], ...]
    evidence: dict[str, object]


def _accept_legacy_attachment(container: AppContainer, message: MessageDTO, attachment: AttachmentRef) -> None:
    # 历史引用不经过当前上传归一化；由真实 Turn owner 冻结正文及排队输入。
    created_at = message.created_at.isoformat()
    metadata = build_human_response_metadata(
        message_id=message.message_id, display_content=None, attachments=[attachment],
        message_created_at=created_at, message_metadata={},
    )
    identity = TurnExecutionIdentity(
        job_id=create_prefixed_id("job"), turn_id=create_prefixed_id("turn"),
        admission_idempotency_key=create_prefixed_id("adm"),
    )
    container.checkpointer.accept_turn(
        message.session_id, thread_id=message.thread_id, accepted_ingress_id=message.message_id,
        acceptance_idempotency_key=f"message:{message.message_id}", job_id=identity.job_id,
        admission_idempotency_key=identity.admission_idempotency_key, turn_id=identity.turn_id,
        root_item_id=f"item-{message.message_id}", payload=user_input_payload(message.content, metadata["attachments"]),
        payload_kind="structured_content", extensions=message_annotations(metadata),
        queue_input=ExecutionQueueInput(
            execution_binding=identity, message_id=message.message_id, agent_id="default", model_plan_id="default",
            queue_dispatch_policy="after_execution", gateway_id=None, request_id=None, created_at=created_at,
        ),
    )


@pytest.fixture(scope="session")
def legacy_schema3_inputs() -> Callable[[str], tuple[Path, dict[str, object]]]:
    context = TestRunContext.from_test_file(Path(__file__)).prepare()
    runtime = context.runtime_root_for_node("legacy-schema3-source") / uuid4().hex
    runtime.mkdir(parents=True)
    source = runtime / "source"
    source.mkdir()
    archive = runtime / "source.tar"
    # 必须完整导出；缺失固定提交时明确失败，不能回退到工作树或手工生成旧表。
    git_root = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip()
    subprocess.run(["git", "-C", git_root, "archive", "--format=tar", "--output", str(archive), LEGACY_COMMIT],
                   timeout=30, check=True)
    with tarfile.open(archive) as stream:
        stream.extractall(source, filter="data")
    archive.unlink()
    driver = source / CASES_MODULE
    driver.parent.mkdir()
    shutil.copy2(Path.cwd() / CASES_MODULE, driver)
    tree = subprocess.check_output(["git", "rev-parse", LEGACY_COMMIT + "^{tree}"], text=True).strip()
    generated: dict[str, tuple[Path, dict[str, object]]] = {}

    def generate(scenario: str) -> tuple[Path, dict[str, object]]:
        if scenario in generated:
            return generated[scenario]
        target = runtime / scenario
        target.mkdir()
        receipt = target / "receipt.json"
        command = [sys.executable, "-m", "pytest", "-q", CASES_MODULE + "::test_generate_" + scenario]
        output = Path.cwd() / "out/tests/integration/backend/sessions/attachment_migration/legacy_cases"
        environment = {**os.environ, "BACKYARD_LEGACY_INPUT_RECEIPT": str(receipt),
                       "BACKYARD_LEGACY_INPUT_OUTPUT": str(output)}
        # 旧配置会在启动时解析所有 Provider。模型请求走装具，隔离开发者的真实密钥。
        for key in ("CCTQ_API_KEY", "DEEPSEEK_V41_FLASH_API_KEY", "KILO_API_KEY", "OPENCODE_ZEN_API_KEY", "OPENROUTER_API_KEY"):
            environment[key] = "legacy-replay-only"
        # 父套件的筛选条件不能筛掉独立旧产品进程中的输入生成节点。
        environment.pop("PYTEST_ADDOPTS", None)
        # 外层正式 runner 提供进程组硬超时与内存保护；此处限制单次旧产品生成。
        result = subprocess.run(command, cwd=source, env=environment, capture_output=True, text=True,
                                timeout=100, check=False)
        (target / "stdout.log").write_text(result.stdout, encoding="utf-8")
        (target / "stderr.log").write_text(result.stderr, encoding="utf-8")
        (target / "provenance.json").write_text(json.dumps({
            "commit": LEGACY_COMMIT, "tree": tree, "argv": command, "exit_code": result.returncode,
        }, indent=2) + "\n", encoding="utf-8")
        assert result.returncode == 0, f"固定旧产品输入生成失败：{target}\n{result.stdout}\n{result.stderr}"
        metadata = json.loads(receipt.read_bytes())
        workspace = output / "workspace"
        if scenario == "forks":
            snapshot = target / "snapshot"
            frozen = subprocess.run(
                [sys.executable, "-m", "app.services.infrastructure.attachment_blob_catalog.migration",
                 "prepare", "--workspace", str(workspace), "--output", str(snapshot)],
                cwd=source, env=environment, timeout=40, capture_output=True, text=True, check=False,
            )
            assert frozen.returncode == 0, frozen.stderr
            metadata["snapshot"] = str(snapshot)
        saved = target / "workspace"
        shutil.move(workspace, saved)
        # 固定旧版使用 .boxteam。仅调整隔离样本的元数据目录，不改旧库和原始回执。
        (saved / ".boxteam").rename(saved / ".bkyd")
        for key in ("index", "original"):
            metadata[key] = (Path(".bkyd") / Path(metadata[key]).relative_to(".boxteam")).as_posix()
        generated[scenario] = saved, metadata
        return saved, metadata

    return generate


@pytest.fixture
def legacy_case_factory(
    tmp_path: Path, attachment_migration_container: AppContainer,
    legacy_schema3_inputs: Callable[[str], tuple[Path, dict[str, object]]],
) -> Callable[[str], Awaitable[BackupCase]]:
    async def load(scenario: str) -> BackupCase:
        source, metadata = legacy_schema3_inputs(scenario)
        container = attachment_migration_container
        workspace = container.workspace_root
        attachments = workspace / ".bkyd/attachments"
        assert not attachments.exists()
        shutil.copytree(source / ".bkyd/attachments", attachments)
        resolver = container.session_service.path_resolver
        database = attachments / "catalog.sqlite"
        sessions = {}
        messages = {}
        with closing(sqlite3.connect(database)) as catalog, catalog:
            catalog.row_factory = sqlite3.Row
            owners = catalog.execute(
                "SELECT * FROM attachment_owner_refs ORDER BY owner_session_id, created_at, owner_ref_id"
            ).fetchall()
            for owner in owners:
                old_session = owner["owner_session_id"]
                if old_session not in sessions:
                    sessions[old_session] = await container.session_service.create(SessionCreateRequest(title="离线附件转换"))
                session_id = sessions[old_session].session_id
                message = await container.message_service.prepare_user_input(session_id, MessageCreateRequest(content="保留旧附件引用"))
                messages.setdefault(old_session, message)
                _accept_legacy_attachment(container, message, AttachmentRef(
                    file_id=session_artifact_uri(container.workspace_id, session_id, "attachments", owner["attachment_id"]),
                    name=owner["file_name"], content_type=owner["mime_type"],
                ))
                catalog.execute(
                    "UPDATE attachment_owner_refs SET owner_session_id=?,owner_thread_id=?,item_ref=? WHERE owner_ref_id=?",
                    (session_id, message.thread_id, message.message_id, owner["owner_ref_id"]),
                )
            for old_session, message in messages.items():
                catalog.execute(
                    "UPDATE attachment_ingest_records SET owner_session_id=?, owner_thread_id=? WHERE owner_session_id=?",
                    (message.session_id, message.thread_id, old_session),
                )
        message = messages[metadata["session_id"]]
        index_path = resolver.resolve_session_node(message.session_id) / "threads" / message.thread_id / "rollout/index.sqlite"
        with closing(sqlite3.connect(index_path)) as connection:
            items = tuple(connection.execute("SELECT item_id, item_sequence FROM item_catalog ORDER BY item_sequence"))
        if scenario in {"terminal", "browser"}:
            locator = f".bkyd/{scenario}-resources.json"
            records = json.loads((source / locator).read_bytes())
            records["workspace_id"] = container.workspace_id
            for record in records["records"]:
                record["workspace_id"] = container.workspace_id
                for thread in [record["source_thread"], *record["thread_associations"]]:
                    thread.update(session_id=message.session_id, thread_id=message.thread_id)
            (workspace / locator).write_text(json.dumps(records))
        container.attachment_blob_store.close()
        container.workspace_activity_service.store.close()
        container.workspace_service.close()
        container.session_catalog.close()
        return BackupCase(
            workspace=workspace, output=tmp_path / "snapshot", index_path=index_path,
            original=workspace / metadata["original"], session_id=message.session_id,
            thread_id=message.thread_id, message_id=message.message_id,
            canonical_items=items, evidence=metadata,
        )

    return load


@pytest.fixture
async def backup_case(legacy_case_factory: Callable[[str], Awaitable[BackupCase]]) -> BackupCase:
    return await legacy_case_factory("queued")


@pytest.fixture
async def shared_blob_case(legacy_case_factory: Callable[[str], Awaitable[BackupCase]]) -> BackupCase:
    return await legacy_case_factory("shared")
