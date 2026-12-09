from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntFlag, StrEnum


class ActionType(StrEnum):
    ADD = "add"
    DELETE = "delete"
    UPDATE = "update"


class Fuzz(IntFlag):
    NONE = 0
    IGNORED_TRAILING_WHITESPACE = 1 << 1
    NORMALIZED_EXPLICIT_TAB = 1 << 2
    IGNORED_WHITESPACE = 1 << 3
    EDIT_DISTANCE_MATCH = 1 << 4
    IGNORED_EOF_SIGNAL = 1 << 5
    MERGED_OPERATOR_SECTION = 1 << 6
    NORMALIZED_EXPLICIT_NL = 1 << 7


@dataclass(slots=True)
class Chunk:
    orig_index: int
    del_lines: list[str] = field(default_factory=list)
    ins_lines: list[str] = field(default_factory=list)


class DiffError(ValueError):
    pass


class InvalidPatchFormatError(DiffError):
    pass


class InvalidContextError(DiffError):
    def __init__(self, message: str, *, file_path: str) -> None:
        super().__init__(message)
        self.file_path = file_path
