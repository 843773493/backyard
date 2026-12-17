import json
from pathlib import Path

import pytest

from app.gateway.control.navigation import WorkspaceNavigationStore
from app.gateway.registry import WorkspaceTarget
from app.schemas.gateway_control import (
    WorkspaceFolderCreateRequest,
    WorkspaceNavigationNodeUpdateRequest,
    WorkspaceNavigationPlacementRequest,
)

GATEWAY = "gateway_" + "a" * 32
WORKSPACES = tuple(f"00000000-0000-4000-8000-{index:012d}" for index in range(1, 4))


def _target(workspace_id: str) -> WorkspaceTarget:
    return WorkspaceTarget(
        gateway_id=GATEWAY,
        workspace_id=workspace_id,
        name=workspace_id,
        root_path=f"/tmp/{workspace_id}",
        backend_url="http://127.0.0.1:8010",
        connection_kind="local",
    )


def _sibling_ids(
    store: WorkspaceNavigationStore,
    targets: tuple[WorkspaceTarget, ...],
    parent_node_id: str | None,
) -> list[str]:
    return [
        node.node_id
        for node in store.list_tree(targets).nodes
        if node.parent_node_id == parent_node_id
    ]


def test_place_moves_and_renumbers_workspace_navigation(tmp_path: Path) -> None:
    store = WorkspaceNavigationStore(storage_path=tmp_path / "workspace-tree.json")
    targets = tuple(_target(workspace_id) for workspace_id in WORKSPACES)
    initial = store.list_tree(targets)
    refs = {
        (node.workspace.gateway_id, node.workspace.workspace_id): node
        for node in initial.nodes
        if node.kind == "workspace_ref" and node.workspace is not None
    }
    assert set(refs) == {target.key for target in targets}
    folder = next(
        node
        for node in store.create_folder(
            WorkspaceFolderCreateRequest(name="项目"),
            targets,
        ).nodes
        if node.kind == "workspace_folder"
    )

    reordered = store.place(
        WorkspaceNavigationPlacementRequest(
            node_id=folder.node_id,
            parent_node_id=None,
            mode="before",
            target_node_id=refs[targets[1].key].node_id,
        ),
        targets,
    )
    assert [
        node.node_id
        for node in reordered.nodes
        if node.parent_node_id is None
    ] == [
        refs[targets[0].key].node_id,
        folder.node_id,
        refs[targets[1].key].node_id,
        refs[targets[2].key].node_id,
    ]
    assert [
        node.position
        for node in reordered.nodes
        if node.parent_node_id is None
    ] == [0, 1, 2, 3]

    moved = store.place(
        WorkspaceNavigationPlacementRequest(
            node_id=refs[targets[2].key].node_id,
            parent_node_id=folder.node_id,
            mode="last",
        ),
        targets,
    )
    assert _sibling_ids(store, targets, folder.node_id) == [refs[targets[2].key].node_id]
    assert [
        node.position
        for node in moved.nodes
        if node.parent_node_id is None
    ] == [0, 1, 2]
    persisted = json.loads((tmp_path / "workspace-tree.json").read_text())
    assert persisted["schema_version"] == 2
    assert {
        node["node_id"]: node["workspace"]
        for node in persisted["nodes"]
        if node["kind"] == "workspace_ref"
    } == {
        refs[target.key].node_id: {"gateway_id": target.gateway_id, "workspace_id": target.workspace_id}
        for target in targets
    }


def test_place_rejects_target_from_another_parent(tmp_path: Path) -> None:
    store = WorkspaceNavigationStore(storage_path=tmp_path / "workspace-tree.json")
    targets = tuple(_target(workspace_id) for workspace_id in WORKSPACES[:2])
    initial = store.list_tree(targets)
    refs = [node for node in initial.nodes if node.kind == "workspace_ref"]
    folder = next(
        node
        for node in store.create_folder(
            WorkspaceFolderCreateRequest(name="项目"),
            targets,
        ).nodes
        if node.kind == "workspace_folder"
    )
    store.place(
        WorkspaceNavigationPlacementRequest(
            node_id=refs[0].node_id,
            parent_node_id=folder.node_id,
            mode="last",
        ),
        targets,
    )

    with pytest.raises(ValueError, match="排序目标不在目标父节点下"):
        store.place(
            WorkspaceNavigationPlacementRequest(
                node_id=refs[1].node_id,
                parent_node_id=None,
                mode="before",
                target_node_id=refs[0].node_id,
            ),
            targets,
        )


def test_create_folder_appends_after_gapped_sibling_positions(tmp_path: Path) -> None:
    store = WorkspaceNavigationStore(storage_path=tmp_path / "workspace-tree.json")
    targets = tuple(_target(workspace_id) for workspace_id in WORKSPACES)
    store.list_tree(targets)
    # 工作区注册表丢失中间目标后，剩余兄弟位置带空洞：[0, 2, 3]。
    remaining = store.list_tree((targets[0], targets[2]))
    assert [node.position for node in remaining.nodes] == [0, 2]

    created = store.create_folder(WorkspaceFolderCreateRequest(name="追加目录"), targets)
    root_nodes = [node for node in created.nodes if node.parent_node_id is None]
    folder = next(node for node in created.nodes if node.kind == "workspace_folder")
    assert root_nodes[-1] is folder
    assert folder.position == max(
        node.position for node in root_nodes if node.node_id != folder.node_id
    ) + 1


def test_only_sibling_folders_compete_for_a_name(tmp_path: Path) -> None:
    store = WorkspaceNavigationStore(storage_path=tmp_path / "workspace-tree.json")
    targets = tuple(_target(workspace_id) for workspace_id in WORKSPACES[:2])
    for target in targets:
        target.name = "项目"
    initial = store.create_folder(WorkspaceFolderCreateRequest(name="项目"), targets)
    assert {node.workspace.workspace_id for node in initial.nodes if node.workspace and node.name == "项目"} == set(WORKSPACES[:2])
    root = next(node for node in initial.nodes if node.kind == "workspace_folder")
    nested = store.create_folder(WorkspaceFolderCreateRequest(name="项目", parent_node_id=root.node_id), targets)
    child = next(node for node in nested.nodes if node.parent_node_id == root.node_id)
    before = store.create_folder(WorkspaceFolderCreateRequest(name="另一个"), targets)
    other = next(node for node in before.nodes if node.name == "另一个")

    with pytest.raises(ValueError, match="同名工作区文件夹"):
        store.create_folder(WorkspaceFolderCreateRequest(name="项目"), targets)
    with pytest.raises(ValueError, match="同名工作区文件夹"):
        store.update_node(other.node_id, WorkspaceNavigationNodeUpdateRequest(name="项目"), targets)
    with pytest.raises(ValueError, match="同名工作区文件夹"):
        store.update_node(child.node_id, WorkspaceNavigationNodeUpdateRequest(parent_node_id=None), targets)
    with pytest.raises(ValueError, match="同名工作区文件夹"):
        store.place(WorkspaceNavigationPlacementRequest(node_id=child.node_id, mode="last"), targets)
    assert store.list_tree(targets) == before
