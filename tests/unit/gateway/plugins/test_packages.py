from __future__ import annotations

import hashlib
import io
import json
import shutil
import stat
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from app.gateway.plugins.extension_points import EXTENSION_POINTS
from app.gateway.plugins.packages import PluginPackageStore
from app.schemas.gateway.service_plugin import (
    PluginPackageManifest,
    PluginPresentationImageRequest,
)
from tests.support.plugin_package import native_plugin_target


def _manifest() -> dict[str, object]:
    return {
        "manifest_version": 1,
        "package_id": "example.tools",
        "version": "1.0.0",
        "name": "Example tools",
        "target": native_plugin_target("node"),
        "extension_contract_version": 1,
        "plugins": [
            {
                "id": "browser",
                "name": "Browser",
                "instance_scope": "workspace",
                "requires": [
                    {"extension_point": "services", "version": 1},
                    {"extension_point": "skills", "version": 1},
                ],
                "contributes": {
                    "services": [
                        {"service_id": "browser", "service_type": "browser", "protocol": "http"}
                    ],
                    "skills": [{"id": "browser-control", "path": "custom/docs/browser-guide"}],
                },
                "runtime": "node",
                "entrypoint": ["implementations/engine/browser/start.mjs", "--managed"],
                "management_protocol_version": 1,
            }
        ],
    }


def test_plugin_extension_catalog_records_open_points_and_four_statuses() -> None:
    expected_business = {
        "commands": "connected",
        "menus": "connected",
        "keybindings": "connected",
        "configuration": "partial",
        "services": "partial",
        "debuggers": "partial",
        "skills": "connected",
        "channels": "partial",
        "themes": "connected",
        "presentation": "connected",
        "templates": "connected",
        "hooks": "connected",
    }
    assert set(EXTENSION_POINTS) == set(expected_business)
    for point, business in expected_business.items():
        support = EXTENSION_POINTS[point]
        assert support.id == point
        assert support.version == 1
        assert support.infrastructure == "present"
        assert support.business == business
        assert support.plugin == "open"
        assert support.acceptance == "pending"
        assert support.owner_seam


@pytest.fixture
def configured_node_bin(monkeypatch: pytest.MonkeyPatch) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("测试主机没有 Node")
    executable = str(Path(node).resolve(strict=True))
    monkeypatch.setenv("BACKYARD_NODE_BIN", executable)
    return executable


def _write_zip(path: Path, files: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)


def _write_manifest_archive(tmp_path: Path, manifest: dict[str, object]) -> Path:
    archive_path = tmp_path / "candidate.zip"
    _write_zip(archive_path, {
        "plugin.jsonc": json.dumps(manifest).encode(),
        "implementations/engine/browser/start.mjs": b"export {};\n",
        "custom/docs/browser-guide/SKILL.md": (
            b"---\nname: browser-control\ndescription: Browser guidance\n---\n\nUse browser.\n"
        ),
    })
    return archive_path


def _install_manifest(tmp_path: Path, manifest: dict[str, object]) -> None:
    archive_path = _write_manifest_archive(tmp_path, manifest)
    PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize(("names", "message"), [
    (["../outside"], "路径越界"),
    (["/bin/probe"], "相对 POSIX"),
    (["C:/probe"], "路径越界"),
    (["bin\\probe"], "相对 POSIX"),
    (["bin//probe"], "路径越界"),
    (["custom/docs"], "程序文件不存在"),
    (["bin/missing"], "程序文件不存在"),
    (["bin/probe", "bin/probe"], "路径不能重复"),
    (["implementations/engine/browser/start.mjs"], "文件头"),
])
def test_invalid_executable_declaration_is_rejected_before_publication(
    tmp_path: Path, names: list[str], message: str,
) -> None:
    manifest = {**_manifest(), "executables": names}
    archive = _write_manifest_archive(tmp_path, manifest)
    store = PluginPackageStore(tmp_path / "installed")
    for action in (store.inspect_zip, store.install_zip):
        with pytest.raises(ValueError, match=message):
            action(archive)
    assert store.inventory() == []


