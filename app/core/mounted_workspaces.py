"""Backend 进程内的工作区挂载注册表。"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import ClassVar

from app.core.workspace_identity import (
    bind_workspace_id,
    check_workspace_mount_access,
    read_workspace_id,
    validate_workspace_id,
)


@dataclass(frozen=True, slots=True)
class MountedWorkspace:
    workspace_id: str
    workspace_root: Path
    config_candidate_ref: str | None = None
    config_generation: str | None = None
    config_fencing_token: str | None = None
    plugin_creation: dict[str, object] | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        values = (self.config_candidate_ref, self.config_generation, self.config_fencing_token)
        if any(value is not None for value in values) and not all(
            isinstance(value, str) and value.strip() for value in values
        ):
            raise ValueError("mount 配置启动必须同时提供 candidate_ref、generation 和 fencing token")

    def to_payload(self) -> dict[str, object]:
        payload = {**asdict(self), "workspace_root": str(self.workspace_root)}
        if self.plugin_creation is None:
            payload.pop("plugin_creation")
        return payload

    def manifest_payload(self) -> dict[str, object]:
        # candidate 由每工作区配置 owner 独占；组身份只验证 UUID 与根目录。
        return {
            "workspace_id": self.workspace_id, "workspace_root": str(self.workspace_root),
        }


def mounted_workspace_manifest_digest(mounts: tuple[MountedWorkspace, ...]) -> str:
    payload = sorted((mount.manifest_payload() for mount in mounts), key=lambda item: str(item["workspace_id"]))
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class MountedWorkspaceRegistry:
    """按 UUID 寻址；变更由原 Backend 生命周期串行提交。"""

    ENVIRONMENT_VARIABLE: ClassVar[str] = "BACKYARD_MOUNTED_WORKSPACES"

    def __init__(self, mounts: list[MountedWorkspace]) -> None:
        if not isinstance(mounts, list) or not mounts:
            raise ValueError("已挂载工作区集合必须是非空数组")

        self._by_id: dict[str, MountedWorkspace] = {}
        self._roots: dict[Path, str] = {}
        for mount in mounts:
            self.add(self.normalize(mount))
        for mount in self.mounts:
            bind_workspace_id(mount.workspace_root, mount.workspace_id)

    @staticmethod
    def normalize(mount: MountedWorkspace, *, require_identity: bool = False) -> MountedWorkspace:
        if not isinstance(mount, MountedWorkspace):
            raise TypeError(f"mount 必须是 MountedWorkspace: {mount!r}")
        workspace_id = validate_workspace_id(mount.workspace_id)
        workspace_root = mount.workspace_root.expanduser().resolve(strict=True)
        check_workspace_mount_access(workspace_root)
        if require_identity and read_workspace_id(workspace_root) != workspace_id:
            raise ValueError(f"工作区根与登记身份不匹配: {workspace_id}")
        return MountedWorkspace(
            workspace_id, workspace_root,
            mount.config_candidate_ref, mount.config_generation, mount.config_fencing_token,
            mount.plugin_creation,
        )

    def add(self, mount: MountedWorkspace) -> None:
        if mount.workspace_id in self._by_id:
            raise ValueError(f"挂载集合包含重复 workspace_id: {mount.workspace_id}")
        if mount.workspace_root in self._roots:
            raise ValueError(f"挂载集合包含重复工作区根: {mount.workspace_root}")
        self._by_id[mount.workspace_id] = mount
        self._roots[mount.workspace_root] = mount.workspace_id
        self._manifest_digest = None

    def remove(self, workspace_id: str) -> None:
        mount = self._by_id.pop(workspace_id)
        del self._roots[mount.workspace_root]
        self._manifest_digest = None

    @classmethod
    def from_environment(cls) -> MountedWorkspaceRegistry:
        raw_value = os.environ.get(cls.ENVIRONMENT_VARIABLE)
        if raw_value is None or not raw_value.strip():
            raise RuntimeError(
                f"Backend 启动必须显式提供 {cls.ENVIRONMENT_VARIABLE}"
            )
        try:
            payload = json.loads(raw_value)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"{cls.ENVIRONMENT_VARIABLE} 必须是 JSON 数组: {error}"
            ) from error
        return cls.from_payload(payload)

    @classmethod
    def from_payload(cls, payload: object) -> MountedWorkspaceRegistry:
        if not isinstance(payload, list) or not payload:
            raise ValueError(
                f"{cls.ENVIRONMENT_VARIABLE} 必须是非空 JSON 数组"
            )

        mounts: list[MountedWorkspace] = []
        for index, item in enumerate(payload):
            if not isinstance(item, dict) or set(item) - {"plugin_creation"} != {
                "workspace_id",
                "workspace_root",
                "config_candidate_ref", "config_generation", "config_fencing_token",
            }:
                raise ValueError(
                    f"{cls.ENVIRONMENT_VARIABLE}[{index}] 必须是完整的 mount 启动合同"
                )
            workspace_id = item["workspace_id"]
            workspace_root = item["workspace_root"]
            plugin_creation = item.get("plugin_creation")
            if not isinstance(workspace_id, str) or not isinstance(
                workspace_root, str
            ):
                raise TypeError(
                    f"{cls.ENVIRONMENT_VARIABLE}[{index}] 的 workspace_id 和 "
                    "workspace_root 必须是字符串"
                )
            if not Path(workspace_root).is_absolute():
                raise ValueError(
                    f"{cls.ENVIRONMENT_VARIABLE}[{index}].workspace_root 必须是绝对路径"
                )
            if plugin_creation is not None and not isinstance(plugin_creation, dict):
                raise TypeError(f"{cls.ENVIRONMENT_VARIABLE}[{index}].plugin_creation 必须是对象")
            mounts.append(MountedWorkspace(
                workspace_id, Path(workspace_root),
                item["config_candidate_ref"], item["config_generation"], item["config_fencing_token"],
                plugin_creation,
            ))
        return cls(mounts)

    @property
    def manifest_digest(self) -> str:
        if self._manifest_digest is None:
            self._manifest_digest = mounted_workspace_manifest_digest(self.mounts)
        return self._manifest_digest

    @property
    def workspace_ids(self) -> tuple[str, ...]:
        return tuple(self._by_id)

    @property
    def mounts(self) -> tuple[MountedWorkspace, ...]:
        return tuple(self._by_id.values())

    def resolve(self, workspace_id: str) -> MountedWorkspace:
        canonical_id = validate_workspace_id(workspace_id)
        try:
            return self._by_id[canonical_id]
        except KeyError as error:
            raise KeyError(f"未挂载的工作区 UUID: {canonical_id}") from error


__all__ = ["MountedWorkspace", "MountedWorkspaceRegistry"]
