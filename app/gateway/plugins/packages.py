"""Gateway 安装域中的不可变自有插件包。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import uuid4

import commentjson
import portalocker
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.core.distribution_identity import (
    bundled_plugin_source,
    optional_plugin_archives,
)
from app.core.filesystem import fsync_directory
from app.gateway.plugins.dependencies import (
    compatible_package_target,
    validate_gateway_runtime_target,
    validate_prebuilt_dependencies,
)
from app.gateway.plugins.extension_points import (
    PluginAdmissionError,
    validate_plugin_admission,
)
from app.gateway.plugins.theme_assets import validate_theme_assets
from app.gateway.theme.assets import (
    MAX_UI_ASSET_BYTES,
    SUPPORTED_EXTENSIONS,
    validate_ui_image,
)
from app.schemas.gateway.plugin_installation import (
    RuntimePluginArtifact,
    RuntimePluginCatalog,
)
from app.schemas.gateway.service_plugin import (
    PluginPackageManifest,
    PluginPresentationImageRequest,
    ServicePluginManifest,
)
from configs.plugin_versions import TEAM_PLUGIN_PACKAGE

_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_EXPANDED_BYTES = 512 * 1024 * 1024
_MAX_FILES = 20_000
_NATIVE_SIGNATURES = {
    "linux": (b"\x7fELF",),
    "windows": (b"MZ",),
    "macos": (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"),
}
_PACKAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]{0,127}$")
_WINDOWS_RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"})
_WINDOWS_NUMBERED_DEVICE = re.compile(r"^(?:COM|LPT)(?:[1-9]|[¹²³])$", re.IGNORECASE)
_NO_EXPECTED_TARGET = object()


@dataclass(frozen=True, slots=True)
class InstalledPluginPackage:
    manifest: PluginPackageManifest
    digest: str
    root: Path
    bundled_at_ns: int | None = None

    def model_dump(self, *, mode: Literal["python", "json"] = "python") -> dict[str, object]:
        """公开库存省略机器本地安装目录。"""
        if mode not in {"python", "json"}:
            raise ValueError(f"不支持插件包序列化模式: {mode}")
        return self.inventory_item()

    @property
    def installation_id(self) -> str:
        return f"{self.digest}:{self.bundled_at_ns or 0}"

    def inventory_item(self) -> dict[str, object]:
        return {"manifest": self.manifest.model_dump(mode="json"), "digest": self.digest}


class PluginPackageStore:
    """唯一安装域包目录；安装串行发布，运行期只读已发布版本。"""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve(strict=True)
        self._lock_path = self.root / ".install.lock"
        self._change_observers: tuple[Callable[[], None], ...] = ()

    def add_change_observer(self, observer: Callable[[], None]) -> None:
        self._change_observers = (*self._change_observers, observer)

    def remove_change_observer(self, observer: Callable[[], None]) -> None:
        self._change_observers = tuple(item for item in self._change_observers if item is not observer)

    def _notify_changed(self) -> None:
        # 安装线程只通知实际发布；订阅者把唤醒交回其事件循环，不保存另一份库存。
        for observer in self._change_observers:
            observer()

    @staticmethod
    def runtime_catalog() -> RuntimePluginCatalog:
        # 库存只读取发行声明，完整摘要、依赖及目标校验仍由安装入口完成。
        catalog = RuntimePluginCatalog(items=[], errors=[])
        for path, digest in optional_plugin_archives():
            try:
                manifest = PluginPackageStore.shared_archive_manifest(path)
                catalog.items.append(RuntimePluginArtifact(manifest=manifest, digest=digest))
            except (OSError, KeyError, zipfile.BadZipFile, ValueError, TypeError) as error:
                catalog.errors.append(f"{path.name}: {type(error).__name__}: {error}")
        return catalog

    @staticmethod
    def shared_archive_manifest(path: Path) -> PluginPackageManifest:
        if path.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise ValueError("插件 ZIP 超出制品大小限制")
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo("plugin.jsonc").file_size > 2 * 1024 * 1024:
                raise ValueError("插件目录清单超过 2 MiB")
            return _parse_manifest(archive.read("plugin.jsonc"))

    @staticmethod
    def inspect_zip(path: Path, expected_digest: str | None = None) -> tuple[PluginPackageManifest, str]:
        """受理时校验并冻结 ZIP 的身份；发布仍会再次验证同一文件摘要。"""
        archive_path = path.resolve(strict=True)
        if not archive_path.is_file() or archive_path.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise ValueError("插件包必须是大小不超过 256 MiB 的 ZIP 文件")
        digest = _sha256_file(archive_path)
        if expected_digest is not None and expected_digest.lower().removeprefix("sha256:") != digest:
            raise ValueError("插件包摘要与请求不匹配")
        with zipfile.ZipFile(archive_path) as archive:
            entries = _zip_entries(archive)
            manifest_info = entries.get("plugin.jsonc")
            if manifest_info is None or manifest_info.is_dir():
                raise ValueError("自有插件 ZIP 根目录必须包含 plugin.jsonc")
            if sum(item.file_size for item in entries.values()) > _MAX_EXPANDED_BYTES:
                raise ValueError("插件 ZIP 解压大小超过 512 MiB")
            manifest = _parse_manifest(archive.read(manifest_info))
            files = {name for name, info in entries.items() if not info.is_dir()}
            _validate_package_files(manifest, files, archive)
        return manifest, digest

    @staticmethod
    def inspect_directory(path: Path) -> tuple[PluginPackageManifest, str]:
        """受理时校验并冻结开发目录的身份与内容摘要。"""
        if path.is_symlink():
            raise ValueError("开发插件源不能是符号链接")
        source = path.resolve(strict=True)
        if not source.is_dir():
            raise ValueError("开发插件源必须是普通目录")
        entries = _directory_entries(source)
        if sum((source / name).stat().st_size for name in entries) > _MAX_EXPANDED_BYTES:
            raise ValueError("插件目录大小超过 512 MiB")
        if "plugin.jsonc" not in entries:
            raise ValueError("插件目录根目录必须包含 plugin.jsonc")
        manifest = _parse_manifest((source / "plugin.jsonc").read_bytes())
        _validate_package_files(manifest, entries, source)
        return manifest, _directory_digest(source, entries)

    def install_zip(
        self,
        path: Path,
        expected_digest: str | None = None,
        *,
        expected_package_id: str | None = None,
        expected_package_version: str | None = None,
        expected_target: object = _NO_EXPECTED_TARGET,
        commit_publication: Callable[[Callable[[], None]], bool] | None = None,
        bundled: bool = False,
    ) -> InstalledPluginPackage:
        archive_path = path.resolve(strict=True)
        if not archive_path.is_file() or archive_path.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise ValueError("插件包必须是大小不超过 256 MiB 的 ZIP 文件")
        raw_digest = _sha256_file(archive_path)
        if expected_digest is not None and expected_digest.lower().removeprefix("sha256:") != raw_digest:
            raise ValueError("插件包摘要与请求不匹配")
        with zipfile.ZipFile(archive_path) as archive:
            entries = _zip_entries(archive)
            manifest_info = entries.get("plugin.jsonc")
            if manifest_info is None or manifest_info.is_dir():
                raise ValueError("自有插件 ZIP 根目录必须包含 plugin.jsonc")
            if sum(item.file_size for item in entries.values()) > _MAX_EXPANDED_BYTES:
                raise ValueError("插件 ZIP 解压大小超过 512 MiB")
            manifest = _parse_manifest(archive.read(manifest_info))
            _validate_expected_manifest(
                manifest, package_id=expected_package_id,
                package_version=expected_package_version, target=expected_target,
            )
            files = {name for name, info in entries.items() if not info.is_dir()}
            _validate_package_files(manifest, files, archive)
            with portalocker.Lock(self._lock_path, mode="a+b", timeout=30):
                def prepare(destination: Path) -> None:
                    _extract(archive, entries, destination)
                    if _sha256_file(archive_path) != raw_digest:
                        raise RuntimeError("ZIP 源文件在发布期间发生变化；未发布包")
                return self._publish(manifest, raw_digest, prepare, commit_publication, bundled=bundled)

    def install_directory(
        self,
        path: Path,
        expected_digest: str | None = None,
        *,
        expected_package_id: str | None = None,
        expected_package_version: str | None = None,
        expected_target: object = _NO_EXPECTED_TARGET,
        commit_publication: Callable[[Callable[[], None]], bool] | None = None,
        bundled: bool = False,
    ) -> InstalledPluginPackage:
        if path.is_symlink():
            raise ValueError("开发插件源不能是符号链接")
        source = path.resolve(strict=True)
        if not source.is_dir():
            raise ValueError("开发插件源必须是普通目录")
        entries = _directory_entries(source)
        if sum((source / name).stat().st_size for name in entries) > _MAX_EXPANDED_BYTES:
            raise ValueError("插件目录大小超过 512 MiB")
        manifest_path = source / "plugin.jsonc"
        if "plugin.jsonc" not in entries:
            raise ValueError("插件目录根目录必须包含 plugin.jsonc")
        manifest = _parse_manifest(manifest_path.read_bytes())
        _validate_expected_manifest(
            manifest, package_id=expected_package_id,
            package_version=expected_package_version, target=expected_target,
        )
        _validate_package_files(manifest, entries, source)
        digest = _directory_digest(source, entries)
        if expected_digest is not None and expected_digest.lower().removeprefix("sha256:") != digest:
            raise ValueError("插件目录摘要与受理时冻结的摘要不匹配")
        with portalocker.Lock(self._lock_path, mode="a+b", timeout=30):
            def prepare(destination: Path) -> None:
                _copy_directory(source, entries, destination)
                if _directory_digest(destination, entries) != digest:
                    raise RuntimeError("开发插件源在发布期间发生变化；未发布包")
            return self._publish(manifest, digest, prepare, commit_publication, bundled=bundled)

    def inventory(self, *, compatible_only: bool = False) -> list[InstalledPluginPackage]:
        installed: list[InstalledPluginPackage] = []
        with portalocker.Lock(self._lock_path, mode="a+b", timeout=30):
            for package_dir in sorted(self.root.iterdir()):
                if package_dir.name.startswith("."):
                    continue
                if package_dir.is_symlink() or not package_dir.is_dir():
                    raise RuntimeError(f"插件库存包含非目录安装项: {package_dir.name}")
                for version_dir in sorted(package_dir.iterdir()):
                    if version_dir.name.startswith("."):
                        continue
                    installed.append(_read_installed(version_dir))
        if not compatible_only:
            return installed
        compatible = []
        for package in installed:
            try:
                _validate_manifest_admission(package.manifest)
            except PluginAdmissionError:
                continue
            if compatible_package_target(package.manifest.target):
                compatible.append(package)
        return compatible

    def installed_channel_ids(self, package_id: str, plugin_id: str) -> set[str]:
        """只读取指定包已发布的声明，供无运行绑定的账号辨明归属。"""
        if not _PACKAGE_ID_PATTERN.fullmatch(package_id) or _is_windows_reserved_component(package_id):
            return set()
        directory = self.root / package_id
        if not directory.is_dir():
            return set()
        with portalocker.Lock(self._lock_path, mode="a+b", timeout=30):
            return {
                channel.id
                for version in directory.iterdir() if not version.name.startswith(".")
                for plugin in _read_installed(version).manifest.plugins if plugin.id == plugin_id
                for channel in plugin.contributes.channels
            }

    def get(self, package_id: str, version: str) -> InstalledPluginPackage:
        package = self.installed_metadata(package_id, version)
        _validate_manifest_admission(package.manifest)
        return package

    def installed_metadata(self, package_id: str, version: str) -> InstalledPluginPackage:
        """读取已安装身份和声明，供库存管理及卸载使用。"""
        _validate_identity(package_id, version)
        return _read_installed(self.root / package_id / version)

    def package_root(self, package_id: str, version: str) -> Path:
        return self.get(package_id, version).root

    def presentation_image(self, request: PluginPresentationImageRequest) -> tuple[bytes, str]:
        package = self.get(request.package_id, request.package_version)
        if package.digest != request.digest:
            raise ValueError("插件制品已变化，请重新打开详情")
        view = next((plugin.contributes.presentation for plugin in package.manifest.plugins
                     if plugin.id == request.plugin_id), None)
        if not view or request.image not in view.images():
            raise FileNotFoundError("插件未声明该展示图片")
        path = package.root / _safe_member(request.image)
        if path.resolve(strict=True) != path:
            raise ValueError("插件展示图片不能经过链接")
        with path.open("rb") as stream:
            content = stream.read(MAX_UI_ASSET_BYTES + 1)
        return content, _presentation_media_type(request.image, content)

    def workspace_entrypoint(self, package_id: str, version: str, plugin_id: str) -> Path:
        """在 Workspace 装配边界校验当前发行制品和已发布内容。"""
        source, archived = bundled_plugin_source(package_id, version)
        installed = self.get(package_id, version)
        if installed.bundled_at_ns is None:
            raise ValueError(f"Workspace 入口没有原随附安装记录: {package_id}@{version}")
        selected, digest = self.inspect_zip(source) if archived else self.inspect_directory(source)
        if selected != installed.manifest or digest != installed.digest:
            raise ValueError(f"已发布包不匹配当前发行制品: {package_id}@{version}")
        plugin = next((item for item in selected.plugins if item.id == plugin_id), None)
        if plugin is None or plugin.workspace_host_contract_version != 1 or plugin.entrypoint is None:
            raise ValueError(f"包未声明匹配的 Workspace 宿主入口: {package_id}/{plugin_id}")

        paths = _directory_entries(installed.root, installed=True)
        if sum((installed.root / name).stat().st_size for name in paths) > _MAX_EXPANDED_BYTES:
            raise ValueError(f"已安装 Workspace 插件超出发布大小限制: {package_id}@{version}")
        if archived:
            with zipfile.ZipFile(source) as archive:
                entries = {name: info for name, info in _zip_entries(archive).items() if not info.is_dir()}
                matches = set(paths) == set(entries) and all(
                    (installed.root / name).read_bytes() == archive.read(entries[name]) for name in paths
                )
        else:
            # 摘要同时覆盖已安装路径集合与正文。
            matches = _directory_digest(installed.root, paths) == digest
        if not matches:
            raise ValueError(f"已安装文件偏离当前发行制品: {package_id}@{version}")
        return installed.root / plugin.entrypoint[0]

    def validate_runtime_dependencies(self, package_id: str, version: str, *, plugin_id: str) -> None:
        installed = self.get(package_id, version)
        if not any(item.id == plugin_id and item.runtime is not None for item in installed.manifest.plugins):
            raise ValueError("运行依赖校验必须属于精确代码插件")
        runtimes = {item.runtime for item in installed.manifest.plugins if item.runtime is not None}
        validate_prebuilt_dependencies(installed.root, runtimes=runtimes, digest=installed.digest)

    def python_site_packages(self, package_id: str, version: str, *, plugin_id: str) -> Path | None:
        installed = self.get(package_id, version)
        plugin = next((item for item in installed.manifest.plugins if item.id == plugin_id), None)
        if plugin is None or plugin.runtime != "python":
            raise ValueError("Python 插件依赖查询必须属于精确 Python 插件")
        site_packages = installed.root / "python/site-packages"
        if not site_packages.is_dir():
            return None
        return site_packages

    def uninstall(self, package_id: str, version: str, *, references: Iterable[str] = (),
                  installation_id: str | None = None, protected: tuple[InstalledPluginPackage, ...] = ()) -> None:
        _validate_identity(package_id, version)
        package_dir = self.root / package_id
        target = package_dir / version
        with portalocker.Lock(self._lock_path, mode="a+b", timeout=30):
            installed = _read_installed(target)
            if installation_id is not None and installed.installation_id != installation_id:
                raise ValueError("内置插件安装记录已变化，请重新预览")
            # 当前版和回滚版在候选扫描后可能已被卸载或重装。
            for package in protected:
                if _read_installed(package.root).installation_id != package.installation_id:
                    raise ValueError("内置插件保留版本已变化，请重新预览")
            active_references = tuple(references)
            if active_references:
                raise RuntimeError("插件包仍被引用，不能卸载: " + ", ".join(active_references))
            shutil.rmtree(installed.root)
            if package_dir.exists() and not any(package_dir.iterdir()):
                package_dir.rmdir()
        self._notify_changed()

    def _publish(
        self,
        manifest: PluginPackageManifest,
        digest: str,
        prepare: Callable[[Path], None],
        commit_publication: Callable[[Callable[[], None]], bool] | None = None,
        *,
        bundled: bool = False,
    ) -> InstalledPluginPackage:
        _validate_identity(manifest.package_id, manifest.version)
        if not bundled and (manifest.package_id == TEAM_PLUGIN_PACKAGE
                or any(plugin.workspace_host_contract_version is not None for plugin in manifest.plugins)):
            raise ValueError("Workspace 进程内插件只能由当前应用发行装配安装")
        _validate_windows_identity_sibling(self.root, manifest.package_id, "package_id")
        package_dir = self.root / manifest.package_id
        destination = package_dir / manifest.version
        if package_dir.is_symlink():
            raise RuntimeError("插件安装域包目录不能是符号链接")
        package_dir.mkdir(parents=True, exist_ok=True)
        _validate_windows_identity_sibling(package_dir, manifest.version, "package version")
        if destination.exists():
            installed = _read_installed(destination)
            if installed.digest != digest:
                raise RuntimeError(f"插件包版本不可变且摘要冲突: {manifest.package_id}@{manifest.version}")
            if commit_publication is not None and not commit_publication(lambda: None):
                raise PluginInstallCancelled("插件安装已取消")
            return installed
        staging = package_dir / f".install-{uuid4().hex}"
        # Windows 的 0700 会创建仅所有者和管理员可访问的 ACL，发布时仍会保留。
        # 插件属于用户 Home，继承包目录的 ACL 使普通桌面进程可以读取提升权限时安装的插件。
        staging.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        try:
            prepare(staging)
            staged_entries = _directory_entries(staging)
            staged_manifest = _parse_manifest((staging / "plugin.jsonc").read_bytes())
            if staged_manifest != manifest:
                raise RuntimeError("发布副本中的 plugin.jsonc 与已校验版本不同")
            _validate_package_files(staged_manifest, staged_entries, staging)
            runtimes = {plugin.runtime for plugin in staged_manifest.plugins if plugin.runtime is not None}
            validate_prebuilt_dependencies(staging, runtimes=runtimes, digest=digest)
            validate_gateway_runtime_target(staged_manifest.target, runtimes=runtimes)
            for name in staged_manifest.executables:
                program = staging / name
                if os.name == "posix":
                    program.chmod(stat.S_IRUSR | stat.S_IXUSR)
                if not os.access(program, os.X_OK):
                    raise PermissionError(f"插件原生程序没有执行权限: {name}")
            bundled_at_ns = time.time_ns() if bundled else None
            metadata = {"digest": digest, "manifest": manifest.model_dump(mode="json")}
            if bundled_at_ns is not None:
                metadata["bundled_at_ns"] = bundled_at_ns
            metadata_path = staging / ".backyard-plugin.json"
            with metadata_path.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(metadata, ensure_ascii=False, separators=(",", ":")))
                stream.flush()
                os.fsync(stream.fileno())
            def publish() -> None:
                os.replace(staging, destination)
                fsync_directory(package_dir)

            if commit_publication is None:
                publish()
            else:
                if not commit_publication(publish):
                    raise PluginInstallCancelled("插件安装已取消")
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        self._notify_changed()
        return InstalledPluginPackage(manifest=manifest, digest=digest, root=destination, bundled_at_ns=bundled_at_ns)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class PluginInstallCancelled(RuntimeError):
    """取消意图先于包发布提交。"""


def _validate_expected_manifest(
    manifest: PluginPackageManifest,
    *,
    package_id: str | None,
    package_version: str | None,
    target: object,
) -> None:
    if package_id is not None and manifest.package_id != package_id:
        raise ValueError("插件包 package_id 与受理时冻结的制品不一致")
    if package_version is not None and manifest.version != package_version:
        raise ValueError("插件包 version 与受理时冻结的制品不一致")
    if target is not _NO_EXPECTED_TARGET and manifest.target != target:
        raise ValueError("插件包运行目标与受理时冻结的制品不一致")


def _safe_member(name: str) -> str:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise ValueError(f"插件包路径必须是相对 POSIX 路径: {name!r}")
    raw_name = name.removesuffix("/")
    raw_parts = raw_name.split("/")
    for part in raw_parts:
        if part in {"", ".", ".."} or ":" in part:
            raise ValueError(f"插件包路径越界: {name!r}")
        if any(ord(character) < 32 or character in '<>"|?*' for character in part):
            raise ValueError(f"插件包路径包含 Windows 不支持的文件名字符: {name!r}")
        if part.endswith((" ", ".")):
            raise ValueError(f"插件包路径不能以空格或点结尾: {name!r}")
        if _is_windows_reserved_component(part):
            raise ValueError(f"插件包路径不能使用 Windows 保留设备名: {name!r}")
    return "/".join(raw_parts)


def _is_windows_reserved_component(part: str) -> bool:
    stem = part.split(".", 1)[0].rstrip(" .").upper()
    return stem in _WINDOWS_RESERVED_NAMES or _WINDOWS_NUMBERED_DEVICE.fullmatch(stem) is not None


def _validate_case_insensitive_paths(names: Iterable[str]) -> None:
    prefixes: dict[str, str] = {}
    for name in names:
        parts = name.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            folded = prefix.casefold()
            previous = prefixes.setdefault(folded, prefix)
            if previous != prefix:
                raise ValueError(f"插件路径在 Windows 大小写折叠后冲突: {previous} / {prefix}")


def _zip_entries(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > _MAX_FILES:
        raise ValueError("插件 ZIP 文件数量超过限制")
    entries: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = _safe_member(info.filename)
        root_name = name.split("/", 1)[0].casefold()
        if root_name == ".venv" or name.rsplit("/", 1)[-1].casefold() == ".npmrc":
            raise ValueError(f"插件包不能携带 Python 虚拟环境或 npm 凭据配置: {name}")
        if name in entries:
            raise ValueError(f"插件 ZIP 含重复路径: {name}")
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode):
            raise ValueError(f"插件 ZIP 不允许符号链接: {name}")
        file_type = stat.S_IFMT(mode)
        if file_type == stat.S_IFDIR and not info.is_dir():
            raise ValueError(f"插件 ZIP 目录条目必须以 / 结尾: {name}")
        if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
            raise ValueError(f"插件 ZIP 含不支持的文件类型: {name}")
        if info.flag_bits & 0x1:
            raise ValueError(f"插件 ZIP 不支持加密条目: {name}")
        entries[name] = info
    _validate_case_insensitive_paths(entries)
    if any(name.casefold() == ".backyard-plugin.json" for name in entries):
        raise ValueError("包内不能包含安装器保留的元数据文件")
    return entries


def _directory_entries(source: Path, *, installed: bool = False) -> tuple[str, ...]:
    entries: list[str] = []
    for item in source.rglob("*"):
        relative = item.relative_to(source).as_posix()
        _safe_member(relative)
        root_name = relative.split("/", 1)[0].casefold()
        if root_name == ".venv" or relative.rsplit("/", 1)[-1].casefold() == ".npmrc":
            raise ValueError(f"开发插件不能携带 Python 虚拟环境或 npm 凭据配置: {relative}")
        metadata = item.lstat()
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"插件目录不允许符号链接: {relative}")
        if stat.S_ISREG(metadata.st_mode):
            if installed and relative == ".backyard-plugin.json":
                continue
            entries.append(relative)
        elif not stat.S_ISDIR(metadata.st_mode):
            raise ValueError(f"插件目录含不支持的文件类型: {relative}")
    if len(entries) > _MAX_FILES:
        raise ValueError("插件目录文件数量超过限制")
    entries.sort()
    _validate_case_insensitive_paths(entries)
    if any(entry.casefold() == ".backyard-plugin.json" for entry in entries):
        raise ValueError("包内不能包含安装器保留的元数据文件")
    return tuple(entries)


def _parse_manifest(raw: bytes) -> PluginPackageManifest:
    value = commentjson.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise TypeError("plugin.jsonc 必须是对象")
    manifest = PluginPackageManifest.model_validate(value)
    _validate_manifest_admission(manifest)
    return manifest


def _validate_manifest_admission(manifest: PluginPackageManifest) -> None:
    for plugin in manifest.plugins:
        validate_plugin_admission(plugin)


def _presentation_media_type(image: str, content: bytes) -> str:
    image_format, media_type, _, dimensions = validate_ui_image(content)
    if PurePosixPath(image).suffix.lower() not in SUPPORTED_EXTENSIONS[image_format]:
        raise ValueError(f"插件展示图片扩展名与格式不符: {image}")
    if max(dimensions) > 4096:
        raise ValueError(f"插件展示图片宽高不得超过 4096 像素: {image}")
    return media_type


def _validate_package_files(
    manifest: PluginPackageManifest, names: Iterable[str], source: Path | zipfile.ZipFile,
) -> None:
    available = set(names)

    def read_file(path: str, limit: int = -1) -> bytes:
        with (source.open(path) if isinstance(source, zipfile.ZipFile) else (source / path).open("rb")) as file:
            return file.read(limit)

    for name in manifest.executables:
        if _declared_file(name, available, "插件原生程序") is None:
            raise ValueError(f"插件原生程序文件不存在: {name}")
        if isinstance(source, Path) and (source / name).stat().st_nlink != 1:
            raise ValueError(f"插件原生程序不能是硬链接: {name}")
        # 安装时只识别目标程序的文件头，不试运行包内代码。
        if manifest.target is None or not read_file(name, 4).startswith(_NATIVE_SIGNATURES[manifest.target.os]):
            raise ValueError(f"插件原生程序文件头与目标系统不符: {name}")

    for plugin in manifest.plugins:
        _validate_contribution_schemas(plugin)
        if view := plugin.contributes.presentation:
            for image in sorted(view.images()):
                if not _declared_file(image, available, f"插件展示图片 {plugin.id}"):
                    raise ValueError(f"插件展示图片不存在: {plugin.id} / {image}")
                _presentation_media_type(image, read_file(image, MAX_UI_ASSET_BYTES + 1))
        for theme in plugin.contributes.themes:
            validate_theme_assets(theme, lambda path, label: _declared_file(path, available, label) is not None, read_file)
        if plugin.runtime is not None or plugin.workspace_host_contract_version is not None:
            entrypoint = plugin.entrypoint
            if entrypoint is None or _declared_file(entrypoint[0], available, f"插件入口: {plugin.id}") is None:
                raise ValueError(f"插件入口文件不存在: {plugin.id}")
            if plugin.runtime == "node" and not entrypoint[0].endswith((".js", ".mjs", ".cjs")):
                raise ValueError(f"Node 插件入口必须是 JavaScript 文件: {plugin.id}")
            if (plugin.runtime == "python" or plugin.workspace_host_contract_version is not None) and not entrypoint[0].endswith(".py"):
                raise ValueError(f"Python 插件入口必须是 Python 文件: {plugin.id}")
        for skill in plugin.contributes.skills:
            skill_path = skill.path
            if not skill_path:
                raise TypeError(f"Skill 目录路径无效: {plugin.id}")
            normalized_skill_path = _safe_member(skill_path)
            if normalized_skill_path != skill_path.rstrip("/"):
                raise ValueError(f"Skill 目录必须是包根内的规范相对路径: {plugin.id}")
            skill_file = f"{normalized_skill_path}/SKILL.md"
            if _declared_file(skill_file, available, f"Skill: {plugin.id}") is None:
                raise ValueError(f"插件 Skill 目录缺少 SKILL.md: {plugin.id}")
    _validate_skill_frontmatter(manifest, read_file)


def _declared_file(path: str, available: set[str], label: str) -> str | None:
    if _safe_member(path) != path:
        raise ValueError(f"{label} 必须是包根内的规范相对路径")
    if path not in available:
        return None
    return path


def _validate_contribution_schemas(plugin: ServicePluginManifest) -> None:
    schemas = [
        (f"command {command.id} arguments_schema", command.arguments_schema)
        for command in plugin.contributes.commands
    ]
    schemas.extend(
        (f"command {command.id} result_schema", command.result_schema)
        for command in plugin.contributes.commands
    )
    schemas.extend(
        (f"debugger {debugger.type} configuration_schema", debugger.configuration_schema)
        for debugger in plugin.contributes.debuggers
    )
    if plugin.contributes.configuration is not None:
        schemas.append(("configuration", plugin.contributes.configuration))
    for label, schema in schemas:
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            raise ValueError(f"插件 {plugin.id} 的 {label} 不是有效 JSON Schema: {error}") from error


def _validate_skill_frontmatter(manifest: PluginPackageManifest, read_file: Callable[[str], bytes]) -> None:
    from app.domain.skill_frontmatter import (
        parse_skill_frontmatter,
    )

    names: set[tuple[str, str]] = set()
    for plugin in manifest.plugins:
        for skill in plugin.contributes.skills:
            directory = skill.path.rstrip("/")
            try:
                content = read_file(f"{directory}/SKILL.md").decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(f"Skill SKILL.md 必須是 UTF-8: {plugin.id}") from error
            key = (plugin.instance_scope, parse_skill_frontmatter(content).name)
            if key in names:
                raise ValueError(f"包内同一插件范围存在重复 Skill 名称: {key[1]}")
            names.add(key)


def _extract(archive: zipfile.ZipFile, entries: dict[str, zipfile.ZipInfo], destination: Path) -> None:
    for name, info in entries.items():
        target = destination.joinpath(*PurePosixPath(name).parts)
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)


def _copy_directory(source: Path, entries: tuple[str, ...], destination: Path) -> None:
    for name in entries:
        target = destination.joinpath(*PurePosixPath(name).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)


def _directory_digest(source: Path, entries: tuple[str, ...]) -> str:
    digest = hashlib.sha256()
    for name in entries:
        encoded = name.encode("utf-8")
        content = (source / name).read_bytes()
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _read_installed(path: Path) -> InstalledPluginPackage:
    if path.is_symlink() or path.parent.is_symlink() or not path.is_dir():
        raise FileNotFoundError(f"插件包版本不存在或不是普通目录: {path.parent.name}@{path.name}；"
                                "请在目标 Gateway 安装此确切版本的兼容完整插件 ZIP，不会自动改用其他版本")
    metadata_path = path / ".backyard-plugin.json"
    if metadata_path.is_symlink():
        raise RuntimeError("已安装插件元数据不能是符号链接")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    manifest = PluginPackageManifest.model_validate(metadata["manifest"])
    if path.name != manifest.version or path.parent.name != manifest.package_id:
        raise RuntimeError("已安装插件目录与 package_id/version 不一致")
    return InstalledPluginPackage(manifest=manifest, digest=metadata["digest"], root=path,
                                  bundled_at_ns=metadata.get("bundled_at_ns"))


def _validate_identity(package_id: str, version: str) -> None:
    if not _PACKAGE_ID_PATTERN.fullmatch(package_id):
        raise ValueError("package_id 不是有效包目录身份")
    if not _VERSION_PATTERN.fullmatch(version):
        raise ValueError("package version 不是有效目录身份")
    if any(part.endswith((" ", ".")) or _is_windows_reserved_component(part)
           for part in (package_id, version)):
        raise ValueError("package_id 和 package version 不能使用 Windows 保留或歧义目录名")


def _validate_windows_identity_sibling(parent: Path, identity: str, label: str) -> None:
    for path in parent.iterdir():
        if path.name != identity and path.name.casefold() == identity.casefold():
            raise ValueError(f"{label} 与已有安装目录在 Windows 上大小写折叠后冲突: {path.name} / {identity}")


__all__ = ["InstalledPluginPackage", "PluginPackageStore"]
