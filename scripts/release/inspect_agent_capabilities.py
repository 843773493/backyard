"""从固定候选核对 Agent 能力，按需校验装配后的应用组件。"""

import hashlib
import json
import os
import re
import runpy
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import commentjson
from jsonschema import Draft202012Validator, ValidationError


def read_jsonc(path: Path):
    return commentjson.loads(path.read_text(encoding="utf-8"))


def constraints(value, *, field_map=False):
    if isinstance(value, list):
        return [constraints(item) for item in value]
    if isinstance(value, dict):
        # properties 里的 description、title 是实际参数名，不能当作 Schema 注解移除。
        return {
            key: constraints(item, field_map=not field_map and key in {"properties", "patternProperties", "$defs"})
            for key, item in value.items() if field_map or key not in {"title", "description"}
        }
    return value


def inspect_sources():
    from app.agents.custom_tools import load_custom_tool_factory
    from app.agents.policy.custom_tool_spec import resolve_agent_custom_tool_specs
    from app.agents.policy.tool_capability import (
        ToolPolicyResolver,
        metadata_for_custom_tool,
    )
    from app.agents.policy.tool_policy import (
        build_agent_tool_universe,
        resolve_tool_policy,
    )
    from app.domain.skill_frontmatter import parse_skill_frontmatter
    from app.gateway.plugins.extension_points import validate_plugin_admission
    from app.schemas.gateway.service_plugin import ServicePluginManifest
    from configs.runtime import read_jsonc_object

    errors = []
    skills = {}
    packages = {}
    defaults = {}
    schemas = {}
    for domain in ("gateway", "workspace"):
        schema = schemas[domain] = read_jsonc_object(Path.cwd() / f"configs/{domain}_schema.jsonc")
        defaults[domain] = read_jsonc_object(Path.cwd() / f"configs/{domain}_inline.jsonc")
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(defaults[domain])
    workspace = defaults["workspace"]["settings"]["workspace"]
    groups = set(workspace["resources"]["skill_sources"]["bundled_groups"])
    tools = workspace["agents"][workspace["default_agent"]]["tools"]
    specs = {spec.name: spec for spec in resolve_agent_custom_tool_specs(tools["custom"])}
    policy = resolve_tool_policy(
        universe_names=build_agent_tool_universe(extension_names=specs),
        extension_names=specs,
        allowlist=tools["allowlist"],
        denylist=tools["denylist"],
    )
    resolver = ToolPolicyResolver(**workspace["tooling"])
    policies = {name: resolver.resolve(metadata_for_custom_tool(spec)) for name, spec in specs.items()}
    enabled = {name for name, rule in policies.items() if name in policy.enabled_names and rule.model_discoverable}
    web_test = runpy.run_path("tests/unit/agents/tools/test_web_tools.py")["test_skill_parameter_contract_matches_live_tool_schema"]
    tool_contracts = {}
    tool_inputs = {}

    def check(skill: Path, bindings=None):
        source = skill.as_posix()
        content = skill.read_text(encoding="utf-8")
        header = parse_skill_frontmatter(content)
        if header.name != skill.parts[-2]:
            raise ValueError(f"{source} 名称与目录不一致")
        refs = {item.strip() for line in re.findall(r"^allowed-tools: (.*)$", content[:header.body_offset], re.MULTILINE)
                for item in line.split(",")}
        refs.update(re.findall(r'"tool_name"\s*:\s*"([^"]+)"', content))
        refs.update(re.findall(r'\btool_id\s*=\s*["\']([a-zA-Z][\w.-]+)["\']', content))
        if bindings is None:
            refs.update(name for name, spec in specs.items() if header.name in spec.skills)
        else:
            if unbound := refs - bindings.keys():
                errors.append({"source": source, "message": f"未绑定工具 {sorted(unbound)}"})
            refs.update(bindings)
        service_tools = {name for name, service in (bindings or {}).items() if service is not None and name not in specs}
        if missing := refs - enabled - service_tools:
            errors.append({"source": source, "message": f"工具不存在或策略禁止 {sorted(missing)}"})
        skills[source] = sorted(refs)
        for block in re.findall(r"```json\s*\n(.*?)\n```", content, re.DOTALL):
            item = json.loads(block)
            if not isinstance(item, dict) or "tool_name" not in item:
                continue
            name = item["tool_name"]
            if "arguments_schema" not in item:
                if name in tool_inputs:
                    from app.services.infrastructure.config.assisted_settings import (
                        field_edits,
                    )
                    from app.services.infrastructure.config.setting_fields import (
                        field_root,
                        field_schema,
                        parts,
                    )

                    arguments = item.get("arguments")
                    model = tool_inputs[name]
                    try:
                        Draft202012Validator(model.model_json_schema()).validate(arguments)
                        request = model.model_validate(arguments)
                    except (ValidationError, ValueError):
                        errors.append({"source": source, "message": f"{name} 参数约束与当前调用示例不一致"})
                        continue
                    scope = request.target.scope if getattr(request, "target", None) else "workspace"
                    try:
                        if name == "preview_settings" and (request.fields or request.remove):
                            field_edits(request, schemas[scope], scope)
                        if name == "read_settings" and request.domain == "field":
                            field_schema(field_root(schemas[scope], scope), parts(request.identity))
                    except (ValueError, KeyError):
                        errors.append({"source": source, "message": f"{name} 字段已失效或需要使用专用入口"})
                continue
            documented = item["arguments_schema"]
            Draft202012Validator.check_schema(documented)
            if name in service_tools:
                raise ValueError(f"{source} 无法核对插件服务动态提供的工具参数: {name}")
            if name not in enabled:
                continue
            if name in ("web_search", "fetch_webpage"):
                web_test(name)
            if tool_contracts[name] != constraints(documented):
                errors.append({"source": source, "message": f"{name} 参数约束与 {specs[name].factory_path} 不一致"})

    project_skills = Path("resources/skills")
    for name in sorted(enabled):
        spec = specs[name]
        tool = load_custom_tool_factory(spec.factory_path)(MagicMock(tool_options=spec.options))
        if tool.name != name:
            raise ValueError(f"{spec.factory_path} 工具身份应为 {name}，实际为 {tool.name}")
        tool_inputs[name] = tool.get_input_schema()
        tool_contracts[name] = constraints(tool_inputs[name].model_json_schema())
    for group in sorted(groups | {group for spec in specs.values() for group in spec.skills}):
        if group not in groups or not (project_skills / group / "SKILL.md").is_file():
            errors.append({"source": "configs/workspace_inline.jsonc", "message": f"默认组缺少发行 Skill {group}"})
    for skill in sorted(project_skills.glob("*/SKILL.md")):
        check(skill)
    builds = json.loads(Path("packaging/runtime/bundled-plugin-builds.json").read_bytes())
    for name in sorted(builds):
        file = Path("plugins") / name / "plugin.jsonc"
        package = read_jsonc(file)
        package["plugins"] = [ServicePluginManifest.model_validate(plugin) for plugin in package["plugins"]]
        packages[name] = package
        for plugin in package["plugins"]:
            validate_plugin_admission(plugin)
            for skill in plugin.contributes.skills:
                check(file.parent / skill.path / "SKILL.md", {item.tool_id: item.service_id for item in skill.tool_bindings})
    coverage = {
        "skills": skills,
        "plugins": {name: {"id": package["package_id"], "registration": builds[name]["registration"]}
                    for name, package in packages.items()},
        "tools": {name: {"factory": specs[name].factory_path, "approval_required": policies[name].confirmation_required,
                         "arguments_schema": tool_contracts[name]} for name in sorted(enabled)},
        "errors": errors,
    }
    return builds, packages, defaults, coverage


