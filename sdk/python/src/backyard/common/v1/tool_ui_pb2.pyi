from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ToolActivityUi(_message.Message):
    __slots__ = ("running",)
    class RunningEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    RUNNING_FIELD_NUMBER: _ClassVar[int]
    running: _containers.ScalarMap[str, str]
    def __init__(self, running: _Optional[_Mapping[str, str]] = ...) -> None: ...

class ToolUi(_message.Message):
    __slots__ = ("activity",)
    ACTIVITY_FIELD_NUMBER: _ClassVar[int]
    activity: ToolActivityUi
    def __init__(self, activity: _Optional[_Union[ToolActivityUi, _Mapping]] = ...) -> None: ...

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
