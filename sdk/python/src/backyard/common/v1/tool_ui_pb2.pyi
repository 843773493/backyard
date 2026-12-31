from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ToolActivityUi(_message.Message):
    __slots__ = ("running", "category", "target_field", "target")
    class RunningEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    CATEGORY_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_FIELD_NUMBER: _ClassVar[int]
    TARGET_FIELD_NUMBER: _ClassVar[int]
    running: _containers.ScalarMap[str, str]
    category: str
    target_field: str
    target: str
    def __init__(self, running: _Optional[_Mapping[str, str]] = ..., category: _Optional[str] = ..., target_field: _Optional[str] = ..., target: _Optional[str] = ...) -> None: ...

class ProgramCategory(_message.Message):
    __slots__ = ("category", "count", "first")
    CATEGORY_FIELD_NUMBER: _ClassVar[int]
    COUNT_FIELD_NUMBER: _ClassVar[int]
    FIRST_FIELD_NUMBER: _ClassVar[int]
    category: str
    count: int
    first: int
    def __init__(self, category: _Optional[str] = ..., count: _Optional[int] = ..., first: _Optional[int] = ...) -> None: ...

class ProgramSummary(_message.Message):
    __slots__ = ("states", "categories")
    class StatesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...
    STATES_FIELD_NUMBER: _ClassVar[int]
    CATEGORIES_FIELD_NUMBER: _ClassVar[int]
    states: _containers.ScalarMap[str, int]
    categories: _containers.RepeatedCompositeFieldContainer[ProgramCategory]
    def __init__(self, states: _Optional[_Mapping[str, int]] = ..., categories: _Optional[_Iterable[_Union[ProgramCategory, _Mapping]]] = ...) -> None: ...

class TerminalAction(_message.Message):
    __slots__ = ("resource_id", "single_command")
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    SINGLE_COMMAND_FIELD_NUMBER: _ClassVar[int]
    resource_id: str
    single_command: bool
    def __init__(self, resource_id: _Optional[str] = ..., single_command: _Optional[bool] = ...) -> None: ...

class DownloadAction(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "path", "name")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    PATH_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    path: str
    name: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., path: _Optional[str] = ..., name: _Optional[str] = ...) -> None: ...

class McpRegistrationAction(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "server_id", "registration_id", "display_name", "persistent")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SERVER_ID_FIELD_NUMBER: _ClassVar[int]
    REGISTRATION_ID_FIELD_NUMBER: _ClassVar[int]
    DISPLAY_NAME_FIELD_NUMBER: _ClassVar[int]
    PERSISTENT_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    server_id: str
    registration_id: str
    display_name: str
    persistent: bool
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., server_id: _Optional[str] = ..., registration_id: _Optional[str] = ..., display_name: _Optional[str] = ..., persistent: _Optional[bool] = ...) -> None: ...

class ToolUi(_message.Message):
    __slots__ = ("activity", "program", "presentation", "terminal", "download", "mcp")
    ACTIVITY_FIELD_NUMBER: _ClassVar[int]
    PROGRAM_FIELD_NUMBER: _ClassVar[int]
    PRESENTATION_FIELD_NUMBER: _ClassVar[int]
    TERMINAL_FIELD_NUMBER: _ClassVar[int]
    DOWNLOAD_FIELD_NUMBER: _ClassVar[int]
    MCP_FIELD_NUMBER: _ClassVar[int]
    activity: ToolActivityUi
    program: ProgramSummary
    presentation: str
    terminal: TerminalAction
    download: DownloadAction
    mcp: McpRegistrationAction
    def __init__(self, activity: _Optional[_Union[ToolActivityUi, _Mapping]] = ..., program: _Optional[_Union[ProgramSummary, _Mapping]] = ..., presentation: _Optional[str] = ..., terminal: _Optional[_Union[TerminalAction, _Mapping]] = ..., download: _Optional[_Union[DownloadAction, _Mapping]] = ..., mcp: _Optional[_Union[McpRegistrationAction, _Mapping]] = ...) -> None: ...

class PluginServiceUi(_message.Message):
    __slots__ = ("tools",)
    class ToolsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: ToolUi
        def __init__(self, key: _Optional[str] = ..., value: _Optional[_Union[ToolUi, _Mapping]] = ...) -> None: ...
    TOOLS_FIELD_NUMBER: _ClassVar[int]
    tools: _containers.MessageMap[str, ToolUi]
    def __init__(self, tools: _Optional[_Mapping[str, ToolUi]] = ...) -> None: ...

class ActivityTiming(_message.Message):
    __slots__ = ("elapsed_ms",)
    ELAPSED_MS_FIELD_NUMBER: _ClassVar[int]
    elapsed_ms: int
    def __init__(self, elapsed_ms: _Optional[int] = ...) -> None: ...
