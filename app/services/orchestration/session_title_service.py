from __future__ import annotations

import json
import logging
import re
import unicodedata
from itertools import islice

from app.abstractions.background_task_registry import BackgroundTaskRegistryProtocol
from app.abstractions.state_conflict import (
    ClientStateConflictError,
    SessionArchiveConflictError,
)
from app.core.exceptions import NotFoundError
from app.core.execution_identity import (
    get_current_gateway_id,
    reset_current_gateway_id,
    set_current_gateway_id,
)
from app.core.failures import report_failure
from app.core.session_lifecycle_gate import SessionDeletionPendingError
from app.core.shielded_cleanup import run_sync_shielded
from app.domain.itemized.derived_execution import NamingAdoption
from app.domain.itemized.hashing import sha256_jcs
from app.domain.model_plan import ExecutionModelPlanBinding
from app.domain.session_catalog import (
    SessionTitleWidthError,
    validate_session_title_width,
)
from app.schemas.internal_v2.derived_execution import (
    DerivedExecutionDTO,
    DerivedExecutionSubmitRequest,
)
from app.schemas.internal_v2.session import (
    SessionNameSuggestionDTO,
    SessionNameSuggestionPolicyDTO,
)
from app.schemas.internal_v2.session_navigation.operations import validate_operation_id
from app.services.business.derived_execution_service import (
    DerivedExecutionConflictError,
    DerivedExecutionService,
)
from app.services.business.session_navigation.service import (
    SessionCatalogService,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.background_work_store import BackgroundWorkStore
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.config_service.config_agents import (
    AgentNamingSettings,
    DerivedTaskModelSettings,
)
from app.services.infrastructure.rollout_context.storage.service import RolloutStorage

TITLE_MAX_WORDS = 8
TITLE_MAX_CHARS = 80
MODEL_TITLE_MAX_CHARS = 200
NAMING_TIMEOUT_SECONDS = 30
logger = logging.getLogger(__name__)
TITLE_TOKEN_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*",
    re.UNICODE,
)


def build_session_title_from_first_message(user_message: str) -> str:
    normalized = re.sub(r"\s+", " ", user_message).strip()
    if not normalized:
        raise RuntimeError("首条用户消息为空，无法自动命名会话")

    first_tokens = tuple(
        islice(TITLE_TOKEN_RE.finditer(normalized), TITLE_MAX_WORDS + 1)
    )
    if len(first_tokens) > TITLE_MAX_WORDS:
        normalized = normalized[: first_tokens[TITLE_MAX_WORDS - 1].end()].strip()

    return normalize_session_title(normalized)


def normalize_session_title(raw_title: str) -> str:
    title = raw_title.splitlines()[0].strip() if raw_title else ""
    title = title.strip(" \t\r\n\"'`“”‘’《》「」[]()（）")
    title = re.sub(r"\s+", " ", title).strip()
    title = title.rstrip("。.!！?？；;，,")
    if not title:
        raise RuntimeError("首条用户消息无法生成有效会话标题")
    if len(title) > TITLE_MAX_CHARS:
        title = title[:TITLE_MAX_CHARS].rstrip()
    return title


def validate_model_title(output: str) -> str | None:
    title = output.strip()
    if not title or len(title) > MODEL_TITLE_MAX_CHARS or len(title.splitlines()) != 1:
        return None
    if any(unicodedata.category(char).startswith("C") for char in title):
        return None
    if title.startswith(("'", '"', "`", "**", "# ", "- ", "> ", "“", "「", "[拒绝]")):
        return None
    return validate_session_title_width(title)


