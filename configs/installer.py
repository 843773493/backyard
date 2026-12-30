from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Literal

import commentjson
import jsonschema

from app.core.filesystem import atomic_write as publish_file
from app.core.filesystem import atomic_write_private
from configs import WORKSPACE_CONFIG_VERSION
from configs.plugin_versions import BUNDLED_PLUGIN_VERSION

ConfigProfile = Literal["default", "development"]
CONFIG_DOMAINS = ("gateway", "workspace")


@dataclass(frozen=True, slots=True)
class ConfigurationInstallation:
    config_paths: tuple[Path, ...]
    schema_paths: tuple[Path, ...]
    created_config_paths: tuple[Path, ...]
    env_path: Path | None = None


def atomic_write(path: Path, content: bytes, mode: int) -> None:
    if path.is_symlink():
        raise RuntimeError(f"拒绝覆盖符号链接: {path}")
    publish_file(path, content, prepare_file=lambda candidate, _: candidate.chmod(mode))


def resolve_config_resource_source(
    resource_name: str,
    *,
    project_root: Path | None = None,
) -> Path:
    if Path(resource_name).name != resource_name:
        raise ValueError(f"配置资源名不能包含目录: {resource_name}")
    if project_root is not None:
        source = project_root.expanduser().resolve() / "configs" / resource_name
    else:
        source = Path(str(files("configs").joinpath(resource_name))).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"配置资源不存在: {source}")
    return source


def _read_jsonc_object(path: Path) -> dict[str, object]:
    parsed = commentjson.loads(path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError(f"JSONC 根节点必须是对象: {path}")
    return parsed


def validate_config_resource_pair(config_source: Path, schema_source: Path) -> None:
    schema = _read_jsonc_object(schema_source)
    jsonschema.Draft202012Validator.check_schema(schema)
    schema_validator = jsonschema.Draft202012Validator(schema)
    schema_validator.validate(_read_jsonc_object(config_source))


def _profile_config_resource(domain: str, profile: ConfigProfile) -> str:
    suffix = "_dev" if profile == "development" else ""
    return f"{domain}{suffix}.jsonc"


def install_workspace_configuration(
    *, workspace_root: Path, initial_plugin_entries: Sequence[dict[str, object]] = (),
) -> Path:
    """显式初始化当前工作区的最小入口；既有来源保持原样。"""
    root = workspace_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f"显式初始化工作区不是目录: {root}")
    target = root / ".bkyd/workspace.jsonc"
    if not target.exists():
        settings = {"workspace": {"plugins": {"runtime": {"entries": list(initial_plugin_entries)}}}} if initial_plugin_entries else {}
        document = {"config_version": WORKSPACE_CONFIG_VERSION, "extends": "user:workspace_local", "settings": settings}
        atomic_write(target, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode(), 0o600)
    return target


def package_defaults(config_root: Path, project_root: Path | None) -> dict[Path, bytes]:
    """预检直接使用将要覆盖的发行文档，不解析被替换文件。"""
    result = {}
    for domain in CONFIG_DOMAINS:
        source = resolve_config_resource_source(f"{domain}.jsonc", project_root=project_root)
        schema = resolve_config_resource_source(f"{domain}_schema.jsonc", project_root=project_root)
        validate_config_resource_pair(source, schema)
        result[config_root / source.name] = source.read_bytes()
    return result


