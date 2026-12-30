from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ConfigNodeInspectionDTO(_message.Message):
    __slots__ = ("node_id", "parent_id", "source_key", "source_uri", "definition_path", "reference")
    NODE_ID_FIELD_NUMBER: _ClassVar[int]
    PARENT_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    SOURCE_URI_FIELD_NUMBER: _ClassVar[int]
    DEFINITION_PATH_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    node_id: str
    parent_id: str
    source_key: str
    source_uri: str
    definition_path: str
    reference: str
    def __init__(self, node_id: _Optional[str] = ..., parent_id: _Optional[str] = ..., source_key: _Optional[str] = ..., source_uri: _Optional[str] = ..., definition_path: _Optional[str] = ..., reference: _Optional[str] = ...) -> None: ...

class ConfigFieldMatchDTO(_message.Message):
    __slots__ = ("id", "name", "match", "evidence", "writable", "definition_path", "rank", "installation_id")
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    MATCH_FIELD_NUMBER: _ClassVar[int]
    EVIDENCE_FIELD_NUMBER: _ClassVar[int]
    WRITABLE_FIELD_NUMBER: _ClassVar[int]
    DEFINITION_PATH_FIELD_NUMBER: _ClassVar[int]
    RANK_FIELD_NUMBER: _ClassVar[int]
    INSTALLATION_ID_FIELD_NUMBER: _ClassVar[int]
    id: str
    name: str
    match: str
    evidence: str
    writable: bool
    definition_path: str
    rank: int
    installation_id: str
    def __init__(self, id: _Optional[str] = ..., name: _Optional[str] = ..., match: _Optional[str] = ..., evidence: _Optional[str] = ..., writable: _Optional[bool] = ..., definition_path: _Optional[str] = ..., rank: _Optional[int] = ..., installation_id: _Optional[str] = ...) -> None: ...

class ConfigFieldPageDTO(_message.Message):
    __slots__ = ("gateway_id", "workspace_id", "source_key", "items", "next_offset", "revision")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCE_KEY_FIELD_NUMBER: _ClassVar[int]
    ITEMS_FIELD_NUMBER: _ClassVar[int]
    NEXT_OFFSET_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    workspace_id: str
    source_key: str
    items: _containers.RepeatedCompositeFieldContainer[ConfigFieldMatchDTO]
    next_offset: int
    revision: str
    def __init__(self, gateway_id: _Optional[str] = ..., workspace_id: _Optional[str] = ..., source_key: _Optional[str] = ..., items: _Optional[_Iterable[_Union[ConfigFieldMatchDTO, _Mapping]]] = ..., next_offset: _Optional[int] = ..., revision: _Optional[str] = ...) -> None: ...
