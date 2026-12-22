"""公开 catalog 节点到可复用搜索键的纯投影，不读取工作区文件。"""

from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC

from app.core.fuzzy import is_subsequence
from app.schemas.internal_v2.session_navigation import SessionCatalogNodeDTO

# 名称、稳定 ID、逻辑目录路径、冻结 UTC 创建位置；字段之间不能拼接匹配。
CatalogSearchTerms = tuple[str, str, str, str]


def iter_catalog_matches(
    nodes: Iterable[SessionCatalogNodeDTO],
    terms_by_id: Mapping[str, CatalogSearchTerms],
    normalized_query: str,
    *,
    check: Callable[[], None] = lambda: None,
) -> Iterator[tuple[tuple[str, str, str], SessionCatalogNodeDTO]]:
    """在线目录与派生镜像共用召回及稳定同分键，不拼接不同字段。"""
    for node in nodes:
        check()
        terms = terms_by_id[node.node_id]
        if any(is_subsequence(normalized_query, term) for term in terms):
            yield (terms[0], terms[3], node.node_id), node


def catalog_search_terms(
    nodes: Mapping[str, SessionCatalogNodeDTO],
    *, check: Callable[[], None] = lambda: None, node_ids: Iterable[str] | None = None,
) -> dict[str, CatalogSearchTerms]:
    selected = nodes.keys() if node_ids is None else tuple(node_ids)
    paths: dict[str, str] = {}
    for node_id in selected:
        check()
        chain: list[SessionCatalogNodeDTO] = []
        visited: set[str] = set()
        current = nodes[node_id]
        while current.node_id not in paths:
            check()
            if current.node_id in visited:
                raise ValueError(f"会话目录搜索父链包含循环: {current.node_id}")
            visited.add(current.node_id)
            chain.append(current)
            if current.parent_node_id is None:
                break
            current = nodes[current.parent_node_id]
        path = paths.get(current.node_id, "")
        for item in reversed(chain):
            path = f"{path}/{item.name}" if path else item.name
            paths[item.node_id] = path
    terms = {}
    for node_id in selected:
        check()
        node = nodes[node_id]
        terms[node.node_id] = (
            node.name.casefold(),
            node.node_id.casefold(),
            paths[node.node_id].casefold(),
            f"{node.created_at.astimezone(UTC):%Y/%m/%d}/{node.session_id}".casefold()
            if node.created_at is not None and node.session_id is not None
            else "",
        )
    return terms
