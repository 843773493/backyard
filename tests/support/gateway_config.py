"""仓库源码测试的 Gateway 配置前提。"""

import json
import os
from pathlib import Path

from configs.installer import install_user_configuration
from configs.runtime import read_jsonc_object
from tests.harness.python.run_context import observe_test_path


def prepare_test_home(
    backyard_home: Path,
    *,
    force: bool = False,
    workspace_root: Path | None = None,
    gateway_template: bytes | None = None,
) -> Path:
    """只在新建配置或显式重置时建立源码测试的插件基线。"""
    backyard_home = backyard_home.resolve()
    observe_test_path(backyard_home, "workspace")
    config_root = backyard_home / "config"
    installed = install_user_configuration(
        config_root=config_root,
        profile="default",
        project_root=Path.cwd(),
        force=force,
        workspace_root=workspace_root,
    )
    gateway_path = config_root / "gateway.jsonc"
    if gateway_path in installed.created_config_paths:
        if gateway_template is not None:
            gateway_path.write_bytes(gateway_template)
        set_test_workspace_plugin_defaults(gateway_path, [])
    return gateway_path


def set_test_workspace_plugin_defaults(gateway_path: Path, entries: list[dict[str, object]]) -> None:
    source = read_jsonc_object(gateway_path)
    gateway = source.setdefault("settings", {}).setdefault("gateway", {})
    gateway.setdefault("plugins", {})["workspace_defaults"] = {"entries": entries}
    gateway_path.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_source_launcher_manifest(path: Path, *, python_executable: Path) -> Path:
    """为真实 Launcher 写隔离的源码 manifest，插件制品由场景自行准备。"""
    project_root = Path.cwd().resolve()
    manifest = {
        "schema_version": 1,
        "distribution": "source-development",
        "version": json.loads((project_root / "package.json").read_text(encoding="utf-8"))["version"],
        "application_root": str(project_root),
        "python_executable": str(python_executable),
        "config_resources": {
            name: str(project_root / "configs" / f"{name}.jsonc")
            for name in ("gateway_inline", "gateway_schema", "workspace_inline", "workspace_schema")
        },
        "skill_resources": str(project_root / "resources/skills"),
        "bundled_plugins": [],
        "web_assets": None,
        "chromium_executable": os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
        "node": {"source": "launcher", "executable": None},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
