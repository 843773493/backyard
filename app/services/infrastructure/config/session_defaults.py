from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

WORKSPACE_SESSION_DEFAULTS_SCHEMA_VERSION = 3


class SessionDefaults:
    """持久化并解析 Workspace 会话默认 Agent 和模型方案 ID。"""

    def __init__(
        self,
        *,
        workspace_root: Path | None,
        validate_agent_id: Callable[[str | None], str],
        resolve_agent_model_plan_id: Callable[[str | None, str | None], str],
        default_agent_id_provider: Callable[[], str],
    ) -> None:
        self._workspace_root = workspace_root
        self._schema_version = WORKSPACE_SESSION_DEFAULTS_SCHEMA_VERSION
        self._validate_agent_id = validate_agent_id
        self._resolve_agent_model_plan_id = resolve_agent_model_plan_id
        self._default_agent_id_provider = default_agent_id_provider

    def get_workspace_default_agent_id(self) -> str:
        return self.get_workspace_default_agent_override() or self._default_agent_id_provider()

    def get_workspace_default_agent_override(self) -> str | None:
        configured = self.read_workspace_session_defaults().get("default_agent_id")
        if configured is None:
            return None
        if not isinstance(configured, str) or not configured:
            raise TypeError("工作区默认 Agent 必须是非空字符串: artifact=session_defaults")
        try:
            return self._validate_agent_id(configured)
        except ValueError as error:
            raise ValueError("工作区默认 Agent 无效: artifact=session_defaults, field=default_agent_id") from error

    def model_plan_overrides(self, payload: dict[str, object] | None = None) -> dict[str, str]:
        if payload is None:
            payload = self.read_workspace_session_defaults()
        plans = payload.get("model_plan_by_agent", {})
        if not isinstance(plans, dict):
            raise TypeError("工作区默认方案映射必须是对象: artifact=session_defaults, field=model_plan_by_agent")
        if any(not isinstance(plan_id, str) or not plan_id for plan_id in plans.values()):
            raise ValueError("工作区默认方案 ID 无效: artifact=session_defaults, field=model_plan_by_agent")
        return plans

    def get_workspace_default_model_plan_id(self, agent_id: str) -> str:
        plan_id = self.model_plan_overrides().get(self._validate_agent_id(agent_id))
        if plan_id is None:
            return self._resolve_agent_model_plan_id(agent_id, None)
        try:
            return self._resolve_agent_model_plan_id(agent_id, plan_id)
        except ValueError as error:
            raise ValueError("工作区默认方案 ID 无效: artifact=session_defaults, field=model_plan_by_agent") from error

    def set_workspace_default_agent(self, agent_id: str | None) -> None:
        payload = self.read_workspace_session_defaults()
        if agent_id is None:
            payload.pop("default_agent_id", None)
        else:
            payload["default_agent_id"] = self._validate_agent_id(agent_id)
        self.write_workspace_session_defaults(payload)

    def set_workspace_default_model_plan(self, agent_id: str, model_plan_id: str | None) -> None:
        resolved_agent_id = self._validate_agent_id(agent_id)
        payload = self.read_workspace_session_defaults()
        plans = self.model_plan_overrides(payload)
        if model_plan_id is None:
            plans.pop(resolved_agent_id, None)
        else:
            plans[resolved_agent_id] = self._resolve_agent_model_plan_id(resolved_agent_id, model_plan_id)
        payload["model_plan_by_agent"] = plans
        self.write_workspace_session_defaults(payload)

    def resolve_new_session_agent_id(self, agent_id: str | None) -> str:
        if agent_id is not None:
            return self._validate_agent_id(agent_id)
        return self.get_workspace_default_agent_id()

    def workspace_session_defaults_path(self) -> Path:
        if self._workspace_root is None:
            raise RuntimeError("ConfigService 未绑定工作区，无法保存工作区会话默认值")
        return self._workspace_root / ".boxteam" / "settings" / "session_defaults.json"

    def read_workspace_session_defaults(self) -> dict[str, object]:
        if self._workspace_root is None:
            return {
                "schema_version": self._schema_version,
                "model_plan_by_agent": {},
            }
        path = self.workspace_session_defaults_path()
        with self._access("read"):
            if not path.exists():
                return {
                    "schema_version": self._schema_version,
                    "model_plan_by_agent": {},
                }
            payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise TypeError("工作区会话默认值必须是对象: artifact=session_defaults")
        if (
            payload.get("schema_version")
            != self._schema_version
        ):
            raise ValueError("工作区会话默认值版本非法: artifact=session_defaults")
        return payload

    def write_workspace_session_defaults(self, payload: dict[str, object]) -> None:
        path = self.workspace_session_defaults_path()
        persisted = {
            **payload,
            "schema_version": self._schema_version,
        }
        with self._access("write"):
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(persisted, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(path)

    @contextmanager
    def _access(self, stage: str) -> Iterator[None]:
        """存储诊断保留类别、位置与原因链，不发布原生路径或损坏内容。"""
        try:
            yield
        except OSError as error:
            raise type(error)(error.errno, (
                f"artifact=session_defaults, stage={stage}, "
                f"error={type(error).__name__}, errno={error.errno}"
            )) from error
        except json.JSONDecodeError as error:
            raise json.JSONDecodeError(
                f"artifact=session_defaults, stage={stage}, error=JSONDecodeError",
                error.doc, error.pos,
            ) from error
        except UnicodeDecodeError as error:
            raise UnicodeDecodeError(
                error.encoding, error.object, error.start, error.end,
                f"artifact=session_defaults, stage={stage}, error=UnicodeDecodeError",
            ) from error