@pytest.mark.parametrize("link", ["zip", "symlink", "hardlink"])
def test_executable_links_cannot_change_external_file(tmp_path: Path, link: str) -> None:
    archive = _write_manifest_archive(tmp_path, {**_manifest(), "executables": ["probe"]})
    outside = tmp_path / "outside"
    shutil.copyfile(sys.executable, outside)
    before = outside.stat().st_mode
    store = PluginPackageStore(tmp_path / "installed")
    if link == "zip":
        with zipfile.ZipFile(archive, "a") as package:
            info = zipfile.ZipInfo("probe")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            package.writestr(info, "../outside")
        with pytest.raises(ValueError, match="符号链接"):
            store.install_zip(archive)
    else:
        source = tmp_path / "source"
        with zipfile.ZipFile(archive) as package:
            package.extractall(source)
        path = source / "probe"
        if link == "symlink":
            try:
                path.symlink_to(outside)
            except PermissionError as error:
                pytest.skip(f"当前系统不允许创建符号链接: {error}")
        else:
            path.hardlink_to(outside)
        with pytest.raises(ValueError, match="链接"):
            store.install_directory(source)
    assert outside.stat().st_mode == before
    assert store.inventory() == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 归档执行位与暂存权限")
def test_only_declared_program_gets_owner_execute_and_preparation_failure_keeps_old_version(
    tmp_path: Path, configured_node_bin: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = PluginPackageStore(tmp_path / "installed")

    def candidate(version: str) -> Path:
        manifest = {**_manifest(), "version": version, "executables": ["bin/probe"]}
        archive = _write_manifest_archive(tmp_path, manifest)
        with zipfile.ZipFile(archive, "a") as package:
            for name in ("bin/probe", "bin/data"):
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFREG | 0o7777) << 16
                package.writestr(info, Path("/bin/echo").read_bytes())
        return archive

    old = store.install_zip(candidate("1.0.0"))
    assert stat.S_IMODE((old.root / "bin/probe").stat().st_mode) == 0o500
    assert not (old.root / "bin/data").stat().st_mode & 0o7111
    assert store.get("example.tools", "1.0.0").manifest.executables == ["bin/probe"]

    def deny_chmod(path: Path, mode: int) -> None:
        assert path.name == "probe" and path.is_relative_to(store.root) and ".install-" in str(path)
        raise PermissionError("无法准备执行权限")

    monkeypatch.setattr(Path, "chmod", deny_chmod)
    with pytest.raises(PermissionError, match="无法准备执行权限"):
        store.install_zip(candidate("2.0.0"))
    assert store.inventory() == [old]
    assert not list((store.root / "example.tools").glob(".install-*"))


