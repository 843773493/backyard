"""按需加载 libgit2 的统一差分生成。"""

from pygit2 import Patch
from pygit2.enums import DiffOption


def unified_diff_data(before: str, after: str) -> bytes:
    return Patch.create_from(
        before.encode("utf-8"), after.encode("utf-8"),
        "before", "after", flag=DiffOption.FORCE_TEXT, context_lines=3,
    ).data