def plugin_contract(plugins):
    # 主题资源与目标运行时允许在装配阶段补全；用户可调用声明和 Agent 绑定须与候选一致。
    return [plugin.model_dump(mode="json", include={
        "id": True, "requires": True, "instance_scope": True, "workspace_host_contract_version": True,
        "contributes": {"skills", "services", "configuration", "commands", "hooks", "channels", "templates"},
    }) for plugin in plugins]


def same_resource(actual: bytes, source: Path) -> bool:
    expected = source.read_bytes()
    if source.suffix in {".md", ".jsonc"}:
        return actual.replace(b"\r\n", b"\n") == expected.replace(b"\r\n", b"\n")
    return actual == expected


def inspect_component(root: Path, target: str, component: Path, builds, packages, defaults):
    from app.gateway.plugins.packages import PluginPackageStore

    expected = {}
    for source in sorted(Path("resources/skills").rglob("*")):
        if source.is_file() and source.name != "AGENTS.md":
            expected[f"application/{source.as_posix()}"] = source
    for name in builds:
        expected[f"application/resources/plugins/{name}.zip"] = None
    for name in ("gateway_inline", "workspace_inline", "gateway_schema", "workspace_schema"):
        expected[f"application/configs/{name}.jsonc"] = Path(f"configs/{name}.jsonc")
    expected["runtime-manifest.json"] = None
    unpacked = root / "assembled"
    unpacked.mkdir()
    prefix = "runtime/" if target == "windows-x64" else ""
    seen = set()
    with tarfile.open(component, "r|gz") as tar:
        for member in tar:
            relative = member.name.removeprefix(prefix) if member.name.startswith(prefix) else None
            if relative not in expected:
                if relative and re.fullmatch(r"application/resources/(plugins/[^/]+\.zip|skills/.+/SKILL\.md)", relative):
                    raise ValueError(f"组件包含未登记的发行资源: {relative}")
                continue
            if not member.isfile() or relative in seen:
                raise ValueError(f"组件包含重复或非普通文件资源: {relative}")
            seen.add(relative)
            with tar.extractfile(member) as stream:
                if relative == "application/configs/gateway_inline.jsonc":
                    gateway = commentjson.loads(stream.read().decode("utf-8"))
                elif expected[relative] is not None:
                    if not same_resource(stream.read(), expected[relative]):
                        raise ValueError(f"发行资源与候选不一致: {relative}")
                else:
                    with (unpacked / Path(relative).name).open("xb") as output:
                        shutil.copyfileobj(stream, output)
    if missing := expected.keys() - seen:
        raise ValueError(f"组件缺少发行资源: {sorted(missing)}")
    runtime = json.loads((unpacked / "runtime-manifest.json").read_bytes())
    if runtime["application_root"] != "application" or runtime["skill_resources"] != "application/resources/skills":
        raise ValueError("运行时清单的应用与 Skill 资源根不符合发行布局")
    expected_configs = {name: f"application/configs/{name}.jsonc"
                        for name in ("gateway_inline", "workspace_inline", "gateway_schema", "workspace_schema")}
    if runtime["config_resources"] != expected_configs:
        raise ValueError("运行时清单的配置资源与候选布局不一致")
    store = PluginPackageStore(root / "inventory")
    default_plugins = []
    optional_plugins = []
    for name, build in builds.items():
        path = unpacked / (name + ".zip")
        package, digest = store.inspect_zip(path)
        source = packages[name]
        if (package.package_id != source["package_id"] or package.extension_contract_version != source["extension_contract_version"]
                or not re.fullmatch(re.escape(source["version"]) + r"[.+]bundle\.[0-9a-f]{32}", package.version)
                or plugin_contract(package.plugins) != plugin_contract(source["plugins"])):
            raise ValueError(f"{name} 发行插件身份或能力声明与候选不符")
        if package.target and (package.target.os, package.target.architecture) != (target.split("-")[0], target.split("-")[-1]):
            raise ValueError(f"{name} 发行插件目标不符")
        with zipfile.ZipFile(path) as archive:
            for plugin in source["plugins"]:
                for skill in plugin.contributes.skills:
                    relative = skill.path + "/SKILL.md"
                    if not same_resource(archive.read(relative), Path("plugins") / name / relative):
                        raise ValueError(f"{name}/{relative} 发行 Skill 与候选不一致")
        archive = f"application/resources/plugins/{name}.zip"
        if build["registration"] == "default":
            default_plugins.append({"archive": archive, "package_id": package.package_id, "package_version": package.version})
        if build["registration"] == "optional":
            optional_plugins.append({"archive": archive, "digest": "sha256:" + digest})
    if runtime["bundled_plugins"] != default_plugins or runtime["optional_plugins"] != optional_plugins:
        raise ValueError("运行时清单的随附插件登记与发行制品不一致")
    bundled_versions = {item["package_id"]: item["package_version"] for item in default_plugins}
    entries = defaults["gateway"]["settings"]["gateway"]["plugins"]["workspace_defaults"]["entries"]
    for entry in entries:
        if entry["package_id"] in bundled_versions and entry["package_version"] != "@bundled":
            entry["package_version"] = bundled_versions[entry["package_id"]]
    if gateway != defaults["gateway"]:
        raise ValueError("发行 Gateway 默认配置除随附插件版本外与候选不一致")


if __name__ == "__main__":
    checkout = Path(sys.argv[2])
    sys.path[:0] = [str(checkout), str(checkout / "sdk/python/src"), str(checkout / "packages/process-runtime/bindings/python")]
    os.chdir(checkout)
    builds, packages, defaults, coverage = inspect_sources()
    if sys.argv[4]:
        archive = Path(sys.argv[4])
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != sys.argv[5]:
            raise ValueError(f"{archive} 发行组件不符合清单")
        inspect_component(checkout, sys.argv[3], archive, builds, packages, defaults)
        coverage["application_archive_sha256"] = digest
    print(json.dumps(coverage))
