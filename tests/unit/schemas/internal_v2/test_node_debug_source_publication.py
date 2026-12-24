"""调试展示路径允许原生值，资源导航和可移植方案仍按各自合同校验。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Literal

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticSerializationError

from app.agents.tools.debugging.payloads import _success
from app.core.resource_uri import file_uri_child
from app.schemas.internal_v2.node_debug import (
    NodeDebugBreakpointDTO,
    NodeDebugConfigurationDTO,
    NodeDebugConfigurationInput,
    NodeDebugStackFrameDTO,
    NodeDebugStateDTO,
)

FILE = "backyard://workspace/22222222-2222-4222-8222-222222222222/resources/files/root/entry.mjs"
EXTERNAL = "backyard://gateway/gateway_" + "a" * 32 + "/resources/files/00000000000070008000000000000002/entry.mjs"
NATIVE = (
    "/private/inspector-secret.mjs", r"C:\private\inspector-secret.mjs",
    r"\\target\private\inspector-secret.mjs", "file:///private/inspector-secret.mjs",
)
Mode = Literal["python", "json", "json-text", "tool"]


@pytest.fixture
def state() -> NodeDebugStateDTO:
    frame = NodeDebugStackFrameDTO(
        call_frame_id="frame", function_name="f", url=FILE, path="entry.mjs", line=2, column=3,
    )
    return NodeDebugStateDTO(
        session_id="ses_019b9dffc29a779e8564d196f78bb0a6",
        thread_id="thr_01a100c4a1897a2d8d40b568d23fcbe6", status="paused",
        script_path="src/entry.mjs", working_directory="src",
        source_changed_paths=["src/entry.mjs"],
        breakpoints=[NodeDebugBreakpointDTO(
            breakpoint_id="bp", path="src/entry.mjs", line=2,
            created_at=datetime(2026, 11, 2, tzinfo=UTC),
        )],
        call_stack=[frame], last_stopped_frame=frame.model_copy(deep=True),
    )


@pytest.fixture
def configuration() -> NodeDebugConfigurationDTO:
    now = datetime(2026, 11, 2, tzinfo=UTC)
    return NodeDebugConfigurationDTO.model_validate({
        "configuration_id": "dbgcfg_" + "a" * 32, "name": "方案", "script_path": "entry.mjs",
        "created_at": now, "updated_at": now,
        "breakpoints": [{
            "breakpoint_id": "bp", "path": "entry.mjs", "line": 1, "created_at": now,
        }],
    })


@pytest.mark.parametrize("field", ["script_path", "working_directory", "breakpoints"])
@pytest.mark.parametrize("native", NATIVE)
def test_published_configuration_rejects_native_but_import_keeps_input(
    configuration: NodeDebugConfigurationDTO, field: str, native: str,
) -> None:
    payload = configuration.model_dump()
    if field == "breakpoints":
        payload[field] = [{**configuration.breakpoints[0].model_dump(), "path": native}]
    else:
        payload[field] = native
    imported = NodeDebugConfigurationInput.model_validate(payload)
    assert imported.model_dump() == payload
    assert NodeDebugConfigurationInput.model_validate_json(imported.model_dump_json()) == imported
    with pytest.raises(ValidationError):
        NodeDebugConfigurationDTO.model_validate(payload)


@pytest.mark.parametrize("field", ["script_path", "working_directory", "breakpoints"])
@pytest.mark.parametrize("native", NATIVE)
@pytest.mark.parametrize("mode", ["python", "json", "json-text"])
def test_mutated_configuration_refuses_publication(
    configuration: NodeDebugConfigurationDTO, field: str, native: str, mode: Mode,
) -> None:
    damaged = configuration.model_copy(deep=True)
    if field == "breakpoints":
        damaged.breakpoints[0] = damaged.breakpoints[0].model_copy(update={"path": native})
    else:
        damaged = damaged.model_copy(update={field: native})
    with pytest.raises(PydanticSerializationError) as failure:
        if mode == "json-text":
            damaged.model_dump_json()
        else:
            damaged.model_dump(mode=mode)
    assert native not in str(failure.value)


@pytest.mark.parametrize("field", ["script_path", "working_directory", "source_changed_paths",
                                 "breakpoints"])
@pytest.mark.parametrize("native", NATIVE)
def test_state_construction_preserves_native_display_path(
    state: NodeDebugStateDTO, field: str, native: str,
) -> None:
    payload = state.model_dump()
    if field == "breakpoints":
        payload[field] = [{**state.breakpoints[0].model_dump(), "path": native}]
    else:
        payload[field] = [native] if field == "source_changed_paths" else native
    assert NodeDebugStateDTO.model_validate(payload).model_dump() == payload


@pytest.mark.parametrize("field", ["script_path", "working_directory", "source_changed_paths",
                                 "breakpoints"])
@pytest.mark.parametrize("native", NATIVE)
@pytest.mark.parametrize("mode", ["python", "json", "json-text"])
def test_mutated_state_preserves_native_display_path(
    state: NodeDebugStateDTO, field: str, native: str, mode: Mode,
) -> None:
    before = state.model_dump_json()
    damaged = state.model_copy(deep=True)
    if field == "breakpoints":
        damaged.breakpoints[0] = damaged.breakpoints[0].model_copy(update={"path": native})
    else:
        damaged = damaged.model_copy(update={field: [native] if field == "source_changed_paths" else native})
    if mode == "json-text":
        assert NodeDebugStateDTO.model_validate_json(damaged.model_dump_json()) == damaged
    else:
        payload = damaged.model_dump(mode=mode)
        assert NodeDebugStateDTO.model_validate(payload) == damaged
    assert state.model_dump_json() == before


def test_state_relative_paths_keep_wire_and_nullable_root(state: NodeDebugStateDTO) -> None:
    payload = state.model_dump(mode="json")
    assert NodeDebugStateDTO.model_validate_json(state.model_dump_json()).model_dump(mode="json") == payload
    assert payload["script_path"] == payload["source_changed_paths"][0] == "src/entry.mjs"
    assert payload["breakpoints"][0]["path"] == "src/entry.mjs"
    assert payload["working_directory"] == "src"
    for directory in (None, "", "中文 子目录/100%"):
        copy = state.model_copy(update={"working_directory": directory, "script_path": None})
        assert NodeDebugStateDTO.model_validate_json(copy.model_dump_json()) == copy


@pytest.mark.parametrize("field", ["url"])
@pytest.mark.parametrize("native", NATIVE)
def test_frame_construction_refuses_native_source(field: str, native: str) -> None:
    payload = {"call_frame_id": "frame", "function_name": "f", "url": FILE,
               "path": "entry.mjs", "line": 2, "column": 3, field: native}
    with pytest.raises(ValidationError):
        NodeDebugStackFrameDTO.model_validate(payload)


@pytest.mark.parametrize("field", ["url"])
@pytest.mark.parametrize("native", NATIVE)
@pytest.mark.parametrize("container", ["frame", "call_stack", "last_stopped_frame"])
@pytest.mark.parametrize("mode", ["python", "json", "json-text", "tool"])
def test_mutated_frame_refuses_publication(
    state: NodeDebugStateDTO, field: str, native: str, container: str, mode: Mode,
) -> None:
    before = state.model_dump_json()
    damaged = state.model_copy(deep=True)
    frame = damaged.call_stack[0].model_copy(update={field: native})
    published: BaseModel = damaged
    if container == "frame":
        published = frame
    elif container == "call_stack":
        damaged.call_stack[0] = frame
    else:
        damaged.last_stopped_frame = frame
    with pytest.raises(PydanticSerializationError) as failure:
        if mode == "tool":
            # 工具复用同一 State 序列化入口，不能在模型响应里绕过检查。
            if container == "frame":
                damaged.call_stack[0] = frame
            _success(
                "调用栈", damaged.model_copy(update={"status": "exited"}), tool_name="stop_debugging",
                file_uri=lambda path: file_uri_child(FILE.rsplit("/", 1)[0], *PurePosixPath(path).parts),
            )
        elif mode == "json-text":
            published.model_dump_json()
        else:
            published.model_dump(mode=mode)
    assert native not in str(failure.value)
    assert state.model_dump_json() == before


@pytest.mark.parametrize("url", [FILE, EXTERNAL, "node:internal/modules/run_main", "evalmachine.<anonymous>",
                                 "https://example.test/source.js", "webpack:///src/entry.mjs", "", "u",
                                 FILE.replace("22222222-2222-4222-8222-222222222222", "unavailable")])
def test_source_uris_and_nonfile_inspector_labels_keep_wire(state: NodeDebugStateDTO, url: str) -> None:
    frame = state.call_stack[0].model_copy(update={"url": url})
    assert NodeDebugStackFrameDTO.model_validate_json(frame.model_dump_json()).url == url
    assert frame.model_dump(mode="python")["url"] == url
    assert frame.model_dump(mode="json")["url"] == url


def test_path_remains_optional_and_relative(state: NodeDebugStateDTO) -> None:
    for path in (None, "entry.mjs", "中文 子目录/100%.mjs", "file:entry.mjs", "C:entry.mjs"):
        frame = state.call_stack[0].model_copy(update={"path": path})
        assert NodeDebugStackFrameDTO.model_validate_json(frame.model_dump_json()).path == path


@pytest.mark.parametrize("url", [
    "backyard://workspace//resources/files/root/entry.mjs",
    FILE.replace("/files/root/entry.mjs", "/config/workspace_inline"),
    FILE + "?revision=1", FILE + "#L1", "FILE:///private/inspector-secret.mjs",
])
def test_source_url_rejects_wrong_domain_or_noncanonical_address(state: NodeDebugStateDTO, url: str) -> None:
    with pytest.raises(ValidationError):
        NodeDebugStackFrameDTO.model_validate({**state.call_stack[0].model_dump(), "url": url})
    with pytest.raises(PydanticSerializationError):
        state.call_stack[0].model_copy(update={"url": url}).model_dump_json()


@pytest.mark.parametrize("native", NATIVE)
@pytest.mark.parametrize("container", ["call_stack", "last_stopped_frame"])
def test_frame_display_path_keeps_native_value_with_uri_navigation(
    state: NodeDebugStateDTO, native: str, container: str,
) -> None:
    frame = state.call_stack[0].model_copy(update={"path": native})
    candidate = state.model_copy(deep=True)
    if container == "call_stack":
        candidate.call_stack[0] = frame
    else:
        candidate.last_stopped_frame = frame
    restored = NodeDebugStateDTO.model_validate_json(candidate.model_dump_json())
    published = restored.call_stack[0] if container == "call_stack" else restored.last_stopped_frame
    assert published is not None and published.path == native and published.url == FILE
