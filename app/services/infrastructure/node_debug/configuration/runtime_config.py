from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True, slots=True)
class NodeDebugNodeRuntimeConfig:
    inspector_host: str
    inspector_port: int
    executable: str


@dataclass(frozen=True, slots=True)
class PythonRuntimeConfig:
    debugpy_host: str
    debugpy_port: int
    executable: str


def script_runtime(path: str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix == ".py":
        return "python"
    if suffix in {".js", ".mjs", ".cjs"}:
        return "node"
    raise ValueError("源码调试只支持 .js、.mjs、.cjs 和 .py 文件")


@dataclass(frozen=True, slots=True)
class NodeDebugLaunchProfileConfig:
    adapter: str
    runtime: str
    program: str
    working_directory: str
    args: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class NodeDebugRuntimeConfig:
    enabled: bool
    default_adapter: str
    command_timeout_seconds: float
    node: NodeDebugNodeRuntimeConfig
    python: PythonRuntimeConfig
    launch_profiles: dict[str, NodeDebugLaunchProfileConfig]

    @classmethod
    def from_mapping(cls, value: object) -> NodeDebugRuntimeConfig:
        if not isinstance(value, Mapping):
            raise TypeError("runtime.debug 配置无效")
        enabled = value.get("enabled")
        default_adapter = value.get("default_adapter")
        timeout = value.get("command_timeout_seconds")
        if not isinstance(enabled, bool):
            raise TypeError("runtime.debug.enabled 配置无效")
        if not isinstance(default_adapter, str):
            raise TypeError("runtime.debug.default_adapter 配置无效")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("runtime.debug.command_timeout_seconds 配置无效")
        node = _node_config(value.get("node"))
        raw_profiles = value.get("launch_profiles")
        if not isinstance(raw_profiles, Mapping):
            raise TypeError("runtime.debug.launch_profiles 配置无效")
        profiles = parse_launch_profile_configs(raw_profiles)
        return cls(
            enabled=enabled,
            default_adapter=default_adapter,
            command_timeout_seconds=float(timeout),
            node=node,
            python=_python_config(value.get("python")),
            launch_profiles=profiles,
        )

    def supports(self, profile: NodeDebugLaunchProfileConfig) -> bool:
        return self.enabled and (
            (profile.adapter, profile.runtime) == ("node_inspector", "node")
            or ((profile.adapter, profile.runtime) == ("debugpy", "python")
                and self.python.debugpy_host in {"127.0.0.1", "localhost"}
                and self.python.debugpy_port == 0)
        )

    def resolve_profile(
        self, requested_name: str | None, path: str | None = None,
    ) -> tuple[str, NodeDebugLaunchProfileConfig]:
        if not self.enabled:
            raise RuntimeError("源码调试能力未启用: runtime.debug.enabled=false")
        if requested_name:
            name = requested_name
        elif path:
            name = f"{script_runtime(path)}-default"
        else:
            candidates = [key for key, profile in self.launch_profiles.items()
                          if profile.program and self.supports(profile)]
            preferred = [key for key in candidates if self.launch_profiles[key].adapter == self.default_adapter]
            matches = preferred or candidates
            if len(matches) > 1:
                raise ValueError("多个调试模板提供 program，请显式指定 configurationName")
            default_name = "python-default" if self.default_adapter == "debugpy" else "node-default"
            name = matches[0] if matches else default_name
        profile = self.launch_profiles.get(name)
        if profile is None:
            raise TypeError(f"调试启动配置不存在: {name}")
        source = f"runtime.debug.launch_profiles.{name}"
        if not self.supports(profile):
            if profile.adapter == "debugpy" and profile.runtime == "python":
                raise ValueError("runtime.debug.python 不支持该端点，请使用 debugpy_host=127.0.0.1，debugpy_port=0")
            raise ValueError(f"{source} 不支持 adapter={profile.adapter}, runtime={profile.runtime}")
        program = path or profile.program
        if program and script_runtime(program) != profile.runtime:
            raise ValueError(f"{source} 的 {profile.adapter} 不支持目标文件: {program}")
        return name, profile

    def executable(self, runtime: str, workspace_root: Path) -> str:
        configured = self.python.executable if runtime == "python" else self.node.executable
        if not configured or (runtime == "node" and configured == "node"):
            return "" if runtime == "python" else "node"
        # 仅拼接目标根目录，展开符号链接会使虚拟环境丢失自身前缀。
        path = workspace_root / configured
        if not path.is_absolute():
            raise ValueError(f"runtime.debug.{runtime}.executable 无法按目标工作区解析: {configured}")
        return str(path)


def _python_config(value: object) -> PythonRuntimeConfig:
    if not isinstance(value, Mapping):
        raise TypeError("runtime.debug.python 配置无效")
    host = value.get("debugpy_host")
    port = value.get("debugpy_port")
    executable = value.get("executable")
    if not isinstance(host, str) or not isinstance(executable, str) or type(port) is not int:
        raise TypeError("runtime.debug.python 配置字段无效")
    return PythonRuntimeConfig(host, port, executable)


def _node_config(value: object) -> NodeDebugNodeRuntimeConfig:
    if not isinstance(value, Mapping):
        raise TypeError("runtime.debug.node 配置无效")
    host = value.get("inspector_host")
    port = value.get("inspector_port")
    executable = value.get("executable")
    if not isinstance(host, str) or not isinstance(executable, str):
        raise TypeError("runtime.debug.node 配置字段无效")
    if isinstance(port, bool) or not isinstance(port, int):
        raise TypeError("runtime.debug.node.inspector_port 配置无效")
    return NodeDebugNodeRuntimeConfig(
        inspector_host=host,
        inspector_port=port,
        executable=executable,
    )


def parse_launch_profile_configs(
    value: object,
    *,
    fill_defaults: bool = False,
) -> dict[str, NodeDebugLaunchProfileConfig]:
    if not isinstance(value, Mapping):
        raise TypeError("runtime.debug.launch_profiles 配置无效")
    profiles: dict[str, NodeDebugLaunchProfileConfig] = {}
    for name, raw_profile in value.items():
        if not isinstance(name, str) or not name:
            raise TypeError("runtime.debug.launch_profiles 名称无效")
        if not isinstance(raw_profile, Mapping):
            raise TypeError(f"runtime.debug.launch_profiles.{name} 配置无效")
        profiles[name] = _profile_config(
            name,
            raw_profile,
            fill_defaults=fill_defaults,
        )
    return profiles


def _profile_config(
    name: str,
    value: Mapping[object, object],
    *,
    fill_defaults: bool,
) -> NodeDebugLaunchProfileConfig:
    adapter = value.get("adapter")
    runtime = value.get("runtime")
    program = value.get("program")
    working_directory = value.get("working_directory")
    args = value.get("args")
    if fill_defaults:
        program = "" if program is None else program
        working_directory = "" if working_directory is None else working_directory
        args = [] if args is None else args
    if (
        not isinstance(adapter, str)
        or not isinstance(runtime, str)
        or not isinstance(program, str)
    ):
        raise TypeError(f"runtime.debug.launch_profiles.{name} 字段无效")
    if not isinstance(working_directory, str):
        raise TypeError(f"runtime.debug.launch_profiles.{name}.working_directory 无效")
    if not isinstance(args, list) or not all(isinstance(argument, str) for argument in args):
        raise TypeError(f"runtime.debug.launch_profiles.{name}.args 无效")
    return NodeDebugLaunchProfileConfig(
        adapter=adapter,
        runtime=runtime,
        program=program,
        working_directory=working_directory,
        args=list(args),
    )


__all__ = [
    "NodeDebugLaunchProfileConfig",
    "NodeDebugNodeRuntimeConfig",
    "NodeDebugRuntimeConfig",
    "parse_launch_profile_configs",
]
