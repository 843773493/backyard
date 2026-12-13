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
from app.schemas.internal_v2.derived_execution import (
    DerivedExecutionDTO,
    DerivedExecutionSubmitRequest,
)
from app.schemas.internal_v2.session import SessionNameSuggestionDTO
from app.schemas.internal_v2.session_navigation.operations import validate_operation_id
from app.services.business.derived_execution_service import (
    DerivedExecutionConflictError,
    DerivedExecutionService,
)
from app.services.business.session_navigation.service import (
    AutoSessionTitleMutationResult,
    SessionCatalogService,
)
from app.services.business.session_service import SessionService
from app.services.infrastructure.background_work_store import BackgroundWorkStore
from app.services.infrastructure.config_service import ConfigService
from app.services.infrastructure.config_service.config_agents import (
    SessionNamingSettings,
)
from app.services.infrastructure.rollout_context.storage.service import RolloutStorage

TITLE_MAX_WORDS = 8
TITLE_MAX_CHARS = 80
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
    if not title or len(title) > TITLE_MAX_CHARS or len(title.splitlines()) != 1:
        return None
    if any(unicodedata.category(char).startswith("C") for char in title):
        return None
    if title.startswith(("'", '"', "`", "**", "# ", "- ", "> ", "“", "「", "[拒绝]")):
        return None
    return title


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

    def _settings(self) -> SessionNamingSettings:
        return self._config.get_session_naming_settings()

    def first_admitted(self, session_id: str, thread_id: str, gateway_id: str | None,
                       first_input: tuple[str, int, str]) -> None:
        view_id, upper, root = first_input
        try:
            settings = self._settings()
            if settings.mode == "automatic":
                self._offer(session_id, thread_id, (view_id, upper), gateway_id=gateway_id,
                            question_id=root, settings_at_admission=settings)
        except Exception as error:  # noqa: BLE001 - 原执行已经准入，命名错误单独诊断。
            report_failure(error, detail=f"会话自动命名未受理: {session_id}/{thread_id}")

    async def fork_published(self, session_id: str, thread_id: str, creation_key: str, placeholder: str) -> None:
        try:
            settings = self._settings()
            if settings.mode != "automatic":
                return
            cut = await run_sync_shielded(self._history.published_fork_text_cut, session_id, thread_id)
            self._offer(session_id, thread_id, cut, gateway_id=get_current_gateway_id(),
                        creation_key=creation_key, placeholder=placeholder, settings_at_admission=settings)
        except Exception as error:  # noqa: BLE001 - Fork 已发布，命名失败不能逆转回执。
            report_failure(error, detail=f"发布后的 Fork 无法冻结命名边界: {session_id}/{thread_id}")

    def _offer(
        self, session_id: str, thread_id: str, cut: tuple[str, int | None], *, gateway_id: str | None,
        settings_at_admission: SessionNamingSettings,
        question_id: str | None = None, creation_key: str | None = None, placeholder: str | None = None,
    ) -> None:
        async def submit() -> None:
            token = set_current_gateway_id(gateway_id)
            try:
                adoption = await run_sync_shielded(self._automatic_target, session_id, thread_id, creation_key, placeholder)
                if adoption is not None:
                    identity = "session-name:" + sha256_jcs([session_id, thread_id, creation_key]).rsplit(":", 1)[1]
                    await self._submit(session_id, thread_id, settings_at_admission, identity, adoption=adoption, cut=cut, question_id=question_id)
            except (NotFoundError, SessionArchiveConflictError):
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

    async def _submit(self, session_id: str, thread_id: str, settings: SessionNamingSettings,
                      identity: str, *, adoption: NamingAdoption | None = None,
                      cut: tuple[str, int | None] | None = None, question_id: str | None = None,
                      suggestion_revision: int | None = None) -> DerivedExecutionDTO | None:
        texts = await run_sync_shielded(self._history.read_bounded_view_text, session_id, thread_id,
                                      recent_context=settings.input_scope == "recent_context",
                                      cut=cut, required_question_id=question_id)
        if texts is None:
            return None
        return await self._derived.submit(DerivedExecutionSubmitRequest(
            session_id=session_id, thread_id=thread_id, idempotency_key=identity,
            instruction=settings.instruction, model_plan_id=settings.model_plan_id,
            timeout_seconds=NAMING_TIMEOUT_SECONDS, max_model_calls=2,
        ), bounded_text=texts, naming_adoption=adoption, naming_suggestion_revision=suggestion_revision)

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
            settings = self._settings()
            if settings.mode == "off":
                raise ClientStateConflictError("会话命名未启用，请在设置的「模型方案 → 会话命名」中启用")
            try:
                receipt = await self._submit(session_id, thread_id, settings, identity, suggestion_revision=expected_revision)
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
        title = await run_sync_shielded(self._read_title, session_id, thread_id, ids)
        if title is None:
            raise ClientStateConflictError("模型未返回有效的单行会话名")
        return SessionNameSuggestionDTO(title=title, task_id=receipt.task_id)

    def _read_title(self, session_id: str, thread_id: str, ids: tuple[str, ...]) -> str | None:
        if not ids or len(ids) > TITLE_MAX_CHARS:
            return None
        projections = self._history.read_item_projections(session_id, thread_id, item_ids=ids)
        if sum(int(row["content_length"]) for row in projections) > TITLE_MAX_CHARS + 16:
            return None
        return validate_model_title("".join(str(row["content"]) for row in projections))

    async def adopt_result(self, session_id: str, thread_id: str, task_id: str, adoption: NamingAdoption,
                           ids: tuple[str, ...], under_admission: bool) -> None:
        async def adopt() -> None:
            self._session_service.assert_new_work(session_id, thread_id)
            node = self._session_service.path_resolver.catalog_store.get_node(session_id)
            if node.revision != adoption.expected_revision:
                return
            title = await run_sync_shielded(self._read_title, session_id, thread_id, ids)
            if title is None:
                logger.warning("自动命名未返回有效单行标题，保留原名: %s/%s/%s", session_id, thread_id, task_id)
                return
            if adoption.target_kind == "session":
                await self._session_catalog_service.enqueue_assisted_title(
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

    async def maybe_auto_title_before_first_message(
        self,
        *,
        session_id: str,
        user_message: str,
    ) -> AutoSessionTitleMutationResult:
        session = await self._session_service.get(session_id)
        if self._settings().mode == "automatic":
            return AutoSessionTitleMutationResult("not_applicable", session)
        if session.title_source != "default":
            return AutoSessionTitleMutationResult("not_applicable", session)
        if session.title.strip() not in SessionService.DEFAULT_SESSION_TITLES:
            return AutoSessionTitleMutationResult("not_applicable", session)

        title = build_session_title_from_first_message(user_message)
        return await self._session_catalog_service.auto_title_session(
            session_id,
            expected_title=session.title,
            title=title,
        )