@pytest.mark.parametrize("source_field", ["directory", "archive"])
def test_workspace_entrypoint_requires_current_bundled_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_field: str,
) -> None:
    manifest = {
        "package_id": "example.workspace",
        "version": "1.0.0",
        "name": "Workspace plugin",
        "plugins": [{"id": "workspace", "name": "Workspace plugin", "instance_scope": "workspace",
                     "workspace_host_contract_version": 1, "entrypoint": ["entry.py"], "contributes": {}}],
    }
    files = {"plugin.jsonc": json.dumps(manifest).encode(), "entry.py": b"VALUE = 1\n"}
    source = tmp_path / "bundle"
    store = PluginPackageStore(tmp_path / "installed")
    if source_field == "directory":
        source.mkdir()
        for name, content in files.items():
            (source / name).write_bytes(content)
        install = store.install_directory
    else:
        _write_zip(source, files)
        install = store.install_zip

    with pytest.raises(ValueError, match="只能由当前应用发行装配安装"):
        install(source)
    assert store.inventory() == []
    package = install(source, bundled=True)
    assert "executables" not in package.manifest.model_dump(mode="json")
    if source_field == "archive":
        assert package.digest == hashlib.sha256(source.read_bytes()).hexdigest()
    else:
        expected = hashlib.sha256()
        for name, content in sorted(files.items()):
            for part in (name.encode(), content):
                expected.update(len(part).to_bytes(8, "big") + part)
        assert package.digest == expected.hexdigest()
    runtime_manifest = tmp_path / "runtime-manifest.json"
    runtime_manifest.write_text(json.dumps({"bundled_plugins": [{
        "package_id": "example.workspace", "package_version": "1.0.0", source_field: source.name,
    }]}), encoding="utf-8")
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(runtime_manifest))

    entry = store.workspace_entrypoint("example.workspace", "1.0.0", "workspace")
    assert entry == package.root / "entry.py"
    with pytest.raises(ValueError, match="当前发行清单未选中"):
        store.workspace_entrypoint("example.workspace", "2.0.0", "workspace")
    entry.write_bytes(b"VALUE = 2\n")
    with pytest.raises(ValueError, match="已安装文件偏离"):
        store.workspace_entrypoint("example.workspace", "1.0.0", "workspace")


@pytest.mark.parametrize(
    ("target_mismatch", "message"),
    [
        ("os", "插件目标操作系统不匹配"),
        ("node_abi", "插件 Node 运行时不匹配"),
    ],
)
def test_install_rejects_host_mismatched_runtime_target_before_publish(
    tmp_path: Path,
    configured_node_bin: str,
    target_mismatch: str,
    message: str,
) -> None:
    manifest = _manifest()
    target = dict(manifest["target"])  # type: ignore[arg-type]
    target["node"] = dict(target["node"])  # type: ignore[arg-type]
    manifest["target"] = target
    if target_mismatch == "os":
        target["os"] = "windows" if target["os"] == "linux" else "linux"  # type: ignore[index]
    else:
        target["node"]["abi"] += "-mismatch"  # type: ignore[index]
    archive_path = _write_manifest_archive(tmp_path, manifest)
    installed_root = tmp_path / "installed"
    store = PluginPackageStore(installed_root)

    with pytest.raises(ValueError, match=message):
        store.install_zip(archive_path)

    assert not (installed_root / "example.tools/1.0.0").exists()


def test_nested_declared_entrypoint_and_skill_are_installed_without_directory_discovery(
    tmp_path: Path, configured_node_bin: str,
) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {
        "plugin.jsonc": json.dumps(_manifest()).encode(),
        "implementations/engine/browser/start.mjs": b"export {}\n",
        "custom/docs/browser-guide/SKILL.md": b"---\nname: browser-control\ndescription: Browser guidance\n---\n\nUse browser.\n",
        "custom/docs/browser-guide/examples/action.md": b"example\n",
        "unlisted/stray/plugin.jsonc": b"not another plugin manifest\n",
    })

    installed = PluginPackageStore(tmp_path / "installed").install_zip(archive_path)

    assert installed.manifest.plugins[0].entrypoint == ["implementations/engine/browser/start.mjs", "--managed"]
    assert (installed.root / "implementations/engine/browser/start.mjs").is_file()
    assert (installed.root / "custom/docs/browser-guide/examples/action.md").is_file()
    assert len(installed.manifest.plugins) == 1


@pytest.mark.parametrize(
    ("missing_path", "message"),
    [
        ("implementations/engine/browser/start.mjs", "入口文件不存在"),
        ("custom/docs/browser-guide/SKILL.md", "缺少 SKILL.md"),
    ],
)
def test_nested_declared_files_must_exist(tmp_path: Path, missing_path: str, message: str) -> None:
    archive_path = tmp_path / "package.zip"
    files = {
        "plugin.jsonc": json.dumps(_manifest()).encode(),
        "implementations/engine/browser/start.mjs": b"export {}\n",
        "custom/docs/browser-guide/SKILL.md": b"---\nname: browser-control\ndescription: Browser guidance\n---\n",
    }
    files.pop(missing_path)
    _write_zip(archive_path, files)

    with pytest.raises(ValueError, match=message):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


