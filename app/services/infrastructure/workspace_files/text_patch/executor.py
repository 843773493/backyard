"""V4A 文件操作的内容准备；路径、读盘和发布归统一文本 owner。"""
from __future__ import annotations

from collections.abc import Callable

from app.services.infrastructure.workspace_files.text_mutation import TextEdit
from app.services.infrastructure.workspace_files.text_patch.parser import (
    PatchFile,
    split_patch_files,
)
from app.services.infrastructure.workspace_files.text_publication import FilePreimage


class PatchPreparation:
    def __init__(self, patch_text: str) -> None:
        self.fuzz = 0
        self.edits = [TextEdit(section.name, section.kind.value, self._match_file(section), section.move_to)
                      for section in split_patch_files(patch_text)]

    def _match_file(self, section: PatchFile) -> Callable[[FilePreimage | None], bytes | None]:
        def match(before: FilePreimage | None) -> bytes | None:
            ending = "\r\n" if before and b"\r\n" in before.content and b"\n" not in before.content.replace(b"\r\n", b"") else "\n"
            current = None if before is None else before.content.decode("utf-8").replace(ending, "\n")
            content, fuzz = section.match(current)
            self.fuzz |= int(fuzz)
            return None if content is None else content.replace("\n", ending).encode("utf-8")

        return match
