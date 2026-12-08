"""共用的文本 unified diff；保留 difflib 的匹配、autojunk 与三行上下文语义。"""

import re
from collections.abc import Iterator

from cdifflib import CSequenceMatcher

_LINE_ENDINGS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_UNIFIED_HUNK = re.compile(rf"(?<![^{_LINE_ENDINGS}])@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@\n")
_NO_FINAL_NEWLINE = "\\ No newline at end of file\n"


def iter_unified_diff(
    before_content: str, after_content: str, *, fromfile: str, tofile: str,
) -> Iterator[str]:
    before = before_content.splitlines(keepends=True)
    after = after_content.splitlines(keepends=True)
    for index, group in enumerate(CSequenceMatcher(None, before, after).get_grouped_opcodes(3)):
        if index == 0:
            yield f"--- {fromfile}\n"
            yield f"+++ {tofile}\n"
        first, last = group[0], group[-1]
        ranges = []
        for start, end in ((first[1], last[2]), (first[3], last[4])):
            length = end - start
            beginning = start + 1 if length else start
            ranges.append(str(beginning) if length == 1 else f"{beginning},{length}")
        yield f"@@ -{ranges[0]} +{ranges[1]} @@\n"
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                yield from (" " + line for line in before[i1:i2])
            if tag in {"replace", "delete"}:
                yield from ("-" + line for line in before[i1:i2])
            if tag in {"replace", "insert"}:
                yield from ("+" + line for line in after[j1:j2])


def source_unified_diff(before: str, after: str, *, fromfile: str, tofile: str) -> str:
    """保留来源的原始行尾，令无末尾换行的正文也能精确重放。"""
    return "".join(
        line if line[-1] in _LINE_ENDINGS else line + "\n" + _NO_FINAL_NEWLINE
        for line in iter_unified_diff(before, after, fromfile=fromfile, tofile=tofile)
    )


def apply_source_unified_diff(before: str, diff: str) -> str:
    """精确应用 source_unified_diff 生成的补丁。"""
    header, *hunks = _UNIFIED_HUNK.split(diff)
    headers = header.splitlines()
    if not hunks or len(headers) != 2 or not headers[0].startswith("--- ") or not headers[1].startswith("+++ "):
        raise ValueError("来源 diff 缺少有效头部")
    original = before.splitlines(keepends=True)
    result: list[str] = []
    cursor = 0
    for index in range(0, len(hunks), 5):
        start, count, output_start, output_count, body = hunks[index:index + 5]
        old_count, new_count = int(count or 1), int(output_count or 1)
        offset = int(start) - int(old_count != 0)
        if not cursor <= offset <= len(original):
            raise ValueError("来源 diff 基准范围无效")
        result.extend(original[cursor:offset])
        if len(result) != int(output_start) - int(new_count != 0):
            raise ValueError("来源 diff 目标范围无效")
        cursor = offset
        written = len(result)
        lines = body.splitlines(keepends=True)
        for line_index, line in enumerate(lines):
            if line == _NO_FINAL_NEWLINE:
                continue
            text = line[1:]
            if lines[line_index + 1:line_index + 2] == [_NO_FINAL_NEWLINE]:
                text = text.removesuffix("\n")
            if line[:1] in {" ", "-"}:
                if cursor >= len(original) or original[cursor] != text:
                    raise ValueError("来源 diff 与封存基准正文不一致")
                cursor += 1
            elif not line.startswith("+"):
                raise ValueError("来源 diff 包含无效行")
            if line[:1] in {" ", "+"}:
                result.append(text)
        if cursor - offset != old_count or len(result) - written != new_count:
            raise ValueError("来源 diff 行数不一致")
    result.extend(original[cursor:])
    return "".join(result)
