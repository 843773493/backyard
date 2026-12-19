"""ConfigRuntimeAccessorsMixin：ConfigService 的事件游标、agent-runtime 与标量访问器方法族（纯搬迁）。"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any, Literal

from app.domain.context_compaction import CompactionPolicy
from app.domain.session_stop import SessionStopPolicy
from app.services.infrastructure.compaction_policy.models import (
    TrustedCatalogSource,
    parse_trusted_catalog_sources,
)
from app.services.infrastructure.resource_platform.observation.source_update_policy import (
    SourceUpdatePolicy,
)


class ConfigRuntimeAccessorsMixin:
    _get_effective_config: Callable[[], dict[str, Any]]

    def get_llm_request_log_limits(self, task_type: str | None) -> tuple[int, int]:
        active = self.get_active_snapshot()
        retention = active.read_only.get("logging", {}).get("llm_requests", {}).get("retention", {})
        limits = retention.get("by_task_type", {}).get(task_type, {}) if task_type else {}
        records = limits.get("max_records", retention.get("max_records"))
        size = limits.get("max_bytes", retention.get("max_bytes"))
        if type(records) is not int or type(size) is not int or records < 1 or size < 1:
            raise ValueError(
                "Workspace 活动配置缺少有效的 logging.llm_requests.retention；"
                "请在「日志与遥测 → 产品日志与保留」保存条数和字节上限"
            )
        return records, size

    def config_changes(self):
        return self._event_cursor.changes()

    def stream_config_events(self, *, after: int):
        return self._event_cursor.stream(after=after)

    def list_config_events(
        self,
        *,
        after: int = 0,
        limit: int = 100,
    ):
        return self._event_cursor.list_config_events(after=after, limit=limit)

    def claim_config_events_for_consumer(
        self,
        *,
        after: int,
        consumer_id: str,
        limit: int = 100,
    ):
        return self._event_cursor.claim_config_events_for_consumer(
            after=after,
            consumer_id=consumer_id,
            limit=limit,
        )

    def mark_config_event_delivered_for_consumer(
        self,
        *,
        event_id: str,
        consumer_id: str,
    ):
        return self._event_cursor.mark_config_event_delivered_for_consumer(
            event_id=event_id,
            consumer_id=consumer_id,
        )

    def ensure_config_event_cursor(self, *, after: int) -> None:
        self._event_cursor.ensure_config_event_cursor(after=after)

    def get_source_message_grouping(self) -> Literal["aggregate", "separate"]:
        """读取本次准备使用的分组；sealed assembly 不读取当前配置。"""
        value = self._get_effective_config()["context"]["source_messages"]["grouping"]
        if value not in {"aggregate", "separate"}:
            raise ValueError("context.source_messages.grouping 必须是 aggregate 或 separate")
        return value

    def get_compaction_policy(self) -> CompactionPolicy:
        """读取当前冻结快照的策略；在途摘要不重新读取磁盘。"""
        return CompactionPolicy.from_override(self.get_compaction_apply_override())

    def get_browser_recording_max_bytes(self) -> int:
        value = self._read_runtime_value(("browser", "recording_max_bytes"))
        if type(value) is not int:
            raise ValueError("runtime.browser.recording_max_bytes 必须是整数")
        return value

    def get_compaction_apply_override(self) -> float | None:
        return self._get_effective_config()["context"].get("compaction", {}).get("apply_fraction")

    def get_compaction_trusted_catalog_sources(
        self,
    ) -> tuple[TrustedCatalogSource, ...]:
        raw_sources = self._read_runtime_value(
            ("compaction", "catalog", "trusted_sources")
        )
        return parse_trusted_catalog_sources(raw_sources)

    def is_automatic_compaction_enabled(self) -> bool:
        return self._get_effective_config()["ui"]["auto_summarize"]

    def get_bundled_skill_groups(self) -> tuple[str, ...]:
        return tuple(self._get_effective_config()["resources"]["skill_sources"]["bundled_groups"])

    def is_team_contribution_enabled(self) -> bool:
        return self._get_effective_config().get("runtime", {}).get("team", {}).get("enabled", True)

    def get_gateway_skill_update_policy(self) -> SourceUpdatePolicy:
        return SourceUpdatePolicy.model_validate(
            self._get_effective_config()["resources"]["skill_sources"]["gateway_updates"]
        )

    def get_agent_run_timeout_seconds(self) -> float:
        """返回单个 Agent Job 允许无真实进展的最长间隔。"""
        value = self._read_runtime_value(("agent", "run", "timeout_seconds"))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                "runtime.agent.run.timeout_seconds 必须是正数"
            )
        if value <= 0:
            raise ValueError(
                "runtime.agent.run.timeout_seconds 必须大于 0"
            )
        return float(value)

    def get_session_stop_policy(self, profile: Literal["interrupt", "stop"]) -> SessionStopPolicy:
        policy = SessionStopPolicy.model_validate(self._read_runtime_value(("session_stop", profile)))
        if profile == "stop" and policy.jobs == "interrupt":
            raise ValueError("stop 策略的 jobs 必须是 cancel 或 delete")
        return policy

    def _read_runtime_value(self, path: tuple[str, ...]) -> object:
        current: object = self._get_effective_config().get("runtime", {})
        for key in path:
            if not isinstance(current, dict):
                raise ValueError(
                    f"运行时配置路径不是对象: runtime.{'.'.join(path)}"
                )
            if key not in current:
                raise ValueError(
                    f"内置运行时配置缺少参数: runtime.{'.'.join(path)}"
                )
            current = current[key]
        return current

    def get_debug_runtime_config(self) -> dict[str, Any]:
        """返回经过边界校验的源码调试运行时配置。"""
        runtime = self._get_effective_config().get("runtime", {})
        if runtime is None:
            runtime = {}
        if not isinstance(runtime, dict):
            raise ValueError("runtime 配置必须是对象")

        raw_debug = runtime.get("debug", {})
        if raw_debug is None:
            raw_debug = {}
        if not isinstance(raw_debug, dict):
            raise ValueError("runtime.debug 配置必须是对象")

        enabled = raw_debug.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError("runtime.debug.enabled 必须是布尔值")

        allowed_adapters = {"node_inspector", "debugpy", "dap", "vscode"}
        default_adapter = raw_debug.get("default_adapter", "node_inspector")
        if default_adapter not in allowed_adapters:
            raise ValueError(
                "runtime.debug.default_adapter 不受支持: "
                f"{default_adapter!r}"
            )

        command_timeout_seconds = raw_debug.get("command_timeout_seconds", 10)
        if (
            isinstance(command_timeout_seconds, bool)
            or not isinstance(command_timeout_seconds, (int, float))
            or command_timeout_seconds <= 0
        ):
            raise ValueError(
                "runtime.debug.command_timeout_seconds 必须是正数"
            )

        node = self._parse_debug_endpoint_config(
            raw_debug.get("node"),
            namespace="runtime.debug.node",
            host_key="inspector_host",
            port_key="inspector_port",
            default_host="127.0.0.1",
        )
        raw_node = raw_debug.get("node")
        executable = raw_node.get("executable", "") if raw_node is not None else ""
        if not isinstance(executable, str):
            raise ValueError("runtime.debug.node.executable 必须是字符串")
        node["executable"] = executable

        raw_python = raw_debug.get("python")
        if raw_python is None:
            raw_python = {}
        if not isinstance(raw_python, dict):
            raise ValueError("runtime.debug.python 配置必须是对象")
        python_adapter = raw_python.get("adapter", "debugpy")
        if python_adapter != "debugpy":
            raise ValueError(
                "runtime.debug.python.adapter 目前只支持 debugpy"
            )
        python = self._parse_debug_endpoint_config(
            raw_python,
            namespace="runtime.debug.python",
            host_key="debugpy_host",
            port_key="debugpy_port",
            default_host="127.0.0.1",
        )
        python["adapter"] = "debugpy"

        raw_profiles = raw_debug.get("launch_profiles", {})
        if raw_profiles is None:
            raw_profiles = {}
        if not isinstance(raw_profiles, dict):
            raise ValueError("runtime.debug.launch_profiles 配置必须是对象")
        profiles: dict[str, dict[str, Any]] = {}
        for profile_name, raw_profile in raw_profiles.items():
            if not isinstance(profile_name, str) or not profile_name:
                raise ValueError("runtime.debug.launch_profiles 的名称必须是非空字符串")
            if not isinstance(raw_profile, dict):
                raise ValueError(
                    f"runtime.debug.launch_profiles.{profile_name} 必须是对象"
                )
            profile_adapter = raw_profile.get("adapter", default_adapter)
            if profile_adapter not in allowed_adapters:
                raise ValueError(
                    f"runtime.debug.launch_profiles.{profile_name}.adapter 不受支持: "
                    f"{profile_adapter!r}"
                )
            profile_runtime = raw_profile.get(
                "runtime",
                "node" if profile_adapter == "node_inspector" else "",
            )
            if not isinstance(profile_runtime, str) or not profile_runtime.strip():
                raise ValueError(
                    "runtime.debug.launch_profiles."
                    f"{profile_name}.runtime 必须是非空字符串"
                )
            profile_program = raw_profile.get("program", "")
            if not isinstance(profile_program, str):
                raise ValueError(
                    f"runtime.debug.launch_profiles.{profile_name}.program 必须是字符串"
                )
            working_directory = raw_profile.get("working_directory", "")
            if not isinstance(working_directory, str):
                raise ValueError(
                    "runtime.debug.launch_profiles."
                    f"{profile_name}.working_directory 必须是字符串"
                )
            args = raw_profile.get("args", [])
            if not isinstance(args, list) or len(args) > 20 or not all(
                isinstance(argument, str) for argument in args
            ):
                raise ValueError(
                    "runtime.debug.launch_profiles."
                    f"{profile_name}.args 必须是最多 20 个字符串的数组"
                )
            profiles[profile_name] = {
                "adapter": profile_adapter,
                "runtime": profile_runtime,
                "program": profile_program,
                "working_directory": working_directory,
                "args": list(args),
            }

        if not profiles:
            default_runtime = {
                "node_inspector": "node",
                "debugpy": "python",
                "dap": "",
                "vscode": "vscode",
            }[default_adapter]
            profiles["node-default"] = {
                "adapter": default_adapter,
                "runtime": default_runtime,
                "program": "",
                "working_directory": "",
                "args": [],
            }

        return {
            "enabled": enabled,
            "default_adapter": default_adapter,
            "command_timeout_seconds": float(command_timeout_seconds),
            "node": node,
            "python": python,
            "launch_profiles": profiles,
        }

    @staticmethod
    def _parse_debug_endpoint_config(
        raw_value: object,
        *,
        namespace: str,
        host_key: str,
        port_key: str,
        default_host: str,
    ) -> dict[str, Any]:
        if raw_value is None:
            raw_value = {}
        if not isinstance(raw_value, dict):
            raise ValueError(f"{namespace} 配置必须是对象")
        host = raw_value.get(host_key, default_host)
        if not isinstance(host, str) or not host.strip():
            raise ValueError(f"{namespace}.{host_key} 必须是非空字符串")
        if host not in {"127.0.0.1", "localhost", "::1", "[::1]"}:
            raise ValueError(
                f"{namespace}.{host_key} 必须是 loopback 地址，实际值: {host!r}"
            )
        port = raw_value.get(port_key, 0)
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 0 <= port <= 65535
        ):
            raise ValueError(
                f"{namespace}.{port_key} 必须是 0-65535 的整数"
            )
        return {host_key: host, port_key: port}

    def get_gateway_connection_url(self) -> str:
        # Launcher 绑定的地址属于当前实例，配置默认地址不能把回调发到另一套 Gateway。
        value = os.environ.get("BOXTEAM_GATEWAY_URL")
        if value is None:
            value = self._read_runtime_value(("gateway", "connection", "url"))
        if not isinstance(value, str) or not value.strip():
            raise ValueError("runtime.gateway.connection.url 必须是非空字符串")
        return value

    def get_gateway_connection_timeout_seconds(self) -> float:
        value = self._read_runtime_value(
            ("gateway", "connection", "timeout_seconds")
        )
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(
                "runtime.gateway.connection.timeout_seconds 必须是正数"
            )
        return float(value)

    def get_workspace_file_default_limit(self) -> int:
        value = self._read_runtime_value(
            ("workspace", "files", "list", "default_limit")
        )
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 1
            or value > 1000
        ):
            raise ValueError(
                "runtime.workspace.files.list.default_limit 必须是 1-1000 的整数"
            )
        return value

    def get_workspace_preview_max_bytes(self) -> int:
        value = self._read_runtime_value(("workspace", "files", "preview", "max_bytes"))
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(
                "runtime.workspace.files.preview.max_bytes 必须是正整数"
            )
        return value

    def get_workspace_preview_binary_sample_bytes(self) -> int:
        value = self._read_runtime_value(
            ("workspace", "files", "preview", "binary_sample_bytes")
        )
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(
                "runtime.workspace.files.preview.binary_sample_bytes 必须是正整数"
            )
        return value

    def get_trace_stream_heartbeat_interval_seconds(self) -> float:
        value = self._read_runtime_value(
            ("events", "trace_stream", "heartbeat_interval_seconds")
        )
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError(
                "runtime.events.trace_stream.heartbeat_interval_seconds 必须是正数"
            )
        return float(value)


__all__ = ["ConfigRuntimeAccessorsMixin"]
