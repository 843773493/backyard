"""MessageService 与 checkpoint 集成单元测试。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.abstractions.state_conflict import ClientStateConflictError
from app.agents.skill_catalog import build_workspace_skill_catalog
from app.core.execution_admission_context import execution_admission_scope
from app.core.path_utils import get_session_path_resolver
from app.core.session_thread_context import (
    current_session_thread_owner,
    session_thread_owner_scope,
)
from app.domain.itemized.execution_admission import InternalExecutionIntent
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.domain.itemized.records import user_input_payload
from app.prompting import PromptSection, internal_message_factory
from app.schemas.gateway.service_plugin import PluginToolBinding
from app.schemas.gateway.skill_sources import PluginSkillSourceDTO, PublishedPluginDTO
from app.schemas.internal_v2.message import (
    AttachmentRef,
    MessageCreateRequest,
    MessageSkillSelection,
)
from app.services.business.message_service import MessageService
from app.services.infrastructure.resource_platform.registry.semantic_registry import (
    ResourceRegistry,
)
from app.services.infrastructure.resource_platform.sources.skill_source_identity import (
    plugin_mention_id,
    plugin_skill_identity,
)
from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
)
from app.services.infrastructure.rollout_context.checkpoint.codec.metadata import (
    message_annotations,
)
from app.services.infrastructure.rollout_context.checkpoint.message_codec import (
    LangChainMessageCodec,
)
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.infrastructure.rollout_context.checkpoint.seal.preparation import (
    _check_plugin_mentions,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    SkillCatalogActivationSnapshot,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileWatchService,
)
from app.services.mapping.agent_state_messages import message_to_agent_state_record
from app.services.mapping.itemized.history_turns.content import user_message
from app.services.mapping.itemized.provider_request import project_user_message_content
from app.services.mapping.message_content import (
    checkpoint_message_to_dto,
    is_user_visible_message,
)
from tests.support.message_service import accept_queued_message, build_message_service

MESSAGE_TIME = "2026-07-14T00:00:00+00:00"


async def test_plugin_setup_resolves_only_current_artifact_not_same_name(tmp_path):
    workspace = tmp_path / "workspace"
    skill = workspace / ".bkyd/skills/setup/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: setup\ndescription: Local setup\n---\nlocal body", encoding="utf-8")
    files = WorkspaceFileResourceRegistry(workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace))
    local = build_workspace_skill_catalog(workspace, registry=ResourceRegistry(), file_registry=files,
                                          bundled_skill_groups=(), include_agents_md=False)
    gateway = "gateway_" + "1" * 32
    target = PluginSkillSourceDTO(package_id="sample", plugin_id="channel", package_version="1.0.0",
                                  package_digest="a" * 64, contribution_id="setup")
    _, identity, _ = plugin_skill_identity(gateway, target)
    [entry] = local.entries
    current = replace(local, gateway_id=gateway)

    async def catalog():
        return current

    messages = build_message_service(tmp_path, workspace_root=workspace, skill_catalog=catalog)
    with pytest.raises(ClientStateConflictError, match="同名来源"):
        await messages.resolve_setup_skill(target)
    published = target.model_copy(update={"tool_bindings": [PluginToolBinding(tool_id="probe", contract_version=1)]})
    current = replace(current, entries=(replace(entry, entry_identity=identity, description="Plugin setup"),),
                      sources=(replace(local.sources[0], entry_identity=identity, plugin=published),))
    with pytest.raises(ClientStateConflictError):
        await messages.resolve_setup_skill(published)
    selected = await messages.resolve_setup_skill(target)
    assert (selected.id, selected.description) == (identity, "Plugin setup")
    for changed in ({"package_digest": "b" * 64}, {"plugin_id": "other"}, {"package_version": "1.0.1"}):
        with pytest.raises(ClientStateConflictError):
            await messages.resolve_setup_skill(target.model_copy(update=changed))


async def test_plugin_mentions_freeze_target_and_cannot_be_created_by_text_or_channel(tmp_path, session_bundle_factory):
    session = "ses_019c1bb705d872778f7f2b8e56394a96"
    saver = _build_message_checkpoint_saver(tmp_path, session_bundle_factory, session)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    files = WorkspaceFileResourceRegistry(workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace))
    local = build_workspace_skill_catalog(workspace, registry=ResourceRegistry(), file_registry=files,
                                          bundled_skill_groups=(), include_agents_md=False)
    gateway = "gateway_" + "1" * 32
    target = PublishedPluginDTO(package_id="proof.a", plugin_id="chat", package_version="1.0",
                                package_digest="a" * 64, name="Chat", scope="gateway")
    sibling = target.model_copy(update={"package_id": "proof.b"})
    plugins = {plugin_mention_id(gateway, "workspace-a", item): item for item in (target, sibling)}

    async def catalog():
        return replace(local, gateway_id=gateway, plugins=plugins)

    messages = build_message_service(tmp_path, checkpointer=saver, workspace_root=workspace, skill_catalog=catalog)
    [first, second] = await messages.list_composer_plugins("Chat")
    assert first.id != second.id and "proof.a/chat" in first.name and "proof.b/chat" in second.name
    assert first.id != plugin_mention_id(gateway, "workspace-b", target)
    forged = await messages.prepare_user_input(session, MessageCreateRequest(
        content="@@Chat", metadata={"message_plugins": [first.model_dump()]}))
    assert not forged._skill_blocks and "message_plugins" not in forged.metadata
    request = MessageCreateRequest(content="帮我检查", skill_selection=MessageSkillSelection(plugin_refs=[first.id]))
    channel = {"gateway_id": gateway, "package_id": "pkg", "plugin_id": "incoming", "provider_id": "provider",
               "account_id": "account", "conversation_kind": "direct", "conversation_id": "dm",
               "source_message_id": "msg", "sender_id": "user", "sender_name": "User"}
    with pytest.raises(ValueError, match="外部消息"):
        await messages.prepare_user_input(session, MessageCreateRequest(
            content="@@Chat", metadata={"channel_source": channel}, skill_selection=request.skill_selection))
    prepared = await messages.prepare_user_input(session, request)
    accept_queued_message(messages, prepared)
    [item] = saver.read_canonical_items(session, prepared.thread_id)
    for protocol in ("chat_completions", "responses"):
        projected = project_user_message_content(item.payload, target_format=protocol, image_input=False)
        text = projected["content"][-1]["text"]
        assert first.id in text and "proof.a/chat" in text and "proof.b" not in text
    human = HumanMessage(content=item.payload, response_metadata=_visible_metadata(prepared.message_id))
    history = user_message(session, item.turn_scope, human, 0)
    assert history.content == request.content
    assert history.metadata["message_plugins"][0]["id"] == first.id
    assert "message_skills" not in history.metadata
    current = SkillCatalogActivationSnapshot(catalog_revision="fixture", entries={}, plugin_refs=frozenset(plugins))
    _check_plugin_mentions([item], None, current, item.turn_id)
    del plugins[first.id]
    with pytest.raises(ValueError, match="重新选择"):
        _check_plugin_mentions([item], None, replace(current, plugin_refs=frozenset(plugins)), item.turn_id)
    with pytest.raises(ValueError, match="重新选择"):
        await messages.prepare_user_input(session, MessageCreateRequest(content="重放"), retained_skill_content=item.payload)
    removed = await messages.prepare_user_input(session, MessageCreateRequest(
        content="编辑", skill_selection=MessageSkillSelection()), retained_skill_content=item.payload)
    assert not removed._skill_blocks


async def test_message_skill_is_frozen_after_attachments_without_changing_visible_text(tmp_path, session_bundle_factory):
    session = "ses_019c1bb705d872778f7f2b8e56394a96"
    saver = _build_message_checkpoint_saver(tmp_path, session_bundle_factory, session)
    workspace = tmp_path / "workspace"
    skill = workspace / ".bkyd/skills/review/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: review\ndescription: Review changes\n---\noriginal skill body", encoding="utf-8")
    (workspace / "report.txt").write_text("attachment", encoding="utf-8")
    files = WorkspaceFileResourceRegistry(workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace))

    async def catalog():
        return build_workspace_skill_catalog(workspace, registry=ResourceRegistry(), file_registry=files,
                                             bundled_skill_groups=(), include_agents_md=False)

    messages = build_message_service(tmp_path, checkpointer=saver, workspace_root=workspace, skill_catalog=catalog)
    [choice] = await messages.list_composer_skills("rev")
    assert choice.name == "review" and choice.description == "Review changes"
    request = MessageCreateRequest(content="Review this", attachments=[AttachmentRef(file_id="report.txt")],
        skill_selection=MessageSkillSelection(skill_refs=[choice.id]))
    prepared = await messages.prepare_user_input(session, request)
    accept_queued_message(messages, prepared)
    thread = prepared.thread_id
    [item] = saver.read_canonical_items(session, thread)
    blocks = item.payload["content"]
    assert [block.get("metadata", {}).get("kind") for block in blocks] == [None, "attachment_manifest", "message_skill"]
    for format in ("chat_completions", "responses"):
        projected = project_user_message_content(item.payload, target_format=format, image_input=False)
        assert "original skill body" in projected["content"][-1]["text"]

    human = HumanMessage(content=blocks, response_metadata=_visible_metadata(prepared.message_id))
    dto = checkpoint_message_to_dto(session, thread, 0, human)
    history = user_message(session, item.turn_scope, human, 0)
    assert dto.content == history.content == "Review this"
    assert dto.metadata["message_skills"] == history.metadata["message_skills"]
    assert dto.metadata["message_skills"][0]["id"] == choice.id
    assert "original skill body" not in dto.model_dump_json() + history.model_dump_json()

    skill.write_text("---\nname: review\ndescription: Review changes\n---\nchanged skill body", encoding="utf-8")
    files.reconcile()
    replay = await messages.prepare_user_input(session, request, retained_skill_content=blocks)
    removed = await messages.prepare_user_input(session, request.model_copy(update={"skill_selection": MessageSkillSelection()}),
                                    retained_skill_content=blocks)
    fresh = await messages.prepare_user_input(session, request)
    assert replay._skill_blocks == (blocks[-1],)
    assert not removed._skill_blocks
    assert "changed skill body" in fresh._skill_blocks[0]["text"]


class _RecordingCheckpointReader:
    def __init__(self) -> None:
        self.reads: list[tuple[dict[str, object], MutationIntentOwner | None]] = []

    async def aget_tuple(self, config: dict[str, object]) -> None:
        configurable = config["configurable"]
        assert isinstance(configurable, dict)
        thread_id = configurable["thread_id"]
        assert isinstance(thread_id, str)
        self.reads.append(
            (
                config,
                current_session_thread_owner(langgraph_thread_id=thread_id),
            )
        )


def _configured_thread_id(config: dict[str, object]) -> object:
    configurable = config["configurable"]
    assert isinstance(configurable, dict)
    return configurable["thread_id"]


def _visible_metadata(message_id: str, **extra: object) -> dict[str, object]:
    return {
        "message_id": message_id,
        "created_at": MESSAGE_TIME,
        "updated_at": MESSAGE_TIME,
        **extra,
    }


def _build_message_checkpoint_saver(tmp_path, session_bundle_factory, session_id: str):
    session_bundle_factory(tmp_path, session_id)
    return RolloutCheckpointSaver(sessions_dir=tmp_path)


def _checkpoint_owner(sessions_root, session_id: str):
    thread_id = get_session_path_resolver(sessions_root).main_thread_id(session_id)
    return session_thread_owner_scope(
        MutationIntentOwner(session_id, thread_id), langgraph_thread_id=thread_id
    )


async def _put_checkpoint(
    saver, session_id: str, config, checkpoint, metadata, versions
):
    """历史 fixture 先经真实用户/内部准入建立根，checkpoint 只提交投影。"""
    thread_id = config["configurable"]["thread_id"]
    codec = LangChainMessageCodec()
    admission = None
    messages = checkpoint.get("channel_values", {}).get("messages", [])
    for index, message in enumerate(messages):
        if not isinstance(message, HumanMessage):
            continue
        message_id = codec.message_id(message, index)
        job_id = f"job-fixture-{message_id}"
        admission_key = f"admission-fixture:{message_id}"
        if codec.is_internal(message):
            admission = saver.admit_internal_execution(
                session_id,
                thread_id=thread_id,
                job_id=job_id,
                intent=InternalExecutionIntent(
                    message_id=message_id,
                    execution_id=f"execution-fixture-{message_id}",
                    admission_idempotency_key=admission_key,
                ),
                message=message.model_copy(update={"id": message_id}),
            )
        else:
            payload = user_input_payload(
                message.content, message.response_metadata.get("attachments")
            )
            result = saver.accept_turn(
                session_id,
                thread_id=thread_id,
                accepted_ingress_id=message_id,
                acceptance_idempotency_key=f"fixture:{message_id}",
                job_id=job_id,
                admission_idempotency_key=admission_key,
                payload=payload,
                payload_kind="text"
                if isinstance(payload, str)
                else "structured_content",
                turn_id=codec.turn_id(message, None, message_id),
                root_item_id=f"item-{message_id}",
                extensions=message_annotations(message.response_metadata),
            )
            admission = saver.execution_admission(
                session_id, thread_id=thread_id, execution_id=result["execution_id"]
            )
        next_input = next(
            (
                cursor
                for cursor in range(index + 1, len(messages))
                if isinstance(messages[cursor], HumanMessage)
            ),
            len(messages),
        )
        partial = {
            **checkpoint,
            "id": f"{checkpoint['id']}-fixture-{index}",
            "channel_values": {
                **checkpoint["channel_values"],
                "messages": messages[:next_input],
            },
            "channel_versions": dict(checkpoint["channel_versions"]),
            "updated_channels": list(checkpoint["updated_channels"]),
        }
        partial_versions = dict(versions)
        with execution_admission_scope(admission, langgraph_thread_id=thread_id):
            await saver.aput(config, partial, metadata, partial_versions)
    assert admission is not None, "checkpoint fixture 必须含真实输入根"
    with execution_admission_scope(admission, langgraph_thread_id=thread_id):
        return await saver.aput(config, checkpoint, metadata, versions)


@pytest.mark.asyncio
async def test_main_thread_message_reads_use_catalog_owner_and_thread_config(
    tmp_path,
    session_bundle_factory,
):
    session_id = "ses_019c1bb705d872778f7f2b8e56394a96"
    session_bundle_factory(tmp_path, session_id)
    thread_id = get_session_path_resolver(tmp_path).main_thread_id(session_id)
    checkpointer = _RecordingCheckpointReader()
    service = build_message_service(tmp_path, checkpointer=checkpointer)

    assert (await service.list(session_id)).items == []
    assert await service._load_raw_messages(session_id) == []
    assert await service._load_messages(session_id) == []

    expected_owner = MutationIntentOwner(session_id=session_id, thread_id=thread_id)
    assert len(checkpointer.reads) == 3
    assert [owner for _config, owner in checkpointer.reads] == [
        expected_owner,
        expected_owner,
        expected_owner,
    ]
    assert [_configured_thread_id(config) for config, _owner in checkpointer.reads] == [
        thread_id,
        thread_id,
        thread_id,
    ]


@pytest.mark.asyncio
async def test_agent_state_canonical_reader_uses_catalog_main_even_inside_child_scope(
    tmp_path, session_bundle_factory,
):
    session_id = "ses_019c1bb705d872778f7f2b8e56394a96"
    session_bundle_factory(tmp_path, session_id)
    main = get_session_path_resolver(tmp_path).main_thread_id(session_id)
    child = "thr_019c1bb705d872778f7f2b8e56394a97"
    checkpointer = _RecordingCheckpointReader()
    canonical_reads: list[tuple[str, str]] = []

    def read_items(owner_session: str, owner_thread: str):
        canonical_reads.append((owner_session, owner_thread))
        return ()

    service = build_message_service(
        tmp_path, checkpointer=checkpointer, canonical_item_reader=read_items,
    )
    with session_thread_owner_scope(MutationIntentOwner(session_id, child), langgraph_thread_id=child):
        result = await service.get_agent_state_messages(session_id)

    assert result.session_id == session_id and result.message_count == 0 and result.jsonl == ""
    assert canonical_reads == [(session_id, main)]
    assert checkpointer.reads == [
        ({"configurable": {"thread_id": main, "checkpoint_ns": ""}}, MutationIntentOwner(session_id, main)),
    ]


@pytest.mark.asyncio
async def test_agent_context_read_keeps_explicit_child_thread_owner():
    session_id = "ses_019c1bb705d872778f7f2b8e56394a96"
    child_thread_id = "thr_019c1bb705d872778f7f2b8e56394a96"
    checkpointer = _RecordingCheckpointReader()
    service = MessageService(
        main_thread_resolver=lambda _session_id: (
            "thr_main_019c1bb705d872778f7f2b8e56394a96"
        ),
        checkpointer=checkpointer,
    )

    await service.get_agent_context_state(session_id, child_thread_id)

    assert checkpointer.reads == [
        (
            {"configurable": {"thread_id": child_thread_id, "checkpoint_ns": ""}},
            MutationIntentOwner(session_id=session_id, thread_id=child_thread_id),
        )
    ]


@pytest.mark.asyncio
async def test_message_service_loads_history_from_checkpoint(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019c1bb705d872778f7f2b8e56394a96"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c1bb705d872778f7f2b8e56394a96"
            ),
            "checkpoint_ns": "",
        }
    }
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content="hi",
                    response_metadata=_visible_metadata("msg_user"),
                ),
                AIMessage(
                    content="hello",
                    response_metadata=_visible_metadata(
                        "msg_assistant",
                        phase="text",
                    ),
                ),
            ],
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-1",
    }
    with _checkpoint_owner(tmp_path, "ses_019c1bb705d872778f7f2b8e56394a96"):
        await _put_checkpoint(
            saver,
            "ses_019c1bb705d872778f7f2b8e56394a96",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019c1bb705d872778f7f2b8e56394a96", limit=10
    )

    assert len(messages.items) == 2
    assert messages.items[0].role.value == "user"
    assert messages.items[0].content == "hi"
    assert messages.items[1].role.value == "assistant"
    assert messages.items[1].content == "hello"
    assert messages.items[1].metadata.get("phase") == "text"
    # 普通 Session 入口的可见消息必须携带权威 main thread，不得用 session_id 冒充。
    resolved = get_session_path_resolver(tmp_path).main_thread_id(
        "ses_019c1bb705d872778f7f2b8e56394a96"
    )
    assert {item.thread_id for item in messages.items} == {resolved}
    assert resolved != "ses_019c1bb705d872778f7f2b8e56394a96"


@pytest.mark.asyncio
async def test_message_service_pages_from_latest_and_reuses_projection(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019c6649fc527ba687eb47130ec99a94",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c6649fc527ba687eb47130ec99a94"
            ),
            "checkpoint_ns": "",
        }
    }
    raw_messages = []
    for index in range(6):
        raw_messages.extend(
            [
                HumanMessage(
                    content=f"问题 {index}",
                    response_metadata=_visible_metadata(f"msg_user_{index}"),
                ),
                AIMessage(
                    content=f"回答 {index}",
                    response_metadata=_visible_metadata(f"msg_assistant_{index}"),
                ),
            ]
        )
    with _checkpoint_owner(tmp_path, "ses_019c6649fc527ba687eb47130ec99a94"):
        await _put_checkpoint(
            saver,
            "ses_019c6649fc527ba687eb47130ec99a94",
            config,
            {
                "channel_values": {"messages": raw_messages},
                "channel_versions": {"messages": "1"},
                "updated_channels": ["messages"],
                "id": "ckpt-paged",
            },
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    latest = await service.list(
        session_id="ses_019c6649fc527ba687eb47130ec99a94", limit=4
    )
    assert [item.content for item in latest.items] == [
        "问题 4",
        "回答 4",
        "问题 5",
        "回答 5",
    ]
    assert latest.has_more is True
    assert latest.next_cursor is not None

    older = await service.list(
        session_id="ses_019c6649fc527ba687eb47130ec99a94",
        limit=4,
        cursor=latest.next_cursor,
    )
    assert [item.content for item in older.items] == [
        "问题 2",
        "回答 2",
        "问题 3",
        "回答 3",
    ]
    assert older.has_more is True

    # 游标属于会话和 checkpoint 版本，不能接受畸形或跨会话输入。
    with pytest.raises(ValueError, match="游标格式无效"):
        await service.list(
            "ses_019c6649fc527ba687eb47130ec99a94",
            limit=4,
            cursor="!" + latest.next_cursor,
        )
    with pytest.raises(ValueError, match="limit 必须为正整数"):
        await service.list("ses_019c6649fc527ba687eb47130ec99a94", limit=True)

    other_saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019bd514077379d387c3d64d7d77aa5d"
    )
    with _checkpoint_owner(tmp_path, "ses_019bd514077379d387c3d64d7d77aa5d"):
        await _put_checkpoint(
            other_saver,
            "ses_019bd514077379d387c3d64d7d77aa5d",
            {
                "configurable": {
                    "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                        "ses_019bd514077379d387c3d64d7d77aa5d"
                    ),
                    "checkpoint_ns": "",
                }
            },
            {
                "id": "ckpt-other",
                "channel_values": {"messages": [HumanMessage(content="另一个会话")]},
                "channel_versions": {"messages": "1"},
                "updated_channels": ["messages"],
            },
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )
    with pytest.raises(ValueError, match="消息历史已更新"):
        await build_message_service(tmp_path, checkpointer=other_saver).list(
            "ses_019bd514077379d387c3d64d7d77aa5d", cursor=latest.next_cursor
        )


@pytest.mark.asyncio
async def test_visible_history_omits_inline_media_payload_from_metadata(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019c3567da377a6f855e1bddac8f1f76",
    )
    with _checkpoint_owner(tmp_path, "ses_019c3567da377a6f855e1bddac8f1f76"):
        await _put_checkpoint(
            saver,
            "ses_019c3567da377a6f855e1bddac8f1f76",
            {
                "configurable": {
                    "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                        "ses_019c3567da377a6f855e1bddac8f1f76"
                    ),
                    "checkpoint_ns": "",
                }
            },
            {
                "channel_values": {
                    "messages": [
                        HumanMessage(
                            content=[
                                {"type": "text", "text": "查看图片"},
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": "data:image/png;base64,very-large-payload"
                                    },
                                },
                            ],
                            response_metadata=_visible_metadata(
                                "msg_media",
                                attachments=[
                                    {
                                        "file_id": (
                                            "backyard://workspace/019d1b4a-1111-7000-8000-000000000001/resources/session/ses_019c3567da377a6f855e1bddac8f1f76/"
                                            "attachments/att_0123456789abcdef0123456789abcdef"
                                        ),
                                        "name": "a.png",
                                        "content_type": "image/png",
                                    }
                                ],
                            ),
                        )
                    ]
                },
                "channel_versions": {"messages": "1"},
                "updated_channels": ["messages"],
                "id": "ckpt-media-projection",
            },
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    page = await build_message_service(tmp_path, checkpointer=saver).list(
        "ses_019c3567da377a6f855e1bddac8f1f76",
        limit=10,
    )

    serialized = page.model_dump_json()
    assert "very-large-payload" not in serialized
    assert page.items[0].metadata["content_blocks"] == [
        {"type": "text", "text": "查看图片"}
    ]
    assert page.items[0].attachments[0].name == "a.png"


def test_agent_state_record_preserves_canonical_user_preview_without_display_dump():
    message = HumanMessage(
        content=[
            {"type": "text", "text": "查看图片"},
            {
                "type": "text",
                "text": "<attachment path='assets/a.png'>",
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_manifest",
                    "schema_version": 1,
                    "file_id": "assets/a.png",
                },
            },
            {
                "type": "image_url",
                "image_url": {"url": "data:image/webp;base64,preview"},
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_preview",
                    "schema_version": 1,
                    "file_id": "assets/a.png",
                },
            },
        ],
        response_metadata=_visible_metadata(
            "msg_canonical",
            attachments=[
                {
                    "file_id": "assets/a.png",
                    "name": "a.png",
                    "content_type": "image/png",
                }
            ],
        ),
    )

    record = message_to_agent_state_record(message)

    assert record["content"] == message.content
    assert "preview" in json.dumps(record, ensure_ascii=False)


@pytest.mark.asyncio
async def test_human_message_role_and_source_survive_legacy_system_metadata(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019b7822fc117bb08dea7a0b82f4ae24",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019b7822fc117bb08dea7a0b82f4ae24"
            ),
            "checkpoint_ns": "",
        }
    }
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content=(
                        "<system_reminder>可信委派信息</system_reminder>\n"
                        "<delegated_task>审查 README</delegated_task>"
                    ),
                    response_metadata=_visible_metadata(
                        "msg_delegated",
                        message_role="system",
                        message_metadata={
                            "source": "session_subagent_delegation",
                            "parent_session_id": "ses_parent",
                        },
                    ),
                ),
                AIMessage(
                    content="审查完成",
                    response_metadata=_visible_metadata("msg_result"),
                ),
            ],
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-delegated",
    }
    with _checkpoint_owner(tmp_path, "ses_019b7822fc117bb08dea7a0b82f4ae24"):
        await _put_checkpoint(
            saver,
            "ses_019b7822fc117bb08dea7a0b82f4ae24",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    messages = await build_message_service(tmp_path, checkpointer=saver).list(
        session_id="ses_019b7822fc117bb08dea7a0b82f4ae24",
        limit=10,
    )

    delegated = messages.items[0]
    assert delegated.role.value == "user"
    assert delegated.metadata["source"] == "session_subagent_delegation"
    assert delegated.metadata["parent_session_id"] == "ses_parent"
    assert "message_metadata" not in delegated.metadata
    assert "message_role" not in delegated.metadata


@pytest.mark.asyncio
async def test_message_service_rejects_non_user_new_turn():
    from app.schemas.internal_v2.common import MessageRole
    from app.schemas.internal_v2.message import MessageCreateRequest

    def _unexpected_resolution(session_id: str) -> str:
        pytest.fail(f"role 校验必须先于 main thread 解析: {session_id}")

    service = MessageService(main_thread_resolver=_unexpected_resolution)
    with pytest.raises(ValueError, match="role 必须为 user"):
        await service.prepare_user_input(
            "sess_invalid_role",
            MessageCreateRequest(
                role=MessageRole.system,
                content="<system_reminder>提醒</system_reminder>",
            ),
        )


@pytest.mark.asyncio
async def test_message_service_returns_empty_when_no_checkpoint(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019b997eee867713a432d1906b0f2207"
    )
    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019b997eee867713a432d1906b0f2207", limit=10
    )
    assert messages.items == []


@pytest.mark.asyncio
async def test_message_service_restores_identity_from_rollout_index(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_00f90d52b18f77068e06ede2aa8f4135",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_00f90d52b18f77068e06ede2aa8f4135"
            ),
            "checkpoint_ns": "",
        }
    }
    checkpoint = {
        "channel_values": {"messages": [HumanMessage(content="hi")]},
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-invalid-message",
    }
    with _checkpoint_owner(tmp_path, "ses_00f90d52b18f77068e06ede2aa8f4135"):
        await _put_checkpoint(
            saver,
            "ses_00f90d52b18f77068e06ede2aa8f4135",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    messages = await build_message_service(tmp_path, checkpointer=saver).list(
        session_id="ses_00f90d52b18f77068e06ede2aa8f4135",
        limit=10,
    )

    assert len(messages.items) == 1
    assert messages.items[0].message_id.startswith("generated-")
    assert messages.items[0].created_at.tzinfo is not None


@pytest.mark.asyncio
async def test_message_service_preserves_distinct_canonical_message_ids(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019bc833e9ed76e589f8bfb74e0f1c45"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019bc833e9ed76e589f8bfb74e0f1c45"
            ),
            "checkpoint_ns": "",
        }
    }
    user_message = HumanMessage(
        content="请调用 test_tool_2",
        response_metadata=_visible_metadata("msg_user_001"),
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                user_message,
                user_message.model_copy(update={"id": "langchain-copy-id"}),
                AIMessage(
                    content="4568",
                    response_metadata=_visible_metadata("msg_assistant_001"),
                ),
            ],
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-dedupe",
    }
    with _checkpoint_owner(tmp_path, "ses_019bc833e9ed76e589f8bfb74e0f1c45"):
        await _put_checkpoint(
            saver,
            "ses_019bc833e9ed76e589f8bfb74e0f1c45",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019bc833e9ed76e589f8bfb74e0f1c45", limit=10
    )

    assert [(item.role.value, item.message_id) for item in messages.items] == [
        ("user", "msg_user_001"),
        ("user", "langchain-copy-id"),
        ("assistant", "msg_assistant_001"),
    ]


@pytest.mark.asyncio
async def test_agent_state_preserves_distinct_canonical_message_records(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019bbce5408b787b82a9a5784a27a13b",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019bbce5408b787b82a9a5784a27a13b"
            ),
            "checkpoint_ns": "",
        }
    }
    user_message = HumanMessage(
        content="请调用 test_tool_2",
        response_metadata=_visible_metadata("msg_user_001"),
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                user_message,
                user_message.model_copy(update={"id": "langchain-copy-id"}),
                AIMessage(
                    content="4568",
                    response_metadata=_visible_metadata("msg_assistant_001"),
                ),
            ],
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-state-dedupe",
    }
    with _checkpoint_owner(tmp_path, "ses_019bbce5408b787b82a9a5784a27a13b"):
        await _put_checkpoint(
            saver,
            "ses_019bbce5408b787b82a9a5784a27a13b",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    state_snapshot = await service.get_agent_state_messages(
        "ses_019bbce5408b787b82a9a5784a27a13b"
    )
    records = [json.loads(line) for line in state_snapshot.jsonl.splitlines()]

    assert state_snapshot.message_count == 3
    assert [record["role"] for record in records] == ["user", "user", "assistant"]
    assert records[0]["response_metadata"]["message_id"] == "msg_user_001"


@pytest.mark.asyncio
async def test_message_service_extracts_responses_api_reasoning_blocks(
    tmp_path,
    session_bundle_factory,
):
    """验证 Responses API 路径下产生的 reasoning 块被正确提取到 metadata。"""
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019c12dfdacd7e7d82be83372cbc0392"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c12dfdacd7e7d82be83372cbc0392"
            ),
            "checkpoint_ns": "",
        }
    }
    reasoning_msg = AIMessage(
        content=[
            {
                "type": "reasoning",
                "id": "rs_abc123",
                "summary": [{"type": "summary_text", "text": "先思考一下"}],
            },
            {"type": "output_text", "text": "最终回答"},
        ],
        response_metadata=_visible_metadata("msg_001"),
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content="hi",
                    response_metadata=_visible_metadata("msg_user"),
                ),
                reasoning_msg,
            ]
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-r",
    }
    with _checkpoint_owner(tmp_path, "ses_019c12dfdacd7e7d82be83372cbc0392"):
        await _put_checkpoint(
            saver,
            "ses_019c12dfdacd7e7d82be83372cbc0392",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019c12dfdacd7e7d82be83372cbc0392", limit=10
    )

    assert len(messages.items) == 2
    assistant = messages.items[1]
    assert assistant.content == "最终回答"
    assert assistant.metadata.get("reasoning_id") == "rs_abc123"
    content_blocks = assistant.metadata.get("content_blocks")
    assert isinstance(content_blocks, list)
    assert content_blocks == [
        {"type": "reasoning", "reasoning": "先思考一下", "id": "rs_abc123"},
        {"type": "text", "text": "最终回答"},
    ]


@pytest.mark.asyncio
async def test_agent_state_renders_standard_reasoning_tool_call_message(
    tmp_path,
    session_bundle_factory,
):
    """工具调用前的 reasoning 应来自标准 content block。"""
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019c6e09448a736781904c34872e97fc",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c6e09448a736781904c34872e97fc"
            ),
            "checkpoint_ns": "",
        }
    }
    reasoning_text = "用户想查看当前系统时间。"
    tool_call = {
        "name": "python_exec",
        "args": {"code": "print('ok')"},
        "id": "call_001",
        "type": "tool_call",
    }
    reasoning_msg = AIMessage(
        content=[{"type": "reasoning", "reasoning": reasoning_text}],
        tool_calls=[tool_call],
        response_metadata={"phase": "commentary"},
        name="default",
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content="现在几点",
                    response_metadata=_visible_metadata("msg_user"),
                ),
                reasoning_msg,
            ]
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-tool-reasoning",
    }
    with _checkpoint_owner(tmp_path, "ses_019c6e09448a736781904c34872e97fc"):
        await _put_checkpoint(
            saver,
            "ses_019c6e09448a736781904c34872e97fc",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019c6e09448a736781904c34872e97fc", limit=10
    )
    assert len(messages.items) == 1
    assert messages.items[0].role.value == "user"

    state_snapshot = await service.get_agent_state_messages(
        "ses_019c6e09448a736781904c34872e97fc"
    )
    records = [json.loads(line) for line in state_snapshot.jsonl.splitlines()]
    state_assistant = records[1]
    assert state_assistant["content"] == [
        {"type": "reasoning", "reasoning": reasoning_text}
    ]
    assert state_assistant["tool_calls"] == [tool_call]
    assert state_assistant["response_metadata"]["phase"] == "commentary"
    assert "additional_kwargs" not in state_assistant


@pytest.mark.asyncio
async def test_message_service_hides_empty_assistant_tool_call_messages(
    tmp_path,
    session_bundle_factory,
):
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019b8cb2c7737f1f8d93ffaa04a00c94"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019b8cb2c7737f1f8d93ffaa04a00c94"
            ),
            "checkpoint_ns": "",
        }
    }
    tool_call_message = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "test_tool_2",
                "args": {},
                "id": "call_001",
                "type": "tool_call",
            }
        ],
        response_metadata={"phase": "commentary"},
    )
    final_message = AIMessage(
        content=[
            {"type": "reasoning", "reasoning": "工具返回 4568。"},
            {"type": "text", "text": "4568"},
        ],
        response_metadata=_visible_metadata(
            "msg_assistant",
            phase="final_answer",
        ),
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content="请调用 test_tool_2",
                    response_metadata=_visible_metadata("msg_user"),
                ),
                tool_call_message,
                final_message,
            ]
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-tool-hidden",
    }
    with _checkpoint_owner(tmp_path, "ses_019b8cb2c7737f1f8d93ffaa04a00c94"):
        await _put_checkpoint(
            saver,
            "ses_019b8cb2c7737f1f8d93ffaa04a00c94",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019b8cb2c7737f1f8d93ffaa04a00c94", limit=10
    )

    assert [message.role.value for message in messages.items] == ["user", "assistant"]
    assert messages.items[-1].content == "4568"


@pytest.mark.asyncio
async def test_message_service_preserves_image_blocks_in_agent_state(
    tmp_path,
    session_bundle_factory,
):
    """多模态用户消息应在 Agent State 中保留 image_url 块。"""
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019c060ad21373a6803a34c5f2a272fd"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c060ad21373a6803a34c5f2a272fd"
            ),
            "checkpoint_ns": "",
        }
    }
    image_block = {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,abc123"},
    }
    file_uri = "backyard://workspace/fixture-workspace/resources/files/root/assets/test.jpg"
    user_message = HumanMessage(
        content=[
            {"type": "text", "text": "请描述图片"},
            image_block,
        ],
        response_metadata={
            **_visible_metadata("msg_image"),
            "attachments": [
                AttachmentRef(
                    file_id=file_uri,
                    name="test.jpg",
                    content_type="image/jpeg",
                ).model_dump(mode="json")
            ],
        },
    )
    checkpoint = {
        "channel_values": {"messages": [user_message]},
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-image",
    }
    with _checkpoint_owner(tmp_path, "ses_019c060ad21373a6803a34c5f2a272fd"):
        await _put_checkpoint(
            saver,
            "ses_019c060ad21373a6803a34c5f2a272fd",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019c060ad21373a6803a34c5f2a272fd", limit=10
    )
    assert messages.items[0].content == "请描述图片"
    assert messages.items[0].attachments[0].file_id == file_uri

    state_snapshot = await service.get_agent_state_messages(
        "ses_019c060ad21373a6803a34c5f2a272fd"
    )
    records = [json.loads(line) for line in state_snapshot.jsonl.splitlines()]
    assert records[0]["content"] == [
        {"type": "text", "text": "请描述图片"},
        image_block,
    ]
    assert (
        records[0]["response_metadata"]["attachments"][0]["file_id"]
        == file_uri
    )


@pytest.mark.asyncio
async def test_message_service_uses_user_content_blocks_for_user_message_text(
    tmp_path,
    session_bundle_factory,
):
    """用户消息列表只按 canonical block 提取正文，不读取 display_content。"""
    saver = _build_message_checkpoint_saver(
        tmp_path,
        session_bundle_factory,
        "ses_019c673c9b157dfb8d2b3c46507d43f9",
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019c673c9b157dfb8d2b3c46507d43f9"
            ),
            "checkpoint_ns": "",
        }
    }
    file_uri = "backyard://workspace/fixture-workspace/resources/files/root/assets/demo.mp4"
    user_message = HumanMessage(
        content=[
            {"type": "text", "text": "请按时间顺序说明这个视频。"},
            {
                "type": "text",
                "text": "视频附件 demo.mp4 已抽取为 3 个按时间顺序排列的关键帧。",
                "metadata": {
                    "origin": "generated",
                    "kind": "attachment_manifest",
                    "schema_version": 1,
                    "file_id": file_uri,
                    "name": "demo.mp4",
                    "content_type": "video/mp4",
                    "path": file_uri,
                    "preview_status": "available",
                },
            },
            {
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64,abc123"},
            },
        ],
        response_metadata={
            **_visible_metadata("msg_video"),
            "display_content": "不应被普通用户消息读取的旧展示字段",
            "attachments": [
                AttachmentRef(
                    file_id=file_uri,
                    name="demo.mp4",
                    content_type="video/mp4",
                ).model_dump(mode="json")
            ],
        },
    )
    checkpoint = {
        "channel_values": {"messages": [user_message]},
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-video-display",
    }
    with _checkpoint_owner(tmp_path, "ses_019c673c9b157dfb8d2b3c46507d43f9"):
        await _put_checkpoint(
            saver,
            "ses_019c673c9b157dfb8d2b3c46507d43f9",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019c673c9b157dfb8d2b3c46507d43f9", limit=10
    )
    assert messages.items[0].content == "请按时间顺序说明这个视频。"
    assert "已抽取为" not in messages.items[0].content

    state_snapshot = await service.get_agent_state_messages(
        "ses_019c673c9b157dfb8d2b3c46507d43f9"
    )
    records = [json.loads(line) for line in state_snapshot.jsonl.splitlines()]
    assert "display_content" not in records[0].get("response_metadata", {})


def test_system_reminder_with_explicit_display_content_is_user_visible():
    prepared = internal_message_factory.build(
        kind="generated_session_result",
        control="处理生成结果。",
        sections=(
            PromptSection("control_context", {"source": "test"}),
            PromptSection("generated_session_result", "内部结果"),
        ),
        display_content="生成分支已结束，主会话正在处理返回结果。",
    )
    message = HumanMessage(
        content=prepared.content,
        response_metadata=prepared.metadata,
    )

    assert is_user_visible_message(message) is True


def test_literal_system_reminder_without_internal_metadata_stays_visible():
    message = HumanMessage(content="<system_reminder>提醒</system_reminder>")

    assert is_user_visible_message(message) is True


def test_registered_hidden_system_reminder_stays_hidden():
    prepared = internal_message_factory.build(
        kind="checkpoint_reminder",
        control="继续处理。",
    )
    message = HumanMessage(
        content=prepared.content,
        response_metadata=prepared.metadata,
    )

    assert is_user_visible_message(message) is False


@pytest.mark.asyncio
async def test_message_service_refusal_block(tmp_path, session_bundle_factory):
    """验证 refusal 块被识别并标记。"""
    saver = _build_message_checkpoint_saver(
        tmp_path, session_bundle_factory, "ses_019bb43f7d9374e482e381580fa355ba"
    )
    config = {
        "configurable": {
            "thread_id": get_session_path_resolver(tmp_path).main_thread_id(
                "ses_019bb43f7d9374e482e381580fa355ba"
            ),
            "checkpoint_ns": "",
        }
    }
    msg = AIMessage(
        content=[{"type": "refusal", "refusal": "我拒绝回答"}],
        response_metadata=_visible_metadata("msg_assistant"),
    )
    checkpoint = {
        "channel_values": {
            "messages": [
                HumanMessage(
                    content="hi",
                    response_metadata=_visible_metadata("msg_user"),
                ),
                msg,
            ]
        },
        "channel_versions": {"messages": "1"},
        "updated_channels": ["messages"],
        "id": "ckpt-rf",
    }
    with _checkpoint_owner(tmp_path, "ses_019bb43f7d9374e482e381580fa355ba"):
        await _put_checkpoint(
            saver,
            "ses_019bb43f7d9374e482e381580fa355ba",
            config,
            checkpoint,
            {"source": "test", "step": 1, "writes": {}},
            {"messages": "1"},
        )

    service = build_message_service(tmp_path, checkpointer=saver)
    messages = await service.list(
        session_id="ses_019bb43f7d9374e482e381580fa355ba", limit=10
    )

    assert messages.items[1].content == "[拒绝]我拒绝回答"
