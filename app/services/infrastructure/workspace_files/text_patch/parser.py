from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from app.services.infrastructure.workspace_files.text_patch.matcher import (
    ContextMatcher,
    IndentStyle,
    find_hint,
    guess_indentation,
    indent_level,
    indent_unit,
    replace_explicit_newlines,
    replace_explicit_tabs,
    transform_indentation,
)
from app.services.infrastructure.workspace_files.text_patch.models import (
    ActionType,
    Chunk,
    DiffError,
    Fuzz,
    InvalidContextError,
    InvalidPatchFormatError,
)

PATCH_PREFIX = "*** Begin Patch"
PATCH_SUFFIX = "*** End Patch"
ADD_FILE_PREFIX = "*** Add File: "
DELETE_FILE_PREFIX = "*** Delete File: "
UPDATE_FILE_PREFIX = "*** Update File: "
MOVE_FILE_TO_PREFIX = "*** Move to: "
END_OF_FILE_PREFIX = "*** End of File"
FILE_HEADERS = {UPDATE_FILE_PREFIX: ActionType.UPDATE, DELETE_FILE_PREFIX: ActionType.DELETE,
                ADD_FILE_PREFIX: ActionType.ADD}
CHUNK_DELIMITER = "@@"
AVOID_EXPLICIT_TABS_REGEX = re.compile(r"\.(tex|latex|sty|cls|bib|bst|ins)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Section:
    context: list[str]
    chunks: list[Chunk]
    end_index: int
    eof: bool
    fuzz_merges: int


class _Mode(StrEnum):
    ADD = "add"
    DELETE = "delete"
    KEEP = "keep"


class _Parser:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.index = 0
        self.fuzz = Fuzz.NONE

    def _parse_update_file(
        self,
        path: str,
        text: str,
        target_indent: IndentStyle,
    ) -> list[Chunk]:
        chunks = []
        file_lines = text.split("\n")
        matcher = ContextMatcher(path, file_lines)
        should_replace_explicit_tabs = not AVOID_EXPLICIT_TABS_REGEX.search(path.rstrip())
        search_index = 0

        while not self._is_done(
            (
                PATCH_SUFFIX,
                UPDATE_FILE_PREFIX,
                DELETE_FILE_PREFIX,
                ADD_FILE_PREFIX,
                END_OF_FILE_PREFIX,
            )
        ):
            section_line = self.lines[self.index] if self.lines[self.index].startswith(CHUNK_DELIMITER) else ""
            if section_line:
                self.index += 1
            section_hint = section_line[len(CHUNK_DELIMITER) :].strip()
            if not section_line and search_index != 0:
                current = self.lines[self.index] if self.index < len(self.lines) else "<EOF>"
                raise DiffError(
                    "Invalid line. Consider splitting each change into individual "
                    f"apply_patch tool calls:\n{current}"
                )
            if section_hint:
                hinted_index = find_hint(file_lines, section_hint, search_index)
                if hinted_index is not None:
                    search_index = hinted_index

            section = _peek_next_section(self.lines, self.index)
            match = None
            for fuzz_merge in range(section.fuzz_merges + 1):
                if fuzz_merge:
                    section = _peek_next_section(self.lines, self.index, fuzz_merge)
                match = matcher.find(
                    section.context,
                    search_index,
                    section.eof,
                )
                if match is None:
                    match = matcher.find(section.context, 0, section.eof)
                if match is not None:
                    if fuzz_merge:
                        match.fuzz |= Fuzz.MERGED_OPERATOR_SECTION
                    break

            if match is None:
                context = "\n".join(section.context)
                location = "EOF context" if section.eof else "context"
                raise InvalidContextError(
                    f"Invalid {location} at line {search_index}:\n{context}",
                    file_path=path,
                )

            self.fuzz |= match.fuzz
            source_indent = guess_indentation(
                [line for chunk in section.chunks for line in chunk.ins_lines]
                + section.context,
                fallback=target_indent,
            )
            matched_indent = indent_level(
                file_lines[match.line] if match.line < len(file_lines) else "",
                target_indent.tab_size,
            )
            first_context = section.context[0] if section.context else ""
            if match.fuzz & Fuzz.NORMALIZED_EXPLICIT_NL:
                first_context = replace_explicit_newlines(first_context)
            elif match.fuzz & Fuzz.NORMALIZED_EXPLICIT_TAB:
                first_context = replace_explicit_tabs(first_context)
            source_level = indent_level(first_context, source_indent.tab_size)
            extra_indent = indent_unit(target_indent) * max(0, matched_indent - source_level)

            for chunk in section.chunks:
                chunk.orig_index += match.line
                if match.fuzz & Fuzz.NORMALIZED_EXPLICIT_NL:
                    chunk.ins_lines = [replace_explicit_newlines(line) for line in chunk.ins_lines]
                    chunk.del_lines = [replace_explicit_newlines(line) for line in chunk.del_lines]
                if should_replace_explicit_tabs or match.fuzz & Fuzz.NORMALIZED_EXPLICIT_TAB:
                    chunk.ins_lines = [replace_explicit_tabs(line) for line in chunk.ins_lines]
                chunk.ins_lines = [
                    line
                    if not line.strip()
                    else extra_indent + transform_indentation(line, source_indent, target_indent)
                    for line in chunk.ins_lines
                ]
                if match.fuzz & Fuzz.NORMALIZED_EXPLICIT_TAB:
                    chunk.del_lines = [replace_explicit_tabs(line) for line in chunk.del_lines]
                chunks.append(chunk)

            search_index = match.line + len(section.context)
            self.index = section.end_index

        return chunks

    def _parse_add_file(self) -> list[str]:
        content: list[str] = []
        while not self._is_done(
            (PATCH_SUFFIX, UPDATE_FILE_PREFIX, DELETE_FILE_PREFIX, ADD_FILE_PREFIX)
        ):
            line = self.lines[self.index]
            self.index += 1
            if not line.startswith("+"):
                raise InvalidPatchFormatError(f"Invalid Add File Line: {line}")
            content.append(line[1:])
        return content

    def _is_done(self, prefixes: tuple[str, ...]) -> bool:
        if self.index >= len(self.lines):
            return True
        current = self.lines[self.index]
        return any(current.startswith(prefix.strip()) for prefix in prefixes)

@dataclass(frozen=True, slots=True)
class PatchFile:
    name: str
    kind: ActionType
    move_to: str | None
    lines: list[str]

    def match(self, previous: str | None) -> tuple[str | None, Fuzz]:
        parser = _Parser(self.lines)
        if self.kind is ActionType.ADD:
            content = "\n".join(parser._parse_add_file())
        elif previous is None:
            raise DiffError(f"{self.kind.name.title()} File Error: Missing File: {self.name}")
        elif self.kind is ActionType.UPDATE:
            chunks = parser._parse_update_file(self.name, previous, guess_indentation(previous.split("\n")))
            content = _get_updated_file(previous, chunks, self.name)
        else:
            content = None
        if parser.index != len(self.lines) - 1:
            raise DiffError(f"Unknown Line: {self.lines[parser.index]}")
        return content, parser.fuzz


def identify_files_affected(text: str) -> list[str]:
    prefixes = (*FILE_HEADERS, MOVE_FILE_TO_PREFIX)
    result: dict[str, None] = {}
    for line in text.strip().split("\n"):
        for prefix in prefixes:
            if line.startswith(prefix):
                result.setdefault(line[len(prefix) :], None)
                break
    return list(result)


def split_patch_files(text: str) -> list[PatchFile]:
    """按文件保留补丁段，执行时可用同一匹配器重新定位该文件。"""
    if not text.startswith(PATCH_PREFIX + "\n"):
        raise InvalidPatchFormatError("Patch must start with *** Begin Patch\\n")
    lines = text.strip().split("\n")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.startswith(PATCH_SUFFIX)), len(lines))
    starts = [(i, prefix, kind) for i in range(1, end) for prefix, kind in FILE_HEADERS.items()
              if lines[i].startswith(prefix) or lines[i] == prefix.rstrip()]
    if not starts or starts[0][0] != 1:
        raise InvalidPatchFormatError("补丁缺少文件操作头")
    sections = []
    seen = set()
    for index, (start, prefix, kind) in enumerate(starts):
        name = lines[start][len(prefix):]
        if name in seen:
            raise DiffError(f"{kind.name.title()} File Error: Duplicate Path")
        seen.add(name)
        stop = starts[index + 1][0] if index + 1 < len(starts) else end
        move = (lines[start + 1][len(MOVE_FILE_TO_PREFIX):]
                if kind is ActionType.UPDATE and stop > start + 1 and lines[start + 1].startswith(MOVE_FILE_TO_PREFIX)
                else None)
        body_start = start + (1 if move is None else 2)
        sections.append(PatchFile(name, kind, move, [*lines[body_start:stop], PATCH_SUFFIX]))
    return sections