def test_nested_entrypoint_cannot_escape_package_root(tmp_path: Path) -> None:
    manifest = _manifest()
    plugin = manifest["plugins"][0]  # type: ignore[index]
    plugin["entrypoint"] = ["implementations/../../outside.mjs"]  # type: ignore[index]
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {"plugin.jsonc": json.dumps(manifest).encode()})

    with pytest.raises(ValueError, match="relative POSIX path|越界|相对 POSIX 路径"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize("member", [".. /outside.txt", ".. ./outside.txt", "nested/.. /outside.txt"])
def test_zip_paths_reject_windows_parent_components_with_trailing_spaces_or_dots(
    tmp_path: Path, member: str,
) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {"plugin.jsonc": b"{}", member: b"outside package"})

    with pytest.raises(ValueError, match="空格或点结尾"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize("member", ["CON", "aux.txt", "nested/Lpt¹.log", "conout$.data"])
def test_zip_paths_reject_windows_reserved_device_names(tmp_path: Path, member: str) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {"plugin.jsonc": b"{}", member: b"not portable"})

    with pytest.raises(ValueError, match="Windows 保留设备名"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize("member", ["bad?.txt", "nested/name|data"])
def test_zip_paths_reject_windows_unsupported_filename_characters(tmp_path: Path, member: str) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {"plugin.jsonc": b"{}", member: b"not portable"})

    with pytest.raises(ValueError, match="Windows 不支持的文件名字符"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


def test_zip_paths_reject_windows_case_conflicting_parent_directories(tmp_path: Path) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {
        "plugin.jsonc": b"{}",
        "Foo/first.txt": b"first",
        "foo/second.txt": b"second",
    })

    with pytest.raises(ValueError, match="Windows 大小写折叠后冲突"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


def test_zip_paths_reject_duplicate_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "package.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("plugin.jsonc", b"{}")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("plugin.jsonc", b"{}")

    with pytest.raises(ValueError, match="重复路径"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize(
    "member", [".VENV/python.cfg", ".NPMRC", "private/.NPMRC", ".BACKYARD-PLUGIN.JSON"],
)
def test_zip_paths_reject_case_insensitive_product_private_paths(tmp_path: Path, member: str) -> None:
    archive_path = tmp_path / "package.zip"
    _write_zip(archive_path, {"plugin.jsonc": b"{}", member: b"private"})

    with pytest.raises(ValueError, match="Python 虚拟环境|保留的元数据"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize("relative", [".NPMRC", "private/.NPMRC"])
def test_development_directory_rejects_case_insensitive_npm_credentials_file(
    tmp_path: Path, relative: str,
) -> None:
    source = tmp_path / "development-package"
    config = source / relative
    config.parent.mkdir(parents=True)
    config.write_text("//registry.npmjs.org/:_authToken=private\n", encoding="utf-8")

    with pytest.raises(ValueError, match="npm 凭据配置"):
        PluginPackageStore(tmp_path / "installed").install_directory(source)


def test_development_directory_rejects_windows_case_conflicting_parent_directories(
    tmp_path: Path,
) -> None:
    source = tmp_path / "development-package"
    (source / "Foo").mkdir(parents=True)
    (source / "foo").mkdir()
    (source / "Foo/first.txt").write_text("first", encoding="utf-8")
    (source / "foo/second.txt").write_text("second", encoding="utf-8")

    with pytest.raises(ValueError, match="Windows 大小写折叠后冲突"):
        PluginPackageStore(tmp_path / "installed").install_directory(source)


@pytest.mark.parametrize(("package_id", "version"), [
    ("example.tools.", "1.0.0"),
    ("NUL", "1.0.0"),
    ("example.tools", "1.0.0."),
    ("example.tools", "CON"),
])
def test_package_identity_rejects_windows_aliasing_directory_names(
    tmp_path: Path, package_id: str, version: str,
) -> None:
    manifest = _manifest()
    manifest["package_id"] = package_id
    manifest["version"] = version
    archive_path = _write_manifest_archive(tmp_path, manifest)

    with pytest.raises(ValueError, match="Windows 保留或歧义目录名"):
        PluginPackageStore(tmp_path / "installed").install_zip(archive_path)


@pytest.mark.parametrize(
    ("first_package_id", "first_version", "second_package_id", "second_version"),
    [
        ("Example.Tools", "1.0.0", "example.tools", "2.0.0"),
        ("example.tools", "1.0.0+Build", "example.tools", "1.0.0+build"),
    ],
)
def test_install_rejects_windows_case_aliases_for_package_and_version_directories(
    tmp_path: Path,
    configured_node_bin: str,
    first_package_id: str,
    first_version: str,
    second_package_id: str,
    second_version: str,
) -> None:
    store = PluginPackageStore(tmp_path / "installed")
    first = _manifest()
    first["package_id"] = first_package_id
    first["version"] = first_version
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    first_archive = _write_manifest_archive(first_dir, first)
    store.install_zip(first_archive)

    second = _manifest()
    second["package_id"] = second_package_id
    second["version"] = second_version
    second_dir = tmp_path / "second"
    second_dir.mkdir()
    second_archive = _write_manifest_archive(second_dir, second)
    with pytest.raises(ValueError, match="Windows 上大小写折叠后冲突"):
        store.install_zip(second_archive)

    installed = store.inventory()
    assert [(item.manifest.package_id, item.manifest.version) for item in installed] == [
        (first_package_id, first_version),
    ]


def test_explicit_development_directory_publishes_a_manifest_driven_snapshot(
    tmp_path: Path, configured_node_bin: str,
) -> None:
    source = tmp_path / "development-package"
    (source / "implementations/engine/browser").mkdir(parents=True)
    (source / "custom/docs/browser-guide/examples").mkdir(parents=True)
    (source / "plugin.jsonc").write_text(json.dumps(_manifest()), encoding="utf-8")
    entrypoint = source / "implementations/engine/browser/start.mjs"
    entrypoint.write_text("export const version = 1;\n", encoding="utf-8")
    skill = source / "custom/docs/browser-guide/SKILL.md"
    skill.write_text(
        "---\nname: browser-control\ndescription: Browser guidance\n---\n\nUse browser.\n",
        encoding="utf-8",
    )
    (source / "custom/docs/browser-guide/examples/action.md").write_text("example\n", encoding="utf-8")
    (source / "unlisted/stray").mkdir(parents=True)
    (source / "unlisted/stray/plugin.jsonc").write_text("not another plugin manifest\n", encoding="utf-8")

    installed = PluginPackageStore(tmp_path / "installed").install_directory(source)
    entrypoint.write_text("export const version = 2;\n", encoding="utf-8")

    assert installed.manifest.plugins[0].entrypoint == [
        "implementations/engine/browser/start.mjs", "--managed",
    ]
    assert (installed.root / "implementations/engine/browser/start.mjs").read_text(encoding="utf-8") == (
        "export const version = 1;\n"
    )
    assert (installed.root / "custom/docs/browser-guide/examples/action.md").is_file()
    assert len(installed.manifest.plugins) == 1


def test_install_accepts_typed_plugin_contributions(
    tmp_path: Path, configured_node_bin: str,
) -> None:
    manifest = _manifest()
    plugin = manifest["plugins"][0]  # type: ignore[index]
    plugin["requires"].extend(  # type: ignore[index]
        [
            {"extension_point": "commands", "version": 1},
            {"extension_point": "menus", "version": 1},
            {"extension_point": "keybindings", "version": 1},
            {"extension_point": "configuration", "version": 1},
            {"extension_point": "debuggers", "version": 1},
        ]
    )
    plugin["contributes"].update(  # type: ignore[index]
        {
            "commands": [{
                "id": "browser.open", "title": "Open Browser", "handler": "openBrowser",
                "arguments_schema": {"type": "object"}, "result_schema": {"type": "object"},
            }],
            "menus": [{"id": "browser.open.menu", "location": "editor/context", "command_id": "browser.open"}],
            "keybindings": [{"id": "browser.open.key", "command_id": "browser.open", "key": "ctrl+alt+b"}],
            "configuration": {"type": "object", "properties": {"enabled": {"type": "boolean"}}},
            "debuggers": [{
                "type": "example.debug", "label": "Example", "configuration_schema": {"type": "object"},
                "service_id": "browser", "dap_version": 1,
            }],
        }
    )
    plugin["contributes"]["skills"][0]["tool_bindings"] = [{  # type: ignore[index]
        "tool_id": "browser.inspect", "contract_version": 1, "service_id": "browser",
    }]

    _install_manifest(tmp_path, manifest)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda manifest: manifest["plugins"][0]["requires"].append(
            manifest["plugins"][0]["requires"][0].copy()), "requires 中扩展点不得重复"),
        (lambda manifest: manifest["plugins"][0]["requires"].append(
            {"extension_point": "not_supported", "version": 1}), "未知或未开放"),
        (lambda manifest: manifest["plugins"][0]["requires"][0].update(version=2), "版本不兼容"),
        (lambda manifest: manifest["plugins"][0]["contributes"]["skills"].append(
            {"id": "browser-control", "path": "custom/docs/browser-guide"}), "不得重复"),
        (lambda manifest: manifest["plugins"][0]["requires"].append(
            {"extension_point": "commands", "version": 1}) or manifest["plugins"][0]["contributes"].update({
                "commands": [
                    {"id": "browser.open", "title": "Open", "handler": "open", "arguments_schema": {}, "result_schema": {}},
                    {"id": "browser.open", "title": "Open again", "handler": "open", "arguments_schema": {}, "result_schema": {}},
                ],
            }), "commands 中贡献标识不得重复"),
        (lambda manifest: manifest["plugins"][0]["contributes"]["skills"][0].update({
            "tool_bindings": [
                {"tool_id": "openBrowserPage", "contract_version": 1},
                {"tool_id": "openBrowserPage", "contract_version": 1},
            ],
        }), "tool_bindings 不得重复"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "skills": [{"id": "browser-control", "path": "custom/docs/browser-guide", "tool_bindings": [
                {"tool_id": "browser.inspect", "contract_version": 1, "service_id": "foreign-service"},
            ]}],
        }), "未导出的服务"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "skills": [{"id": "browser-control", "path": "custom/docs/browser-guide", "tool_bindings": [
                {"tool_id": "arbitrary.tool", "contract_version": 1},
            ]}],
        }), "未列入产品批准集合"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "debuggers": [{
                "type": "example.debug", "label": "Example", "configuration_schema": {"type": "object"},
                "service_id": "foreign-service", "dap_version": 1,
            }],
        }) or manifest["plugins"][0]["requires"].append({"extension_point": "debuggers", "version": 1}),
         "必须引用本插件导出的服务"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "commands": [{"id": "browser.open", "title": "Open", "handler": "open", "arguments_schema": {}, "result_schema": {}}],
            "menus": [{"id": "browser.menu", "location": "editor/context", "command_id": "foreign.command"}],
        }) or manifest["plugins"][0]["requires"].extend([
            {"extension_point": "commands", "version": 1},
            {"extension_point": "menus", "version": 1},
        ]), "只能引用本插件命令"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "commands": [{"id": "browser.open", "title": "Open", "handler": "bad handler", "arguments_schema": {}, "result_schema": {}}],
        }) or manifest["plugins"][0]["requires"].append({"extension_point": "commands", "version": 1}), "handler"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "commands": [{"id": "browser.open", "title": "Open", "handler": "open", "arguments_schema": {"type": "not-a-schema-type"}, "result_schema": {}}],
        }) or manifest["plugins"][0]["requires"].append({"extension_point": "commands", "version": 1}), "不是有效 JSON Schema"),
        (lambda manifest: manifest["plugins"][0]["contributes"].update({
            "commands": [{"id": "browser.open", "title": "Open", "handler": "open", "arguments_schema": {}, "result_schema": {},
                          "required_capabilities": ["unknown_permission"]}],
        }) or manifest["plugins"][0]["requires"].append({"extension_point": "commands", "version": 1}), "Extra inputs are not permitted"),
    ],
)
def test_install_rejects_invalid_contribution_contracts(
    tmp_path: Path, mutate: object, message: str,
) -> None:
    manifest = _manifest()
    mutate(manifest)  # type: ignore[operator]

    with pytest.raises(ValueError, match=message):
        _install_manifest(tmp_path, manifest)