class SessionTitleService:
    def __init__(
        self,
        *,
        session_service: SessionService,
        session_catalog_service: SessionCatalogService,
        config: ConfigService,
        history: RolloutStorage,
        registry: BackgroundTaskRegistryProtocol,
        background_store: BackgroundWorkStore,
        derived: DerivedExecutionService,
    ) -> None:
        self._session_service = session_service
        self._session_catalog_service = session_catalog_service
        self._config, self._history, self._registry = config, history, registry
        self._store, self._derived = background_store, derived

    def first_admitted(self, session_id: str, thread_id: str, agent_id: str, gateway_id: str | None,
                       first_input: tuple[str, int, str]) -> None:
        view_id, upper, root = first_input
        try:
            with self._config.publication_lock:
                settings = self._config.get_agent_derived_tasks(agent_id).session_naming
                binding = self._bind_model(agent_id, settings.automatic) if settings.automatic.enabled else None
            self._offer(session_id, thread_id, (view_id, upper), gateway_id=gateway_id,
                        question_id=root, settings=settings, binding=binding)
        except Exception as error:  # noqa: BLE001 - 原执行已经准入，命名错误单独诊断。
            report_failure(error, detail=f"会话自动命名未受理: {session_id}/{thread_id}")

    async def fork_published(self, session_id: str, thread_id: str, agent_id: str, creation_key: str, placeholder: str) -> None:
        try:
            with self._config.publication_lock:
                settings = self._config.get_agent_derived_tasks(agent_id).session_naming
                if not settings.automatic.enabled:
                    return
                binding = self._bind_model(agent_id, settings.automatic)
            cut = await run_sync_shielded(self._history.published_fork_text_cut, session_id, thread_id)
            self._offer(session_id, thread_id, cut, gateway_id=get_current_gateway_id(),
                        creation_key=creation_key, placeholder=placeholder, settings=settings, binding=binding)
        except Exception as error:  # noqa: BLE001 - Fork 已发布，命名失败不能逆转回执。
            report_failure(error, detail=f"发布后的 Fork 无法冻结命名边界: {session_id}/{thread_id}")

    def _offer(
        self, session_id: str, thread_id: str, cut: tuple[str, int | None] | None, *, gateway_id: str | None,
        settings: AgentNamingSettings, binding: tuple[str, ExecutionModelPlanBinding] | None,
        question_id: str | None = None, creation_key: str | None = None, placeholder: str | None = None,
    ) -> None:
        async def submit() -> None:
            token = set_current_gateway_id(gateway_id)
            try:
                adoption = await run_sync_shielded(self._automatic_target, session_id, thread_id, creation_key, placeholder)
                if adoption is None:
                    return
                digest = sha256_jcs([session_id, thread_id, creation_key]).rsplit(":", 1)[1]
                if binding is not None:
                    await self._submit(session_id, thread_id, settings, binding, f"session-name:{digest}",
                                       adoption=adoption, cut=cut, question_id=question_id)
                else:
                    texts = await run_sync_shielded(
                        self._history.read_bounded_view_text, session_id, thread_id,
                        recent_context=False, cut=cut, required_question_id=question_id,
                    )
                    if texts is not None:
                        await self._session_catalog_service.enqueue_auto_title(
                            session_id, operation_id=f"op_{digest[:32]}",
                            title=build_session_title_from_first_message(texts.fields[0].text),
                            expected_revision=adoption.expected_revision, expected_title=adoption.expected_title,
                            fork_creation_key=None,
                        )
            except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError):
                # 准入期间用户主动关闭目标；保持原名。
                return
            except Exception as error:  # noqa: BLE001 - 非核心辅助失败不影响原请求。
                report_failure(error, detail=f"会话自动命名未受理: {session_id}/{thread_id}")
            finally:
                reset_current_gateway_id(token)

        if not self._registry.offer_derived(submit):
            logger.info("派生受理正忙，本次自动命名未受理: %s/%s", session_id, thread_id)

    def _automatic_target(self, session_id: str, thread_id: str, creation_key: str | None,
                          placeholder: str | None) -> NamingAdoption | None:
        self._session_service.assert_new_work(session_id, thread_id)
        catalog = self._session_service.path_resolver.catalog_store
        node = catalog.get_node(session_id)
        if thread_id == node.main_thread_id:
            if creation_key is None:
                original = catalog.get_published_creation_for_session(session_id)
                if (not json.loads(original.session_metadata_json).get("first_message_naming")
                    or node.title_source != "default" or node.display_name not in SessionService.DEFAULT_SESSION_TITLES):
                    return None
            elif node.title_source != "auto" or node.display_name != placeholder or node.revision != 1:
                return None
            return NamingAdoption(expected_revision=node.revision, expected_title=node.display_name, creation_key=creation_key)
        if creation_key is None or placeholder is None:
            return None
        return NamingAdoption(expected_revision=node.revision, expected_title=placeholder,
                              creation_key=creation_key, target_kind="child_thread")

    def _bind_model(self, agent_id: str, choice: DerivedTaskModelSettings) -> tuple[str, ExecutionModelPlanBinding]:
        plan_id = choice.model_plan_id or self._config.get_workspace_default_model_plan_id(agent_id)
        return agent_id, self._config.freeze_model_plan_binding(agent_id, plan_id)

    async def _submit(self, session_id: str, thread_id: str, settings: AgentNamingSettings,
                      binding: tuple[str, ExecutionModelPlanBinding], identity: str, *, adoption: NamingAdoption | None = None,
                      cut: tuple[str, int | None] | None = None, question_id: str | None = None,
                      suggestion_revision: int | None = None) -> DerivedExecutionDTO | None:
        recent_context = settings.input_scope == "recent_context"
        if adoption is not None and adoption.creation_key is not None and cut is None:
            texts = await run_sync_shielded(self._history.read_shared_fork_title_text, session_id, thread_id,
                                          recent_context=recent_context)
        else:
            texts = await run_sync_shielded(self._history.read_bounded_view_text, session_id, thread_id,
                                          recent_context=recent_context, cut=cut, required_question_id=question_id)
        if texts is None:
            return None
        return await self._derived.submit(DerivedExecutionSubmitRequest(
            session_id=session_id, thread_id=thread_id, idempotency_key=identity,
            instruction=settings.instruction, model_plan_id=binding[1]["model_plan_id"],
            timeout_seconds=NAMING_TIMEOUT_SECONDS, max_model_calls=2,
        ), bounded_text=texts, naming_adoption=adoption, naming_suggestion_revision=suggestion_revision,
            naming_binding=binding)

    async def suggest(self, session_id: str, *, operation_id: str, expected_revision: int) -> SessionNameSuggestionDTO:
        validate_operation_id(operation_id)
        thread_id = await self._session_service.resolve_main_thread(session_id)
        self._session_service.assert_new_work(session_id, thread_id)
        if self._session_catalog_service.operations.node_revision(session_id) != expected_revision:
            raise ClientStateConflictError("会话已变化，请重新打开改名")
        identity = f"session-name-suggestion:{operation_id}"
        async def find() -> DerivedExecutionDTO | None:
            try:
                return await self._derived.find_naming_suggestion(session_id, thread_id, identity, revision=expected_revision)
            except DerivedExecutionConflictError as error:
                raise ClientStateConflictError("命名操作已绑定另一会话版本，请重新打开改名") from error

        receipt = await find()
        if receipt is None:
            selection = await self._session_service.thread_selection(session_id, thread_id)
            with self._config.publication_lock:
                settings = self._config.get_agent_derived_tasks(selection.agent_id).session_naming
                if not settings.suggestion.enabled:
                    raise ClientStateConflictError("命名建议未启用，请在「Agent 管理 → 派生任务」中启用")
                binding = self._bind_model(selection.agent_id, settings.suggestion)
            try:
                receipt = await self._submit(session_id, thread_id, settings, binding, identity,
                                             suggestion_revision=expected_revision)
            except DerivedExecutionConflictError:
                # 同一命令的两个观察者可能在不同快照取材；只使用最先受理的输入。
                receipt = await find()
                if receipt is None:
                    raise
        if receipt is None:
            raise ClientStateConflictError("该会话没有可用于命名的用户正文")
        if receipt.result is None:
            receipt = await self._derived.get(session_id, thread_id, receipt.task_id, wait_seconds=NAMING_TIMEOUT_SECONDS)
        if receipt.result is None:
            raise ClientStateConflictError(receipt.error or "命名未在本次等待期限内完成")
        ids = tuple(ref.item_id for ref in receipt.result.output_refs)
        try:
            title = await run_sync_shielded(self._read_title, session_id, thread_id, ids)
        except SessionTitleWidthError as error:
            raise ClientStateConflictError(str(error)) from error
        if title is None:
            raise ClientStateConflictError("模型未返回有效的单行会话名")
        self._session_service.assert_new_work(session_id, thread_id)
        if self._session_catalog_service.operations.node_revision(session_id) != expected_revision:
            raise ClientStateConflictError("会话已变化，请重新打开改名")
        return SessionNameSuggestionDTO(title=title, task_id=receipt.task_id)

    async def suggestion_policy(self, session_id: str) -> SessionNameSuggestionPolicyDTO:
        thread_id = await self._session_service.resolve_main_thread(session_id)
        selection = await self._session_service.thread_selection(session_id, thread_id)
        with self._config.publication_lock:
            enabled = self._config.get_agent_derived_tasks(selection.agent_id).session_naming.suggestion.enabled
        return SessionNameSuggestionPolicyDTO(
            enabled=enabled, revision=self._session_catalog_service.operations.node_revision(session_id),
        )

    def _read_title(self, session_id: str, thread_id: str, ids: tuple[str, ...]) -> str | None:
        if not ids or len(ids) > TITLE_MAX_CHARS:
            return None
        projections = self._history.read_item_projections(session_id, thread_id, item_ids=ids)
        return validate_model_title("".join(str(row["content"]) for row in projections))

    async def adopt_result(self, session_id: str, thread_id: str, task_id: str, adoption: NamingAdoption,
                           ids: tuple[str, ...], under_admission: bool) -> None:
        async def adopt() -> None:
            self._session_service.assert_new_work(session_id, thread_id)
            node = self._session_service.path_resolver.catalog_store.get_node(session_id)
            if node.revision != adoption.expected_revision:
                return
            try:
                title = await run_sync_shielded(self._read_title, session_id, thread_id, ids)
            except SessionTitleWidthError as error:
                logger.warning("自动命名保留原名: %s/%s/%s, %s", session_id, thread_id, task_id, error)
                return
            if title is None:
                logger.warning("自动命名未返回有效单行标题，保留原名: %s/%s/%s", session_id, thread_id, task_id)
                return
            if adoption.target_kind == "session":
                await self._session_catalog_service.enqueue_auto_title(
                    session_id, operation_id="op_" + task_id.removeprefix("derived-")[:32], title=title,
                    expected_revision=adoption.expected_revision, expected_title=adoption.expected_title,
                    fork_creation_key=adoption.creation_key,
                )
            else:
                if adoption.creation_key is None:
                    raise RuntimeError("普通 child 标题采用缺少发布凭据")
                with self._store.control(session_id) as control:
                    control.apply_auto_child_title(thread_id, creation_key=adoption.creation_key,
                                                   expected_title=adoption.expected_title, title=title)

        try:
            if under_admission:
                await adopt()
            else:
                async with self._store.admission(session_id):
                    await adopt()
        except (NotFoundError, SessionArchiveConflictError, SessionDeletionPendingError):
            return
