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

class ToolUi(_message.Message):
    __slots__ = ("activity", "program")
    ACTIVITY_FIELD_NUMBER: _ClassVar[int]
    PROGRAM_FIELD_NUMBER: _ClassVar[int]
    activity: ToolActivityUi
    program: ProgramSummary
    def __init__(self, activity: _Optional[_Union[ToolActivityUi, _Mapping]] = ..., program: _Optional[_Union[ProgramSummary, _Mapping]] = ...) -> None: ...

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