def test_installed_manifest_uses_the_same_skill_tool_admission(
    tmp_path: Path, configured_node_bin: str,
) -> None:
    manifest = _manifest()
    manifest["plugins"][0]["contributes"]["skills"][0]["tool_bindings"] = [
        {"tool_id": "openBrowserPage", "contract_version": 1},
    ]
    _install_manifest(tmp_path, manifest)
    store = PluginPackageStore(tmp_path / "installed")
    package, version = "example.tools", "1.0.0"
    installed = store.get(package, version)
    metadata_path = installed.root / ".backyard-plugin.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["manifest"]["plugins"][0]["contributes"]["skills"][0]["tool_bindings"][0]["tool_id"] = "arbitrary.tool"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="未列入产品批准集合"):
        store.get(package, version)


@pytest.fixture
def channel_manifest() -> dict[str, object]:
    manifest = _manifest()
    plugin = manifest["plugins"][0]
    plugin["instance_scope"] = "gateway"
    plugin["contributes"]["services"][0]["service_type"] = "channel"
    plugin["requires"].append({"extension_point": "channels", "version": 1})
    plugin["contributes"]["channels"] = [{
        "id": "browser.chat", "name": "Chat", "service_id": "browser", "contract_version": 1,
        "registration_methods": ["qr", "credentials"], "capabilities": ["direct_text", "group_mention_text"],
        "credential_fields": [{"key": "app_secret", "label": "App Secret", "required": True, "secret": True}],
    }]
    return manifest


