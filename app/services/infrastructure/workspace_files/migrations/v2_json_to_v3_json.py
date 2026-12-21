"""将旧会话快照中已经可见的收藏固化为普通会话收藏。"""

from app.schemas.internal_v2.workspace import FileTreeShortcutDTO


# backyard.migrations:workspace.session-file-favorites.json:2:3
def merge_session_favorites(
    inherited: list[FileTreeShortcutDTO],
    session: list[FileTreeShortcutDTO],
) -> list[FileTreeShortcutDTO]:
    by_path = {item.path: item for item in inherited}
    for item in session:
        by_path.setdefault(item.path, item)
    return list(by_path.values())