def install_user_configuration(
    *,
    config_root: Path,
    profile: ConfigProfile,
    project_root: Path | None = None,
    force: bool = False,
    bundled_packages: Sequence[dict[str, str]] = (),
    workspace_root: Path | None = None,
    gateway_local_only: bool = False,
) -> ConfigurationInstallation:
    """安装双域配置，并刷新源码开发的受管 Workspace 模板。"""
    resolved_root = config_root.expanduser().resolve()
    sources: list[tuple[Path, Path, Path, bytes | None, Path | None, bytes | None]] = []
    for domain in CONFIG_DOMAINS:
        domain_profile = "default" if domain == "gateway" and gateway_local_only else profile
        config_source = resolve_config_resource_source(
            _profile_config_resource(domain, domain_profile),
            project_root=project_root,
        )
        schema_source = resolve_config_resource_source(
            f"{domain}_schema.jsonc",
            project_root=project_root,
        )
        config_target = resolved_root / f"{domain}.jsonc"
        schema_target = resolved_root / f"{domain}_schema.jsonc"
        schema_content = schema_source.read_bytes()
        schema_changed = (
            force or not schema_target.exists()
            or schema_target.read_bytes() != schema_content
        )
        managed_target = resolved_root / config_source.name if domain == "workspace" and profile == "development" else None
        managed_content = None
        if managed_target is not None:
            content = config_source.read_bytes()
            if force or not managed_target.exists() or managed_target.read_bytes() != content:
                managed_content = content
        # 先校验所有待发布的模板，再写入任何目标文件。
        if force or not config_target.exists() or schema_changed or managed_content is not None:
            validate_config_resource_pair(config_source, schema_source)
        sources.append(
            (
                config_source,
                config_target,
                schema_target,
                schema_content if schema_changed else None,
                managed_target,
                managed_content,
            )
        )

    config_paths: list[Path] = []
    schema_paths: list[Path] = []
    created_config_paths: list[Path] = []
    for config_source, config_target, schema_target, schema_content, managed_target, managed_content in sources:
        config_paths.append(config_target)
        schema_paths.append(schema_target)
        domain = config_target.stem
        if managed_target is not None:
            config_paths.append(managed_target)
            if managed_content is not None:
                atomic_write(managed_target, managed_content, 0o600)
                created_config_paths.append(managed_target)
        if force or not config_target.exists():
            if managed_target is not None:
                config = _read_jsonc_object(config_source)
                content = (json.dumps({
                    "$schema": f"./{domain}_schema.jsonc", "config_version": config["config_version"],
                    "extends": managed_target.name,
                    "settings": {},
                }, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            else:
                content = config_source.read_bytes()
            if config_target.name == "gateway.jsonc" and bundled_packages and not _read_jsonc_object(
                config_source,
            )["settings"].get("gateway", {}).get("plugins", {}).get("workspace_defaults"):
                # 系统默认项记录跟随意图，已有来源不按推测重写。
                bundled_ids = {entry["package_id"] for entry in bundled_packages}
                config = commentjson.loads(content.decode())
                builtin = _read_jsonc_object(resolve_config_resource_source(
                    "gateway_inline.jsonc", project_root=project_root,
                ))["settings"]["gateway"]
                entries = builtin.get("plugins", {}).get("workspace_defaults", {}).get("entries", [])
                for entry in entries:
                    if entry["package_id"] in bundled_ids:
                        entry["package_version"] = BUNDLED_PLUGIN_VERSION
                config["settings"].setdefault("gateway", {}).setdefault("plugins", {})["workspace_defaults"] = {"entries": entries}
                content = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            atomic_write(config_target, content, 0o600)
            created_config_paths.append(config_target)
        if schema_content is not None:
            atomic_write(schema_target, schema_content, 0o600)
        local_target = resolved_root / f"{domain}_local.jsonc"
        config_paths.append(local_target)
        if force or not local_target.exists():
            config = _read_jsonc_object(config_source)
            local = {"$schema": f"./{domain}_schema.jsonc", "config_version": config["config_version"],
                     "extends": f"user:{domain}", "settings": {}}
            atomic_write(local_target, (json.dumps(local, ensure_ascii=False, indent=2) + "\n").encode(), 0o600)
            created_config_paths.append(local_target)

    if workspace_root is not None:
        workspace_target = workspace_root.expanduser().resolve() / ".bkyd/workspace.jsonc"
        existed = workspace_target.exists()
        config_paths.append(install_workspace_configuration(workspace_root=workspace_root))
        if not existed:
            created_config_paths.append(workspace_target)

    return ConfigurationInstallation(
        config_paths=tuple(config_paths),
        schema_paths=tuple(schema_paths),
        created_config_paths=tuple(created_config_paths),
    )


def install_source_development_configuration(
    *,
    project_root: Path,
    config_root: Path,
    local_only: bool = False,
    force: bool = False,
    bundled_packages: Sequence[dict[str, str]] = (),
    workspace_root: Path | None = None,
) -> ConfigurationInstallation:
    """把源码开发资源安装到 BACKYARD_HOME，运行期不再读取源码文件。"""
    resolved_project_root = project_root.expanduser().resolve()
    source_env_path = resolved_project_root / ".env"
    if not source_env_path.is_file():
        raise FileNotFoundError(f"源码环境配置不存在: {source_env_path}")
    installation = install_user_configuration(
        config_root=config_root,
        profile="development",
        project_root=resolved_project_root,
        force=force,
        bundled_packages=bundled_packages,
        workspace_root=workspace_root,
        gateway_local_only=local_only,
    )
    env_path = config_root.expanduser().resolve() / ".env"
    if force or not env_path.exists():
        if env_path.is_symlink():
            raise RuntimeError(f"拒绝覆盖符号链接: {env_path}")
        atomic_write_private(env_path, source_env_path.read_bytes())
    return ConfigurationInstallation(
        config_paths=installation.config_paths,
        schema_paths=installation.schema_paths,
        created_config_paths=installation.created_config_paths,
        env_path=env_path,
    )


def install_bundled_plugins(*, backyard_home: Path, packages: Sequence[dict[str, str]]) -> list[str]:
    """沿原发布入口核实内置包；启用状态仍归配置 owner。"""
    from app.gateway.plugins.packages import PluginPackageStore

    store = PluginPackageStore(backyard_home / "plugins/packages")
    installed = []
    for entry in packages:
        package_id, version = entry["package_id"], entry["package_version"]
        sources = [key for key in ("directory", "archive") if key in entry]
        if len(sources) != 1:
            raise ValueError("内置插件必须且只能提供 directory 或 archive")
        try:
            store.get(package_id, version)
        except FileNotFoundError:
            installed.append(f"{package_id}@{version}")
        install = store.install_directory if sources[0] == "directory" else store.install_zip
        install(Path(entry[sources[0]]), expected_package_id=package_id, expected_package_version=version,
                bundled=True)
    return installed
