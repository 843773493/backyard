"""来源的 Git unified diff 与已封存补丁的读取。"""

import re

_LINE_ENDINGS = "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"
_HUNK_RANGE = r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
_LEGACY_HUNK = re.compile(rf"(?<![^{_LINE_ENDINGS}]){_HUNK_RANGE}\n")
_GIT_HUNK = re.compile(rf"^{_HUNK_RANGE}\n", re.MULTILINE)
_GIT_HUNK_HEADER = re.compile(rb"^(@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)[^\n]*\n", re.MULTILINE)
_NO_FINAL_NEWLINE = "\\ No newline at end of file\n"


def source_unified_diff(before: str, after: str) -> str:
    """保留原始字节的 Git 文本补丁，标题由来源协议决定。"""
    if before == after:
        return ""
    from app.core.text_diff_runtime import unified_diff_data

    patch = unified_diff_data(before, after)
    first = _GIT_HUNK_HEADER.search(patch)
    if first is None:
        raise ValueError("变化的来源正文没有 Git 文本差分")
    body = _GIT_HUNK_HEADER.sub(rb"\1\n", patch[first.start():]).decode("utf-8")
    return f"--- before\n+++ after\n{body}"


def _git_lines(text: str) -> list[str]:
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def apply_source_unified_diff(before: str, diff: str, *, legacy: bool = False) -> str:
    """Git 按 LF 分行；v1–v3 的已封存补丁使用原分行语义。"""
    split = (lambda text: text.splitlines(keepends=True)) if legacy else _git_lines
    header, *hunks = (_LEGACY_HUNK if legacy else _GIT_HUNK).split(diff)
    headers = split(header)
    if not hunks or len(headers) != 2 or not headers[0].startswith("--- ") or not headers[1].startswith("+++ "):
        raise ValueError("来源 diff 缺少有效头部")
    original = split(before)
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
        lines = split(body)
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