def _get_updated_file(text: str, chunks: list[Chunk], path: str) -> str:
    source = text.split("\n")
    destination: list[str] = []
    source_index = 0
    for chunk in chunks:
        if chunk.orig_index > len(source):
            raise DiffError(
                f"{path}: chunk.origIndex {chunk.orig_index} > len(lines) {len(source)}"
            )
        if source_index > chunk.orig_index:
            raise DiffError(
                f"{path}: origIndex {source_index} > chunk.origIndex {chunk.orig_index}"
            )
        destination.extend(source[source_index : chunk.orig_index])
        source_index = chunk.orig_index
        destination.extend(chunk.ins_lines)
        source_index += len(chunk.del_lines)
    destination.extend(source[source_index:])
    return "\n".join(destination)


def _peek_next_section(lines: list[str], initial_index: int, fuzz_merge: int = 0) -> _Section:
    index = initial_index
    old: list[str] = []
    deleted: list[str] = []
    inserted: list[str] = []
    chunks: list[Chunk] = []
    mode = _Mode.KEEP
    fuzz_merge_number = 0
    section_prefixes = (
        CHUNK_DELIMITER,
        PATCH_SUFFIX,
        UPDATE_FILE_PREFIX,
        DELETE_FILE_PREFIX,
        ADD_FILE_PREFIX,
        END_OF_FILE_PREFIX,
    )

    while index < len(lines):
        current = lines[index]
        if any(current.startswith(prefix.strip()) for prefix in section_prefixes):
            if mode == _Mode.KEEP and old and not old[-1].strip():
                old.pop()
            break
        if current == "***":
            break
        if current.startswith("***"):
            raise InvalidPatchFormatError(f"Invalid Line: {current}")
        index += 1
        last_mode = mode
        line = current
        if line.startswith("+"):
            mode = _Mode.ADD
        elif line.startswith("-"):
            mode = _Mode.DELETE
        elif line.startswith(" "):
            mode = _Mode.KEEP
        else:
            next_line = lines[index] if index < len(lines) else ""
            next_mode = (
                _Mode.ADD
                if next_line.startswith("+")
                else _Mode.DELETE
                if next_line.startswith("-")
                else _Mode.KEEP
            )
            can_fuzz = mode != _Mode.KEEP and next_mode == mode
            mode = _Mode.KEEP
            line = " " + line
            if can_fuzz:
                fuzz_merge_number += 1
                if fuzz_merge == fuzz_merge_number:
                    mode = next_mode

        line = line[1:]
        if mode == _Mode.KEEP and last_mode != mode:
            if inserted or deleted:
                chunks.append(
                    Chunk(
                        orig_index=len(old) - len(deleted),
                        del_lines=deleted,
                        ins_lines=inserted,
                    )
                )
            deleted = []
            inserted = []
        if mode == _Mode.DELETE:
            deleted.append(line)
            old.append(line)
        elif mode == _Mode.ADD:
            inserted.append(line)
        else:
            old.append(line)

    if inserted or deleted:
        chunks.append(
            Chunk(
                orig_index=len(old) - len(deleted),
                del_lines=deleted,
                ins_lines=inserted,
            )
        )
    eof = index < len(lines) and lines[index] == END_OF_FILE_PREFIX
    if eof:
        index += 1
    return _Section(old, chunks, index, eof, fuzz_merge_number)