def test_install_publishes_gateway_channel_declaration(
    tmp_path: Path, channel_manifest: dict[str, object], configured_node_bin: str,
) -> None:
    _install_manifest(tmp_path, channel_manifest)
    installed = PluginPackageStore(tmp_path / "installed").get("example.tools", "1.0.0")
    assert installed.manifest.plugins[0].contributes.channels[0].id == "browser.chat"


@pytest.mark.parametrize(("field", "value", "message"), [
    ("instance_scope", "workspace", "Gateway 范围"),
    ("runtime", None, "Gateway 范围"),
    ("service_id", "foreign", "本插件导出的服务"),
    ("id", "foreign.chat", "命名空间"),
    ("contract_version", 2, "contract_version"),
    ("registration_methods", ["qr", "qr"], "不得重复"),
    ("capabilities", ["image"], "capabilities"),
])
def test_install_rejects_invalid_channels_before_publication(
    tmp_path: Path, channel_manifest: dict[str, object], field: str, value: object, message: str,
) -> None:
    plugin = channel_manifest["plugins"][0]
    target = plugin if field in {"instance_scope", "runtime"} else plugin["contributes"]["channels"][0]
    target[field] = value
    with pytest.raises(ValueError, match=message):
        _install_manifest(tmp_path, channel_manifest)
    assert not (tmp_path / "installed" / "example.tools" / "1.0.0").exists()


