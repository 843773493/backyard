from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Annotated

from pydantic import ValidationError

from app.core.identifier import create_prefixed_id
from app.gateway.control.storage import atomic_write_json
from app.gateway.registry import WorkspaceKey, WorkspaceTarget
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO
from app.schemas.gateway_control import (
    WorkspaceFolderCreateRequest,
    WorkspaceNavigationBreadcrumbDTO,
    WorkspaceNavigationNodeDTO,
    WorkspaceNavigationNodeUpdateRequest,
    WorkspaceNavigationPlacementRequest,
    WorkspaceNavigationReorderRequest,
    WorkspaceNavigationTreeDTO,
)

logger = logging.getLogger(__name__)
WORKSPACE_NAVIGATION_VERSION: Annotated[int, "backyard.version:gateway.workspace-navigation"] = 2


class WorkspaceNavigationStore:
    def __init__(self, *, storage_path: Path) -> None:
        self._storage_path = storage_path

    def list_tree(self, targets: tuple[WorkspaceTarget, ...]) -> WorkspaceNavigationTreeDTO:
        nodes = self.read_nodes()
        changed = self._synchronize_workspace_refs(nodes, targets)
        self.validate_nodes(nodes, {target.key for target in targets})
        ordered = self._ordered(nodes)
        serialized_nodes = [node.model_dump(mode="json") for node in ordered]
        if changed:
            self._save(serialized_nodes)
        return WorkspaceNavigationTreeDTO(
            revision=self._revision(serialized_nodes),
            nodes=ordered,
        )

    def require_folder(self, node_id: str) -> None:
        self._require_folder(self.read_nodes(), node_id)

    def place_created_workspace(
        self, workspace_key: WorkspaceKey, parent_node_id: str, targets: tuple[WorkspaceTarget, ...],
    ) -> None:
        nodes = self.read_nodes()
        self._require_folder(nodes, parent_node_id)
        self._synchronize_workspace_refs(nodes, targets)
        node = next((
            item for item in nodes if item.workspace is not None
            and (item.workspace.gateway_id, item.workspace.workspace_id) == workspace_key
        ), None)
        if node is None:
            raise KeyError(f"新工作区未在入口 Gateway 登记: {workspace_key}")
        node.position = max(
            (item.position for item in nodes if item.parent_node_id == parent_node_id and item is not node), default=-1,
        ) + 1
        node.parent_node_id = parent_node_id
        self._persist(nodes, targets)

    def _require_folder(self, nodes: list[WorkspaceNavigationNodeDTO], node_id: str) -> None:
        if self._require_node(nodes, node_id).kind != "workspace_folder":
            raise ValueError(f"工作区导航父节点必须是文件夹: {node_id}")

    def create_folder(
        self,
        payload: WorkspaceFolderCreateRequest,
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationTreeDTO:
        nodes = self.list_tree(targets).nodes
        if payload.parent_node_id is not None:
            parent = self._require_node(nodes, payload.parent_node_id)
            if parent.kind != "workspace_folder":
                raise ValueError("工作区文件夹只能挂在另一个工作区文件夹下")
        siblings = [node for node in nodes if node.parent_node_id == payload.parent_node_id]
        # 兄弟节点的位置来自删除/放置后的实际取值，可能带空洞；按最大位置递增才能把
        # 新文件夹追加到末尾，用 len(siblings) 会与既有节点撞位并插进中间。
        position = payload.position if payload.position is not None else max(
            (node.position for node in siblings), default=-1
        ) + 1
        folder = WorkspaceNavigationNodeDTO(
            node_id=create_prefixed_id("gwn"),
            kind="workspace_folder",
            name=payload.name,
            parent_node_id=payload.parent_node_id,
            position=position,
        )
        self._require_folder_name_available(nodes, folder)
        nodes.append(folder)
        return self._persist(nodes, targets)

    def update_node(
        self,
        node_id: str,
        payload: WorkspaceNavigationNodeUpdateRequest,
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationTreeDTO:
        nodes = self.list_tree(targets).nodes
        node = self._require_node(nodes, node_id)
        previous_location = (node.parent_node_id, node.name)
        values = payload.model_dump(exclude_unset=True)
        if "parent_node_id" in values:
            parent_id = values["parent_node_id"]
            if parent_id == node_id:
                raise ValueError("导航节点不能成为自己的父节点")
            if parent_id is not None:
                parent = self._require_node(nodes, parent_id)
                if parent.kind != "workspace_folder":
                    raise ValueError("导航节点只能挂在工作区文件夹下")
            node.parent_node_id = parent_id
        if "name" in values:
            if node.kind == "workspace_ref":
                raise ValueError("工作区引用名称由 Gateway 工作区注册表管理")
            if payload.name is None:
                raise ValueError("工作区文件夹名称不能为空")
            node.name = payload.name
        if node.kind == "workspace_folder" and (node.parent_node_id, node.name) != previous_location:
            self._require_folder_name_available(nodes, node)
        if "position" in values:
            node.position = values["position"]
        return self._persist(nodes, targets)

    def reorder(
        self,
        payload: WorkspaceNavigationReorderRequest,
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationTreeDTO:
        nodes = self.list_tree(targets).nodes
        siblings = [node for node in nodes if node.parent_node_id == payload.parent_node_id]
        sibling_ids = {node.node_id for node in siblings}
        if len(payload.node_ids) != len(set(payload.node_ids)):
            raise ValueError("工作区导航排序包含重复节点 ID")
        if set(payload.node_ids) != sibling_ids:
            raise ValueError("工作区导航排序必须包含父节点下的全部直接子节点")
        position_by_id = {
            node_id: position for position, node_id in enumerate(payload.node_ids)
        }
        for node in siblings:
            node.position = position_by_id[node.node_id]
        return self._persist(nodes, targets)

    def place(
        self,
        payload: WorkspaceNavigationPlacementRequest,
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationTreeDTO:
        nodes = self.list_tree(targets).nodes
        node = self._require_node(nodes, payload.node_id)
        previous_parent_node_id = node.parent_node_id
        if payload.parent_node_id is not None:
            parent = self._require_node(nodes, payload.parent_node_id)
            if parent.kind != "workspace_folder":
                raise ValueError("导航节点只能挂在工作区文件夹下")

        node.parent_node_id = payload.parent_node_id
        self.validate_nodes(nodes, {target.key for target in targets})
        if node.kind == "workspace_folder" and node.parent_node_id != previous_parent_node_id:
            self._require_folder_name_available(nodes, node)

        siblings = self._siblings_in_position_order(
            nodes,
            payload.parent_node_id,
            excluding_node_id=node.node_id,
        )
        if payload.mode == "last":
            insertion_index = len(siblings)
        else:
            target = self._require_node(nodes, payload.target_node_id or "")
            if target.parent_node_id != payload.parent_node_id:
                raise ValueError(
                    "排序目标不在目标父节点下: "
                    f"target={target.node_id}, parent={payload.parent_node_id}"
                )
            target_index = next(
                index
                for index, sibling in enumerate(siblings)
                if sibling.node_id == target.node_id
            )
            insertion_index = target_index + (1 if payload.mode == "after" else 0)
        siblings.insert(insertion_index, node)
        self._renumber(siblings)

        if previous_parent_node_id != payload.parent_node_id:
            self._renumber(
                self._siblings_in_position_order(nodes, previous_parent_node_id)
            )
        return self._persist(nodes, targets)

    def delete_folder(
        self,
        node_id: str,
        targets: tuple[WorkspaceTarget, ...],
        *,
        recursive: bool = False,
    ) -> WorkspaceNavigationTreeDTO:
        nodes = self.list_tree(targets).nodes
        node = self._require_node(nodes, node_id)
        if node.kind != "workspace_folder":
            raise ValueError("只能删除工作区文件夹")
        if not recursive:
            children = [item.node_id for item in nodes if item.parent_node_id == node_id]
            if children:
                raise ValueError(
                    f"工作区文件夹非空，不能删除: node_id={node_id}, children={children}"
                )
            return self._persist(
                [item for item in nodes if item.node_id != node_id],
                targets,
            )

        children_by_parent: dict[str | None, list[WorkspaceNavigationNodeDTO]] = {}
        for item in nodes:
            children_by_parent.setdefault(item.parent_node_id, []).append(item)
        folder_ids = {node_id}
        pending = [node_id]
        while pending:
            parent_id = pending.pop()
            for child in children_by_parent.get(parent_id, ()):
                if child.kind == "workspace_folder" and child.node_id not in folder_ids:
                    folder_ids.add(child.node_id)
                    pending.append(child.node_id)
        promoted_refs = sorted(
            (
                item
                for item in nodes
                if item.kind == "workspace_ref" and item.parent_node_id in folder_ids
            ),
            key=lambda item: (item.parent_node_id or "", item.position, item.node_id),
        )
        promoted_ref_ids = {item.node_id for item in promoted_refs}
        remaining = [item for item in nodes if item.node_id not in folder_ids]
        next_position = max(
            (
                item.position
                for item in remaining
                if item.parent_node_id == node.parent_node_id
                and item.node_id not in promoted_ref_ids
            ),
            default=-1,
        ) + 1
        for workspace_ref in promoted_refs:
            workspace_ref.parent_node_id = node.parent_node_id
            workspace_ref.position = next_position
            next_position += 1
        return self._persist(remaining, targets)

    def breadcrumb(
        self,
        node_id: str,
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationBreadcrumbDTO:
        tree = self.list_tree(targets)
        nodes_by_id = {node.node_id: node for node in tree.nodes}
        node = nodes_by_id.get(node_id)
        if node is None:
            raise KeyError(f"Gateway 导航节点不存在: {node_id}")
        items: list[WorkspaceNavigationNodeDTO] = []
        visited: set[str] = set()
        while node is not None:
            if node.node_id in visited:
                raise RuntimeError(f"Gateway 工作区导航包含循环关系: {node.node_id}")
            visited.add(node.node_id)
            items.append(node)
            node = (
                nodes_by_id.get(node.parent_node_id)
                if node.parent_node_id is not None
                else None
            )
        items.reverse()
        return WorkspaceNavigationBreadcrumbDTO(revision=tree.revision, items=items)

    def _persist(
        self,
        nodes: list[WorkspaceNavigationNodeDTO],
        targets: tuple[WorkspaceTarget, ...],
    ) -> WorkspaceNavigationTreeDTO:
        valid_workspace_ids = {target.key for target in targets}
        self.validate_nodes(nodes, valid_workspace_ids)
        ordered = self._ordered(nodes)
        serialized_nodes = [node.model_dump(mode="json") for node in ordered]
        self._save(serialized_nodes)
        return WorkspaceNavigationTreeDTO(
            revision=self._revision(serialized_nodes),
            nodes=ordered,
        )

    def read_nodes(self) -> list[WorkspaceNavigationNodeDTO]:
        """只读原节点；维护预检不能调用会同步并保存引用的 list_tree。"""
        try:
            payload = json.loads(self._storage_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except OSError as error:
            raise self._io_error("read", error) from error
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            logger.exception("Gateway 工作区导航解码失败: path=%s", self._storage_path)
            position = (
                f"line={error.lineno}, column={error.colno}"
                if isinstance(error, json.JSONDecodeError)
                else f"encoding={error.encoding}, start={error.start}, end={error.end}"
            )
            raise ValueError(
                "Gateway 工作区导航解码失败: artifact=workspace_navigation, "
                f"error_type={type(error).__name__}, {position}"
            ) from error
        if not isinstance(payload, dict):
            raise RuntimeError("Gateway 工作区导航必须是 JSON 对象: artifact=workspace_navigation")  # noqa: TRY004 -- 保留原存储错误类别。
        version = payload.get("schema_version")
        if type(version) is not int or version != WORKSPACE_NAVIGATION_VERSION:
            raise ValueError(
                f"Gateway 工作区导航需要显式工作区身份迁移到 schema_version {WORKSPACE_NAVIGATION_VERSION}: "
                "artifact=workspace_navigation"
            )
        raw_nodes = payload.get("nodes", [])
        if not isinstance(raw_nodes, list):
            raise RuntimeError("Gateway 工作区导航 nodes 必须是数组: artifact=workspace_navigation")  # noqa: TRY004 -- 保留原存储错误类别。
        try:
            return [WorkspaceNavigationNodeDTO.model_validate(item) for item in raw_nodes]
        except ValidationError as error:
            logger.exception("Gateway 工作区导航节点校验失败: path=%s", self._storage_path)
            rules = sorted({item["type"] for item in error.errors()})
            raise ValueError(
                "Gateway 工作区导航节点校验失败: artifact=workspace_navigation, "
                f"error_count={error.error_count()}, rules={','.join(rules)}"
            ) from error

    def _save(self, serialized_nodes: list[dict[str, object]]) -> None:
        try:
            atomic_write_json(
                self._storage_path,
                {"schema_version": WORKSPACE_NAVIGATION_VERSION, "nodes": serialized_nodes},
            )
        except OSError as error:
            raise self._io_error("write", error) from error

    def _io_error(self, operation: str, error: OSError) -> OSError:
        message = (
            "Gateway 工作区导航存储失败: artifact=workspace_navigation, "
            f"operation={operation}, error_type={type(error).__name__}, errno={error.errno}"
        )
        if (winerror := getattr(error, "winerror", None)) is not None:
            message += f", winerror={winerror}"
        logger.exception("%s, path=%s", message, self._storage_path)
        return type(error)(error.errno, message)

    @staticmethod
    def _synchronize_workspace_refs(
        nodes: list[WorkspaceNavigationNodeDTO],
        targets: tuple[WorkspaceTarget, ...],
    ) -> bool:
        changed = False
        targets_by_id = {target.key: target for target in targets}
        retained_nodes: list[WorkspaceNavigationNodeDTO] = []
        for node in nodes:
            if node.kind == "workspace_ref":
                target = targets_by_id.get((node.workspace.gateway_id, node.workspace.workspace_id)) if node.workspace is not None else None
                if target is None:
                    changed = True
                    continue
                if node.name != target.name:
                    node.name = target.name
                    changed = True
            retained_nodes.append(node)
        nodes[:] = retained_nodes
        existing_workspace_ids = {
            (node.workspace.gateway_id, node.workspace.workspace_id) for node in nodes if node.workspace is not None
        }
        next_position = max(
            (node.position for node in nodes if node.parent_node_id is None),
            default=-1,
        ) + 1
        for target in targets:
            if target.key in existing_workspace_ids:
                continue
            nodes.append(
                WorkspaceNavigationNodeDTO(
                    node_id=create_prefixed_id("gwn"),
                    kind="workspace_ref",
                    name=target.name,
                    workspace=GatewaySearchWorkspaceOwnerDTO(gateway_id=target.gateway_id, workspace_id=target.workspace_id),
                    position=next_position,
                )
            )
            next_position += 1
            changed = True
        return changed

    @classmethod
    def validate_nodes(
        cls,
        nodes: list[WorkspaceNavigationNodeDTO],
        valid_workspace_ids: set[WorkspaceKey],
    ) -> None:
        nodes_by_id: dict[str, WorkspaceNavigationNodeDTO] = {}
        workspace_refs: set[WorkspaceKey] = set()
        for node in nodes:
            if node.node_id in nodes_by_id:
                logger.error("Gateway 导航节点 ID 重复: node=%r", node)
                raise ValueError("Gateway 导航节点 ID 重复")
            nodes_by_id[node.node_id] = node
            if node.kind == "workspace_ref":
                assert node.workspace is not None
                workspace_key = (node.workspace.gateway_id, node.workspace.workspace_id)
                if workspace_key not in valid_workspace_ids:
                    logger.error("Gateway 导航引用未知工作区: node=%r", node)
                    raise ValueError("Gateway 导航引用未知工作区")
                if workspace_key in workspace_refs:
                    logger.error("Gateway 工作区存在重复规范引用: node=%r", node)
                    raise ValueError("Gateway 工作区存在重复规范引用")
                workspace_refs.add(workspace_key)
        validated_acyclic_node_ids: set[str] = set()
        for node in nodes:
            if node.parent_node_id is not None:
                parent = nodes_by_id.get(node.parent_node_id)
                if parent is None:
                    logger.error("Gateway 导航父节点不存在: node=%r", node)
                    raise ValueError("Gateway 导航父节点不存在")
                if parent.kind != "workspace_folder":
                    logger.error("Gateway 导航父节点不是工作区文件夹: node=%r, parent=%r", node, parent)
                    raise ValueError("Gateway 导航父节点不是工作区文件夹")
            ancestor_id = node.parent_node_id
            current_chain_node_ids = {node.node_id}
            while ancestor_id is not None:
                if ancestor_id in current_chain_node_ids:
                    logger.error("Gateway 工作区导航包含循环关系: node=%r", node)
                    raise ValueError("Gateway 工作区导航包含循环关系")
                if ancestor_id in validated_acyclic_node_ids:
                    break
                current_chain_node_ids.add(ancestor_id)
                ancestor = nodes_by_id.get(ancestor_id)
                if ancestor is None:
                    break
                ancestor_id = ancestor.parent_node_id
            validated_acyclic_node_ids.update(current_chain_node_ids)

    @staticmethod
    def _require_folder_name_available(
        nodes: list[WorkspaceNavigationNodeDTO], folder: WorkspaceNavigationNodeDTO,
    ) -> None:
        # 仅校验写入目标，让既有同名文件夹仍可读取、改名或移走。
        if any(
            node.kind == "workspace_folder"
            and node.node_id != folder.node_id
            and node.parent_node_id == folder.parent_node_id
            and node.name == folder.name
            for node in nodes
        ):
            raise ValueError(f"同一目录下已有同名工作区文件夹: {folder.name}")

    @staticmethod
    def _ordered(
        nodes: list[WorkspaceNavigationNodeDTO],
    ) -> list[WorkspaceNavigationNodeDTO]:
        return sorted(nodes, key=lambda node: (node.parent_node_id or "", node.position, node.node_id))

    @staticmethod
    def _siblings_in_position_order(
        nodes: list[WorkspaceNavigationNodeDTO],
        parent_node_id: str | None,
        *,
        excluding_node_id: str | None = None,
    ) -> list[WorkspaceNavigationNodeDTO]:
        return sorted(
            (
                node
                for node in nodes
                if node.parent_node_id == parent_node_id
                and node.node_id != excluding_node_id
            ),
            key=lambda node: (node.position, node.node_id),
        )

    @staticmethod
    def _renumber(nodes: list[WorkspaceNavigationNodeDTO]) -> None:
        for position, node in enumerate(nodes):
            node.position = position

    @staticmethod
    def _revision(serialized_nodes: list[dict[str, object]]) -> str:
        encoded = json.dumps(
            serialized_nodes,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _require_node(
        nodes: list[WorkspaceNavigationNodeDTO],
        node_id: str,
    ) -> WorkspaceNavigationNodeDTO:
        node = next((item for item in nodes if item.node_id == node_id), None)
        if node is None:
            raise KeyError(f"Gateway 导航节点不存在: {node_id}")
        return node
