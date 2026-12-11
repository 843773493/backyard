from __future__ import annotations

import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from app.core.atomic_fs import native_io_path
from app.core.session_control_primitives import CONTROL_DATABASE_NAME
from app.core.session_control_store import SessionControlStore
from app.schemas.internal_v2.node_debug import (
    NodeDebugConfigurationDTO,
    NodeDebugLaunchClaimDTO,
    NodeDebugPersistedLaunchClaimDTO,
    NodeDebugPersistedWorkspaceLaunchClaimDTO,
    NodeDebugRunClaim,
    NodeDebugSessionManifestDTO,
    NodeDebugWorkspaceLaunchClaimDTO,
)
from app.services.infrastructure.node_debug.session.thread_owner import (
    NodeDebugOwner,
    NodeDebugRunOwner,
    SessionNodePathResolver,
    resolve_debug_thread_node,
    resolve_node_debug_owner,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class NodeDebugSessionStore:
    """保存工作区配置、运行启动登记和 Thread 审计。

    Thread 写路径（manifest/启动登记）只接受权威折叠后的 owner 形态：``(P, child)``
    这类别名必须由服务入口先折叠为 ``(child, main)``，否则拒绝写入，避免两个 key
    共写同一 ``debug/node/`` 目录。
    """

    MANIFEST_FILE_NAME = "manifest.json"
    CONFIGURATIONS_DIRECTORY_NAME = "configurations"
    LAUNCH_CLAIM_FILE_NAME = "launch-claim.json"

    def __init__(
        self, path_resolver: SessionNodePathResolver, *, workspace_debug_directory: Path | None = None,
    ) -> None:
        self._path_resolver = path_resolver
        self._workspace_debug_directory = workspace_debug_directory

    @property
    def path_resolver(self) -> SessionNodePathResolver:
        """暴露受检目录索引解析器，供服务层入口统一归一 owner（含别名折叠）。"""
        return self._path_resolver

    def session_thread_owners(self, session_id: str) -> tuple[NodeDebugOwner, ...]:
        """删除前从权威 catalog 一次读取并核对全部 owner，不扫描线程目录。"""
        resolver = self._path_resolver
        session_node = resolver.resolve_session_node(session_id)
        main_thread_id = resolver.main_thread_id(session_id)
        control_path = session_node / CONTROL_DATABASE_NAME
        if not control_path.is_file() or control_path.is_symlink():
            raise RuntimeError(
                "删除 Session 前 session control catalog 缺失或不是普通文件，"
                "无法核实全部 thread owners: "
                f"session_id={session_id}, main_thread_id={main_thread_id}, "
                "artifact=session-control"
            )
        control = SessionControlStore(control_path, read_only=True)
        try:
            child_thread_ids = tuple(row.thread_id for row in control.list_child_thread_rows())
        finally:
            control.close()
        thread_ids = (main_thread_id, *child_thread_ids)
        if len(set(thread_ids)) != len(thread_ids):
            raise RuntimeError(
                "删除 Session 前 thread catalog 出现重复 owner，阻断物理隔离: "
                f"session_id={session_id}, thread_ids={thread_ids!r}"
            )
        return tuple(
            resolve_node_debug_owner(resolver, session_id=session_id, thread_id=thread_id).key
            for thread_id in thread_ids
        )

    def read_manifest(
        self, session_id: str, thread_id: str
    ) -> NodeDebugSessionManifestDTO | None:
        reference = f"session_id={session_id}, thread_id={thread_id}, artifact=manifest"
        payload = self._read_payload(self._manifest_path(session_id, thread_id), reference)
        if payload is None:
            return None
        manifest = self._read_model_bytes(payload, NodeDebugSessionManifestDTO, reference)
        if manifest.session_id != session_id or manifest.thread_id != thread_id:
            raise RuntimeError(
                "源码调试 manifest 的 SessionThread 不匹配: "
                f"expected=({session_id}, {thread_id}), "
                "reason=owner_mismatch"
            )
        return manifest

    def write_manifest(self, manifest: NodeDebugSessionManifestDTO) -> None:
        self._assert_canonical_owner(manifest.session_id, manifest.thread_id)
        self._atomic_write(
            self._manifest_path(manifest.session_id, manifest.thread_id),
            manifest.model_copy(update={"updated_at": datetime.now(UTC)}),
            f"session_id={manifest.session_id}, thread_id={manifest.thread_id}, artifact=manifest",
        )

    def read_launch_claim(
        self, session_id: str, thread_id: str
    ) -> NodeDebugLaunchClaimDTO | None:
        reference = f"session_id={session_id}, thread_id={thread_id}, artifact=launch_claim"
        payload = self._read_payload(self._launch_claim_path(session_id, thread_id), reference)
        if payload is None:
            return None
        # 读取形态忽略未知字段：claim 跨版本存活，字段增删不能把删除排空卡死；
        # 再收敛回严格模型，调用方拿到的仍是发布契约里的 claim 形态。
        claim = NodeDebugLaunchClaimDTO.model_validate(
            self._read_model_bytes(payload, NodeDebugPersistedLaunchClaimDTO, reference).model_dump()
        )
        if claim.session_id != session_id or claim.thread_id != thread_id:
            raise RuntimeError(
                "调试启动登记的 SessionThread 不匹配: "
                f"expected=({session_id}, {thread_id}), "
                "reason=owner_mismatch"
            )
        return claim

    def _workspace_claim_path(self, configuration_id: str) -> Path:
        if self._workspace_debug_directory is None:
            raise RuntimeError("调试存储未配置 Workspace 目录")
        if re.fullmatch(r"dbgcfg_[0-9a-f]{32}", configuration_id) is None:
            raise ValueError("Workspace 调试方案 ID 无效")
        return self._workspace_debug_directory / "launch-claims" / f"{configuration_id}.json"

    def read_run_claim(self, owner: NodeDebugRunOwner) -> NodeDebugRunClaim | None:
        session_id, key = owner
        if session_id is not None:
            return self.read_launch_claim(session_id, key)
        reference = f"workspace configuration_id={key}, artifact=launch_claim"
        raw = self._read_payload(self._workspace_claim_path(key), reference)
        if raw is None:
            return None
        claim = NodeDebugWorkspaceLaunchClaimDTO.model_validate(
            self._read_model_bytes(raw, NodeDebugPersistedWorkspaceLaunchClaimDTO, reference).model_dump()
        )
        if claim.configuration_id != key:
            raise RuntimeError(f"Workspace 调试启动登记的方案身份不匹配: {reference}")
        return claim

    def write_launch_claim(self, claim: NodeDebugRunClaim) -> None:
        if isinstance(claim, NodeDebugWorkspaceLaunchClaimDTO):
            self._atomic_write(
                self._workspace_claim_path(claim.configuration_id),
                claim.model_copy(update={"updated_at": datetime.now(UTC)}),
                f"workspace configuration_id={claim.configuration_id}, artifact=launch_claim",
            )
            return
        self._assert_canonical_owner(claim.session_id, claim.thread_id)
        self._atomic_write(
            self._launch_claim_path(claim.session_id, claim.thread_id),
            claim.model_copy(update={"updated_at": datetime.now(UTC)}),
            f"session_id={claim.session_id}, thread_id={claim.thread_id}, artifact=launch_claim",
        )

    def list_configurations(self) -> list[NodeDebugConfigurationDTO]:
        directory = native_io_path(self._configurations_directory())
        list_reference = "workspace artifact=configurations"
        try:
            try:
                mode = directory.lstat().st_mode
            except FileNotFoundError:
                return []
            if stat.S_ISLNK(mode):
                raise RuntimeError(f"调试方案目录不允许符号链接: {list_reference}")
            configuration_paths = sorted(
                path for path in directory.iterdir() if path.suffix == ".json"
            )
        except OSError as error:
            raise type(error)(
                error.errno,
                f"调试存储 list 失败: {list_reference}, error={type(error).__name__}, errno={error.errno}",
            ) from error
        configurations: list[NodeDebugConfigurationDTO] = []
        for configuration_path in configuration_paths:
            configuration_reference = "workspace artifact=configuration"
            if re.fullmatch(r"dbgcfg_[0-9a-f]{32}", configuration_path.stem):
                configuration_reference += f" configuration_id={configuration_path.stem}"
            payload = self._read_payload(
                configuration_path,
                configuration_reference,
            )
            if payload is None:
                raise RuntimeError(f"调试方案枚举后文件缺失: {configuration_reference}")
            configuration = self._read_model_bytes(
                payload,
                NodeDebugConfigurationDTO,
                configuration_reference,
            )
            expected_name = f"{configuration.configuration_id}.json"
            if configuration_path.name != expected_name:
                raise RuntimeError(
                    "调试方案文件名必须等于 configuration_id: "
                    f"{configuration_reference}, expected={expected_name}"
                )
            configurations.append(configuration)
        return configurations

    def write_configuration(self, configuration: NodeDebugConfigurationDTO) -> None:
        self._atomic_write(
            self._configuration_path(configuration.configuration_id),
            configuration,
            f"workspace configuration_id={configuration.configuration_id}",
        )

    def delete_configuration(self, configuration_id: str) -> None:
        path = native_io_path(self._configuration_path(configuration_id))
        try:
            path.unlink()
        except OSError as error:
            raise type(error)(
                error.errno,
                f"调试存储 delete 失败: workspace configuration_id={configuration_id}, "
                f"error={type(error).__name__}, errno={error.errno}",
            ) from error

    def _assert_canonical_owner(self, session_id: str, thread_id: str) -> None:
        """写路径只接受权威折叠后的 owner，拒绝绕过服务入口的别名写入。"""
        canonical = resolve_node_debug_owner(
            self._path_resolver,
            session_id=session_id,
            thread_id=thread_id,
        )
        if canonical.key != (session_id, thread_id):
            raise ValueError(
                "调试存储 owner 必须是权威折叠形态，拒绝别名写入: "
                f"given=({session_id}, {thread_id}), "
                f"canonical=({canonical.session_id}, {canonical.thread_id})"
            )

    def _debug_directory(self, session_id: str, thread_id: str) -> Path:
        """定位 ``<thread_node>/debug/node/``；thread 节点一律由目录索引解析。"""
        if not thread_id:
            raise ValueError("Node 调试持久化必须显式提供非空 thread_id")
        return (
            resolve_debug_thread_node(
                self._path_resolver,
                session_id=session_id,
                thread_id=thread_id,
            )
            / "debug"
            / "node"
        )

    def _manifest_path(self, session_id: str, thread_id: str) -> Path:
        return self._debug_directory(session_id, thread_id) / self.MANIFEST_FILE_NAME

    def _launch_claim_path(self, session_id: str, thread_id: str) -> Path:
        return (
            self._debug_directory(session_id, thread_id)
            / self.LAUNCH_CLAIM_FILE_NAME
        )

    def _configurations_directory(self) -> Path:
        if self._workspace_debug_directory is None:
            raise ValueError("Node 调试配置缺少工作区存储目录")
        return self._workspace_debug_directory / self.CONFIGURATIONS_DIRECTORY_NAME

    def _configuration_path(self, configuration_id: str) -> Path:
        if re.fullmatch(r"dbgcfg_[0-9a-f]{32}", configuration_id) is None:
            raise ValueError("非法调试方案 ID，格式必须为 dbgcfg_[0-9a-f]{32}")
        return self._configurations_directory() / f"{configuration_id}.json"

    @staticmethod
    def _read_payload(path: Path, reference: str) -> bytes | None:
        """所有调试读取共用文件边界；原生位置只留在异常链中。"""
        try:
            path = native_io_path(path)
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                return None
            if stat.S_ISLNK(mode):
                raise RuntimeError(f"调试存储必须是普通文件，不允许符号链接: {reference}")
            if not stat.S_ISREG(mode):
                raise RuntimeError(f"调试存储必须是普通文件: {reference}")
            return path.read_bytes()
        except OSError as error:
            raise type(error)(
                error.errno,
                f"调试存储 read 失败: {reference}, error={type(error).__name__}, errno={error.errno}"
            ) from error

    @staticmethod
    def _read_model_bytes(
        payload: bytes, model_type: type[ModelT], reference: str
    ) -> ModelT:
        try:
            return model_type.model_validate_json(payload)
        except ValidationError as error:
            # Pydantic 原文包含输入值和任意扩展字段，不能进入普通错误回执。
            failures = [
                {
                    "field": (
                        failure["loc"][0]
                        if failure["loc"] and failure["loc"][0] in model_type.model_fields
                        else "<record>"
                    ),
                    "type": failure["type"],
                }
                for failure in error.errors(include_input=False, include_context=False, include_url=False)
            ]
            raise RuntimeError(f"会话源码调试数据损坏: {reference}, failures={failures}") from error

    @staticmethod
    def _atomic_write(path: Path, model: BaseModel, reference: str) -> None:
        try:
            path = native_io_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            temporary.write_text(model.model_dump_json(indent=2), encoding="utf-8")
            os.replace(temporary, path)
        except OSError as error:
            raise type(error)(
                error.errno,
                f"调试存储 write 失败: {reference}, error={type(error).__name__}, errno={error.errno}",
            ) from error


__all__ = ["NodeDebugSessionStore", "SessionNodePathResolver"]