@pytest.fixture
def presentation_archive(tmp_path: Path):
    image = io.BytesIO()
    Image.new("RGB", (16, 16), "green").save(image, format="PNG")

    def write(presentation: dict, *, revision: int = 1, version: str = "1.0.0") -> Path:
        manifest = {
            "package_id": "example.guide", "name": "Guide", "version": version,
            "plugins": [
                {"id": "sibling", "name": "Sibling", "instance_scope": "gateway",
                 "requires": [{"extension_point": "skills", "version": 1}],
                 "contributes": {"skills": [{"id": "guide", "path": "setup"}]}},
                {"id": "show", "name": "Show", "instance_scope": "workspace",
                 "requires": [{"extension_point": "presentation", "version": revision}],
                 "contributes": {"presentation": presentation}},
            ],
        }
        archive = tmp_path / f"{version}.zip"
        _write_zip(archive, {
            "plugin.jsonc": json.dumps(manifest).encode(),
            "icon.png": image.getvalue(),
            "setup/SKILL.md": b"---\nname: guide\ndescription: Guide\n---\n\nConfigure.\n",
        })
        return archive

    return write


def test_presentation_is_declarative_and_image_is_scoped(tmp_path: Path, presentation_archive) -> None:
    store = PluginPackageStore(tmp_path / "installed")
    installed = store.install_zip(presentation_archive({"icon": "icon.png", "examples": ["Try me"]}))
    with pytest.raises(ValueError, match="仅代码插件包"):
        PluginPackageManifest.model_validate({**installed.manifest.model_dump(), "executables": ["icon.png"]})
    plugin = installed.manifest.plugins[1]
    assert plugin.runtime is None and plugin.contributes.presentation.examples == ["Try me"]
    request = PluginPresentationImageRequest(gateway_id="host", package_id="example.guide",
        package_version="1.0.0", plugin_id="show", image="icon.png", digest=installed.digest)
    content, media = store.presentation_image(request)
    assert media == "image/png" and content == (installed.root / "icon.png").read_bytes()
    for change in ({"plugin_id": "sibling"}, {"image": "plugin.jsonc"}):
        with pytest.raises(FileNotFoundError, match="未声明"):
            store.presentation_image(request.model_copy(update=change))
    with pytest.raises(ValueError, match="制品已变化"):
        store.presentation_image(request.model_copy(update={"digest": "different"}))
    store.uninstall(request.package_id, request.package_version)
    with pytest.raises(FileNotFoundError):
        store.presentation_image(request)


