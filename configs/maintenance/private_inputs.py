"""停写后将旧格式私有输入移交原 Gateway 密钥库。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast
from uuid import uuid4

from pydantic import SecretStr, TypeAdapter, ValidationError

from app.core.config_sources import config_revision
from app.core.filesystem import (
    atomic_write_private,
    fsync_directory,
    open_private_file,
    restrict_private_path_access,
)
from app.core.workspace_identity import read_workspace_id
from app.gateway.plugins.packages import PluginPackageStore
from app.gateway.secrets.migrations.v1_json_to_v2_json import secret_vault_version
from app.gateway.secrets.vault import SecretVault
from app.schemas.gateway.secrets import CreateSecretRequest, SecretUse
from app.schemas.internal_v2.mcp import McpPrivateHeaderRefDTO, McpPrivateHeaderValue
from app.services.infrastructure.config.plugin_private_inputs import (
    plugin_secret_use,
    validate_private_input,
)
from app.services.infrastructure.config.state import (
    restore_environment_secret_references,
)
from app.services.infrastructure.mcp.private_inputs import _use as header_use
from configs.maintenance.runtime_logging_commit import (
    MigrationJournal,
    _backup_database,
    _connection,
    _database_digest,
    _digest,
    _json_bytes,
    _lock_databases,
    _publish,
    validate_runtime_logging_plan,
)
from configs.maintenance.runtime_logging_migration import (
    LoggingMigrationInput,
    RuntimeLoggingMigrationPlan,
)
from configs.maintenance.runtime_logging_storage import migrate_database
from configs.migrations.gateway.v6_jsonc_to_v6_jsonc import plugin_reference_locations
from configs.migrations.gateway.v6_sqlite_to_v6_sqlite import (
    project_channel_bundle_credentials,
)
from configs.migrations.workspace.v7_jsonc_to_v7_jsonc import bind_private_headers
from configs.migrations.workspace.v7_sqlite_to_v7_sqlite import (
    verified_snapshot_revision,
)
from configs.plugin_parameters import PluginPrivateInputReference, plugin_parameters
from configs.plugin_versions import resolve_plugin_version

_JOURNAL = ".private-inputs-migration.json"
_CHANNEL_JOURNAL = ".channel-bundle-credentials-migration.json"
_SOURCE_KEYS = {f"{name}.jsonc": f"{name}_mutable_override"
                for name in ("gateway", "gateway_local", "workspace", "workspace_local")}


def _paths(home: Path, roots: tuple[Path, ...]) -> Iterator[Path]:
    for directory in (home / "credentials/plugins", *(root / ".bkyd/credentials" / name
                       for root in roots for name in ("plugins", "mcp-headers"))):
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError(f"私有输入目录不允许符号链接: {directory}")
        if directory.exists():
            for path in directory.iterdir():
                if path.is_symlink() or not path.is_file() or path.suffix != ".json" or path.stat().st_nlink != 1:
                    raise ValueError(f"私有输入目录含未知文件或链接，保留原件: {path}")
                yield path


def _legacy(value: object) -> bool:
    if isinstance(value, dict):
        return (value.get("kind") == "plugin_private_file"
                or value.get("kind") == "mcp_private_header" and "gateway_id" not in value
                or any(_legacy(child) for child in value.values()))
    return isinstance(value, list) and any(_legacy(child) for child in value)


def has_private_inputs(*, backyard_home: Path, workspaces: tuple[Path, ...], plan: RuntimeLoggingMigrationPlan) -> bool:
    journal = backyard_home / "config/private-inputs-migrations" / _JOURNAL
    if journal.exists() and json.loads(_read(journal))["state"] != "completed":
        return True
    if next(_paths(backyard_home, workspaces), None) is not None:
        return True
    return any(_legacy(node.get("mcp")) or _legacy(plugin_parameters(node))
               for item in plan.inputs for _, node in _nodes(item))


@dataclass(frozen=True, slots=True)
class _Original:
    path: Path
    content: bytes = field(repr=False)
    request: CreateSecretRequest


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"私有输入原件缺失或不是独立普通文件: {path}")
    with open_private_file(path) as stream:
        return stream.read()


def _original(path: Path, previous: dict, use: SecretUse, *, schema: dict | None = None,
              parameters: dict | None = None) -> _Original:
    content = _read(path)
    try:
        raw = json.loads(content)
        header = use.binding.purpose == "mcp_header"
        if not isinstance(raw, dict) or raw.keys() != ({"reference", "value", "schema_version"} if header else {"reference", "value"}):
            raise ValueError
        if raw["reference"] != previous:
            raise ValueError
        if header:
            if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
                raise ValueError
            secret = TypeAdapter(McpPrivateHeaderValue).validate_python(raw["value"])
            name = f"MCP {use.binding.server_id} {str(use.binding.header_name)[:32]} {path.stem[:12]}"
        else:
            validate_private_input(schema, parameters or {}, str(use.binding.parameter), raw["value"])
            secret = SecretStr(json.dumps(raw["value"], ensure_ascii=False, allow_nan=False))
            name = f"Plugin {str(use.binding.plugin_id)[:80]} {path.stem[:12]}"
        request = CreateSecretRequest(id=use.id, name=name, purpose=use.binding.purpose, bindings=(use.binding,), value=secret)
    except (ValueError, TypeError):
        raise ValueError(f"私有输入格式、绑定或值不符合原合同，保留原件: {path}") from None
    return _Original(path, content, request)


def _documents(item: LoggingMigrationInput) -> Iterator[tuple[str | None, dict]]:
    if item.kind in {"file", "source_layer"} and item.payload:
        yield _SOURCE_KEYS.get(item.key, item.key), item.payload
    for key, detail in (item.source_baseline or {}).items():
        if isinstance(detail, dict) and isinstance(detail.get("document"), dict):
            yield key, detail["document"]
    if item.kind in {"active", "pending"} and item.payload:
        yield None, item.payload


def _nodes(item: LoggingMigrationInput) -> Iterator[tuple[str | None, dict]]:
    for key, document in _documents(item):
        if key is None:
            yield key, document
        else:
            for entry in (document, *document.get("profiles", {}).values()):
                yield key, entry.get("settings", {}).get(item.domain, {})


def _project(home: Path, roots: tuple[Path, ...], gateway_id: str, plan: RuntimeLoggingMigrationPlan,
             paths: set[Path], project_root: Path | None, fingerprints: dict[Path, bytes]) -> tuple[list[LoggingMigrationInput], dict[str, _Original]]:
    by_path = {root / name: root for root in roots for name in (".bkyd/workspace.jsonc", ".bkyd/state/workspace.sqlite")}
    inputs = deepcopy(list(plan.inputs))
    originals: dict[str, _Original] = {}
    sources: dict[str, set[str]] = {}
    versions: dict[str, set[str]] = {}
    uses = []
    for item in inputs:
        if not (_legacy(item.payload) or _legacy(item.source_baseline)):
            continue
        if item.config_version != item.target_version:
            raise ValueError(f"私有输入迁移要求先核实目标配置结构: {item.identity}")
        root = by_path.get(item.path)
        if item.domain == "workspace" and root is None:
            raise ValueError(f"Workspace 私有输入缺少唯一工作区归属: {item.identity}")
        directory = root / ".bkyd/credentials" if root else home / "credentials"
        for key, node in _nodes(item):
            if root:
                for previous, current in bind_private_headers(node, gateway_id=gateway_id, workspace_root=root):
                    ref = McpPrivateHeaderRefDTO.model_validate(current)
                    path = directory / "mcp-headers" / f"{ref.version}.json"
                    original = _original(path, previous, header_use(ref))
                    if originals.setdefault(ref.version, original) != original:
                        raise ValueError("MCP 私有输入版本冲突")
            for package_id, plugins in plugin_parameters(node).items():
                for plugin_id, parameters in plugins.items():
                    for pointer, value in plugin_reference_locations(parameters, "plugin_private_file"):
                        version = value.get("version")
                        if not isinstance(version, str) or (
                            value.get("package_id"), value.get("plugin_id"), value.get("parameter_pointer"),
                            value.get("gateway_id"), value.get("workspace_id")
                        ) != (package_id, plugin_id, pointer, gateway_id, read_workspace_id(root) if root else None):
                            raise ValueError("旧插件私有引用与来源、工作区、包、插件或参数位置不一致")
                        if key is not None:
                            sources.setdefault(version, set()).add(key)
                        for entry in node["plugins"].get("runtime", {}).get("entries", []):
                            if (entry["package_id"], entry["plugin_id"]) == (package_id, plugin_id):
                                versions.setdefault(version, set()).add(str(resolve_plugin_version(entry)["package_version"]))
                        uses.append((directory, parameters, value))
    for directory, parameters, value in uses:
        version = value["version"]
        if len(sources.get(version, ())) != 1 or len(versions.get(version, ())) != 1:
            raise ValueError("旧插件私有输入无法唯一核实配置来源和包版本，请在原版确认绑定，保留原件")
        previous = value.copy()
        value.update(kind="plugin_secret", source_key=next(iter(sources[version])),
                     package_version=next(iter(versions[version])))
        plugin = PluginPrivateInputReference.model_validate(value)
        package_root = home / "plugins/packages"
        if not package_root.is_dir():
            raise ValueError("缺少原插件安装目录，无法核实私有参数声明")
        package = PluginPackageStore(package_root).get(plugin.package_id, plugin.package_version)
        fingerprints[package.root] = config_revision(package.model_dump(mode="json")).encode()
        declaration = next((entry for entry in package.manifest.plugins if entry.id == plugin.plugin_id), None)
        if declaration is None or (declaration.instance_scope == "workspace") != (plugin.workspace_id is not None):
            raise ValueError("旧插件私有输入与已安装插件声明不一致")
        original = _original(directory / "plugins" / f"{version}.json", previous, plugin_secret_use(plugin),
                             schema=declaration.contributes.configuration, parameters=parameters)
        if originals.setdefault(version, original) != original:
            raise ValueError("插件私有输入版本冲突")
    if paths != {original.path for original in originals.values()}:
        raise ValueError("私有输入存在无正式配置引用的版本，请在原版核实用途，保留原件")
    inputs = _with_projected_digests(plan, inputs, project_root=project_root, workspace_roots=by_path, home=home)
    if any(_legacy(item.payload) or _legacy(item.source_baseline) for item in inputs):
        raise ValueError("未知位置的旧私有输入引用，保留原件")
    return inputs, originals


def _with_projected_digests(
    plan: RuntimeLoggingMigrationPlan, inputs: list[LoggingMigrationInput], *,
    project_root: Path | None, workspace_roots: dict[Path, Path], home: Path,
) -> list[LoggingMigrationInput]:
    digests = {}
    for index, (old, item) in enumerate(zip(plan.inputs, inputs, strict=True)):
        if item == old or item.kind != "file":
            continue
        digest = hashlib.sha256(_json_bytes(item.payload)).hexdigest()
        digests[old.digest] = digest
        inputs[index] = replace(item, digest=digest)
    for index, (old, item) in enumerate(zip(plan.inputs, inputs, strict=True)):
        if item.kind == "file" or item == old:
            continue
        assert item.payload is not None
        if item.kind == "source_layer":
            inputs[index] = replace(item, digest=digests.get(old.digest, config_revision(item.payload)))
            continue
        baseline = item.source_baseline or {}
        for key, detail in baseline.items():
            if isinstance(detail, dict) and detail != (old.source_baseline or {}).get(key):
                detail["layer_digest"] = digests.get(detail["layer_digest"], config_revision(detail["document"]))
        assert old.payload is not None
        if item.domain == "workspace":
            digest = verified_snapshot_revision(item.payload, baseline, workspace_root=workspace_roots[item.path],
                user=home / "config/workspace.jsonc", project_root=project_root, previous=(old.payload, old.digest))
        else:
            if config_revision(cast(dict, restore_environment_secret_references(old.payload))) != old.digest:
                raise ValueError("Gateway 私有输入原快照摘要不一致，保留原件")
            digest = config_revision(cast(dict, restore_environment_secret_references(item.payload)))
        inputs[index] = replace(item, digest=digest)
    return inputs


def _prepare(directory: Path, plan: RuntimeLoggingMigrationPlan, inputs: list[LoggingMigrationInput],
             connections: dict[Path, sqlite3.Connection], roots: tuple[Path, ...]) -> MigrationJournal:
    journal: MigrationJournal = {
        "state": "prepared", "action": "migrate",
        "workspaces": list(map(str, roots)), "backup_root": str(directory), "assets": [],
        "guards": [], "databases": [], "settings": None,
        "format_notice": "变更的 JSONC 将重新格式化，原始字节保存在受保护的备份目录。",
    }
    changed = [item for item, prior in zip(inputs, plan.inputs, strict=True) if item != prior]
    digests = {}
    for index, (item, prior) in enumerate(zip(inputs, plan.inputs, strict=True)):
        if item == prior or item.kind != "file":
            continue
        before, after = directory / f"{index}.before", directory / f"{index}.after"
        atomic_write_private(before, item.path.read_bytes())
        atomic_write_private(after, _json_bytes(item.payload))
        digests[str(item.path)] = prior.digest, item.digest
        journal["assets"].append({"kind": "file", "path": str(item.path), "before": str(before),
            "after": str(after), "before_digest": prior.digest, "after_digest": item.digest})
    for index, (domain, path) in enumerate(plan.databases):
        projected = {(item.kind, item.key): item for item in changed if item.path == path}
        if not projected:
            continue
        before, after = directory / f"{index}.before.sqlite", directory / f"{index}.after.sqlite"
        _backup_database(path, before)
        atomic_write_private(after, before.read_bytes())
        with closing(_connection(after)) as target:
            target.execute("BEGIN IMMEDIATE")
            migrate_database(target, domain=domain, source_path=path, plan=plan, file_digests=digests,
                             private_inputs=projected)
            target.commit()
            digest = _database_digest(target)
        journal["databases"].append(str(path))
        journal["assets"].append({"kind": "database", "path": str(path), "before": str(before),
            "after": str(after), "before_digest": _database_digest(connections[path]), "after_digest": digest})
    return journal


def _recover_projection(journal: MigrationJournal, plan: RuntimeLoggingMigrationPlan) -> list[LoggingMigrationInput]:
    from configs.maintenance.runtime_logging_migration import _read_database

    assets = {Path(asset["path"]): asset for asset in journal["assets"] if asset["kind"] != "private_file"}
    inputs = [item for item in plan.inputs if item.path not in assets]
    for path, asset in assets.items():
        after = Path(asset["after"])
        item = next(item for item in plan.inputs if item.path == path)
        if item.kind == "file":
            if _digest(path) not in (asset["before_digest"], asset["after_digest"]) or _digest(after) != asset["after_digest"]:
                raise ValueError("私有输入迁移来源或备份已变化，拒绝继续")
            inputs.append(replace(item, payload=json.loads(after.read_bytes()), digest=asset["after_digest"]))
        else:
            for source, allowed in ((path, (asset["before_digest"], asset["after_digest"])), (after, (asset["after_digest"],))):
                with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
                    if _database_digest(db) not in allowed:
                        raise ValueError("私有输入迁移数据库或备份已变化，拒绝继续")
            inputs.extend(replace(entry, path=path) for entry in _read_database(after, item.domain)[0])
    return inputs


def _verify(vault: SecretVault, request: CreateSecretRequest) -> None:
    use = SecretUse(id=request.id, binding=request.bindings[0])
    if vault.resolve([use])[use.id].value != request.value:
        raise ValueError("同一私有输入版本在凭据库中的值不同，保留原件")


def _backup_secrets(vault: SecretVault, directory: Path, originals: dict[str, _Original]) -> None:
    vault._prepare_write()
    vault_path = vault.directory / "vault.json"
    if vault_path.exists():
        atomic_write_private(directory / "vault.before", _read(vault_path))
    cipher = vault._cipher(create=not vault_path.exists())
    # 原始字节仅以密文备份，恢复时校验路径、引用和 Gateway；不在 journal 记录秘密摘要。
    backup = directory / "private-inputs.enc"
    payload = _json_bytes([{"gateway_id": vault.gateway_id, "path": str(item.path),
                            "original": item.content.decode(), "metadata": item.request.model_dump(mode="json", exclude={"value"})}
                           for item in originals.values()])
    atomic_write_private(backup, cipher.encrypt(payload))
    if cipher.decrypt(_read(backup)) != payload:
        raise RuntimeError("私有输入加密备份校验失败，保留原件")


def _recover_secrets(vault: SecretVault, directory: Path, paths: set[Path], state: str) -> dict[str, _Original]:
    from app.runtime.secret_cipher import InvalidToken

    try:
        records = json.loads(vault._cipher().decrypt(_read(directory / "private-inputs.enc")))
    except InvalidToken:
        raise ValueError("私有输入备份校验失败，请核实主密钥或恢复备份") from None
    originals = {}
    existing = {entry.id for entry in vault.list()}
    for saved in records:
        path = Path(saved["path"])
        if saved["gateway_id"] != vault.gateway_id:
            raise ValueError("私有输入备份不属于当前 Gateway")
        raw = json.loads(saved["original"])
        meta = saved["metadata"]
        value = raw["value"] if meta["purpose"] == "mcp_header" else json.dumps(raw["value"], ensure_ascii=False)
        request = CreateSecretRequest(**meta, value=SecretStr(value))
        if request.id in existing:
            _verify(vault, request)
        elif state != "prepared":
            raise ValueError("已迁移凭据缺失，保留原件")
        originals[path.stem] = _Original(path, saved["original"].encode(), request)
    expected = {item.path for item in originals.values()}
    if not paths.issubset(expected) or (state != "completed" and paths != expected) or any(
        _read(path) != originals[path.stem].content for path in paths
    ):
        raise ValueError("旧私有输入已变化，拒绝覆盖")
    return originals


def migrate_private_inputs(
    *, backyard_home: Path, workspaces: tuple[Path, ...], gateway_root: Path, gateway_id: str,
    preview: bool, plan: RuntimeLoggingMigrationPlan,
    connections: dict[Path, sqlite3.Connection] | None, projected_inputs: list[LoggingMigrationInput],
    project_root: Path | None = None, proof: dict[Path, bytes] | None = None,
) -> dict[str, object] | None:
    paths = set(_paths(backyard_home, workspaces))
    if not paths and not has_private_inputs(backyard_home=backyard_home, workspaces=workspaces, plan=plan):
        return None
    vault = SecretVault(gateway_root / "credentials/secrets", gateway_id=gateway_id)
    journal_path = backyard_home / "config/private-inputs-migrations" / _JOURNAL
    journal = cast(MigrationJournal, json.loads(_read(journal_path))) if journal_path.exists() else None
    fingerprints = {path: hashlib.sha256(_read(path)).digest() for path in paths}
    originals = {}
    if journal:
        if journal["state"] not in {"prepared", "applying", "completed"}:
            raise ValueError("私有输入迁移回执状态无效，保留原件")
        if journal["state"] == "completed" and any(_legacy(i.payload) or _legacy(i.source_baseline) for i in plan.inputs):
            raise ValueError("私有输入升级已完成但配置仍持旧引用，请核实原件")
        if set(journal["workspaces"]) != set(map(str, workspaces)):
            raise ValueError("私有输入中断恢复必须使用原工作区集合")
        directory = Path(journal["backup_root"])
        originals = _recover_secrets(vault, directory, paths, journal["state"])
        inputs = _recover_projection(journal, plan)
    else:
        try:
            inputs, originals = _project(backyard_home, workspaces, gateway_id, plan, paths, project_root, fingerprints)
        except ValidationError:
            raise ValueError("私有输入引用格式不合法，保留原件") from None
        version = secret_vault_version(gateway_root)
        if version == 2 or version is None and (vault.directory / "master.key").exists():
            vault._cipher()
            for entry in vault.list():
                if entry.id[4:] in originals:
                    _verify(vault, originals[entry.id[4:]].request)
        elif version == 1:
            for item in json.loads(_read(vault.directory / "vault.json"))["items"]:
                if item["id"][4:] in originals:
                    raise ValueError("旧命名密钥与私有输入版本冲突，保留原件")
        directory = journal_path.parent / uuid4().hex
    projected_inputs.extend(inputs)
    report: dict[str, object] = {"inputs": len(paths), "state": "migration_required",
                               "format_notice": "变更的 JSONC 将重新格式化，原始字节保存在受保护的备份目录。"}
    if preview:
        if proof is not None:
            proof.update(fingerprints)
        return report
    if connections is None:
        raise RuntimeError("私有输入提交必须由停写后的配置维护入口持锁执行")
    if proof is not None and proof != fingerprints:
        raise RuntimeError("锁内复核发现私有输入或插件声明已变化，请重新预检")
    if journal is None:
        directory.mkdir(parents=True, mode=0o700)
        restrict_private_path_access(journal_path.parent, is_directory=True)
        restrict_private_path_access(directory, is_directory=True)
        journal = _prepare(directory, plan, inputs, connections, workspaces)
        _backup_secrets(vault, directory, originals)
        atomic_write_private(journal_path, _json_bytes(journal), exclusive=True)
    if journal["state"] == "prepared":
        existing = {entry.id for entry in vault.list()}
        for item in originals.values():
            if _read(item.path) != item.content:
                raise ValueError("私有输入在预检后发生变化，保留原件")
            if item.request.id not in existing:
                vault.create(item.request)
            _verify(vault, item.request)
    if journal["state"] != "completed":
        _publish(journal_path, journal, connections, restore=False)
    for path in paths:
        if _read(path) != originals[path.stem].content:
            raise ValueError("私有输入在发布后变化，保留原件")
        path.chmod(0o600)
        path.unlink()
        fsync_directory(path.parent)
    return {**report, "state": "completed", "backup_root": str(directory)}


def migrate_channel_bundle_inputs(
    plan: RuntimeLoggingMigrationPlan, *, home: Path, gateway_root: Path, gateway_id: str,
    project_root: Path, package_version: str, preview: bool,
    read_plan: Callable[[], RuntimeLoggingMigrationPlan],
) -> tuple[RuntimeLoggingMigrationPlan, dict[str, object] | None]:
    vault = SecretVault(gateway_root / "credentials/secrets", gateway_id=gateway_id)
    vault_path = vault.directory / "vault.json"
    journal_path = home / "config/private-inputs-migrations" / _CHANNEL_JOURNAL
    journal = cast(MigrationJournal, json.loads(_read(journal_path))) if journal_path.exists() else None
    if journal and journal["state"] == "completed":
        journal = None
    if journal:
        if (journal["state"] not in {"prepared", "applying"}
                or journal.get("plugin_package_version") != package_version):
            raise ValueError("通道插件凭据存在未结算的其他制品迁移，保留原件")
        vault_asset, = [asset for asset in journal["assets"] if asset["kind"] == "private_file"]
        if (Path(vault_asset["path"]) != vault_path
                or _digest(vault_path) not in (vault_asset["before_digest"], vault_asset["after_digest"])
                or _digest(Path(vault_asset["after"])) != vault_asset["after_digest"]):
            raise ValueError("通道凭据迁移的密文或备份已变化，保留原件")
        inputs = _recover_projection(journal, plan)
    else:
        inputs, replacements = project_channel_bundle_credentials(plan.inputs, home=home, vault=vault)
        if not replacements:
            return plan, None
        inputs = _with_projected_digests(plan, inputs, project_root=project_root, workspace_roots={}, home=home)
        validate_runtime_logging_plan(replace(plan, inputs=tuple(inputs)), project_root=project_root)
        before, after = vault.project_plugin_successors(replacements)
    if plan.conflicts or any(not (preview and item["kind"] == "runtime") for item in plan.blockers):
        raise ValueError("通道插件凭据迁移存在未结算配置操作或运行中的服务，保留原件")
    candidate = replace(plan, inputs=tuple(inputs))
    report: dict[str, object] = {"state": "migration_required", "package_version": package_version}
    if preview:
        return candidate, report
    with ExitStack() as stack:
        connections = _lock_databases([gateway_root / "gateway.sqlite"], stack)
        if read_plan() != plan:
            raise RuntimeError("通道插件凭据迁移期间原配置已变化，请重新预检")
        if journal is None:
            directory = journal_path.parent / uuid4().hex
            directory.mkdir(parents=True, mode=0o700)
            restrict_private_path_access(journal_path.parent, is_directory=True)
            restrict_private_path_access(directory, is_directory=True)
            journal = _prepare(directory, plan, inputs, connections, ())
            journal["plugin_package_version"] = package_version
            for name, content in (("vault.before", before), ("vault.after", after)):
                atomic_write_private(directory / name, content)
            journal["assets"].insert(0, {
                "kind": "private_file", "path": str(vault_path),
                "before": str(directory / "vault.before"), "after": str(directory / "vault.after"),
                "before_digest": hashlib.sha256(before).hexdigest(), "after_digest": hashlib.sha256(after).hexdigest(),
            })
            atomic_write_private(journal_path, _json_bytes(journal))
        _publish(journal_path, journal, connections, restore=False)
    return read_plan(), {**report, "state": "completed", "backup_root": journal["backup_root"]}