@pytest.mark.parametrize(("view", "revision", "reason"), [
    ({"setup_skill_id": "guide"}, 1, "setup_skill_id"),
    ({"service_ids": ["unknown"]}, 1, "service_ids"),
    ({"tool_ids": ["unbound"]}, 1, "tool_ids"),
    ({"channel_ids": ["unknown"]}, 1, "channel_ids"),
    ({"icon": "../icon.png"}, 1, "路径"),
    ({"screenshots": ["https://other/image.png"]}, 1, "路径"),
    ({"screenshots": ["missing.png"]}, 1, "不存在"),
    ({"skill_ids": ["guide", "guide"]}, 1, "不得重复"),
    ({"help_url": "javascript:alert(1)"}, 1, "help_url"),
    ({"summary": "New"}, 2, "版本不兼容"),
])
def test_bad_presentation_rejects_whole_version(tmp_path: Path, presentation_archive, view, revision, reason) -> None:
    store = PluginPackageStore(tmp_path / "installed")
    original = store.install_zip(presentation_archive({"summary": "Original"}))
    with pytest.raises(ValueError, match=reason):
        store.install_zip(presentation_archive(view, revision=revision, version="1.0.1"))
    assert store.get("example.guide", "1.0.0") == original
    assert not (store.root / "example.guide" / "1.0.1").exists()
