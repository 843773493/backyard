"""模型可见的 name-only Skill 激活工具。

结果 schema 固定为:status/name/mode/display_uri/revision/content_hash/
append_status/tracked/queued/source_rebound/error。display_uri 只能是 backyard:// 虚拟
资源 URI;结果永远不含物理路径、provider locator、credential 或正文。

snapshot/tracked 从发起调用时已冻结的 Turn/ModelCall SkillCatalog
activation snapshot 解析 exact binding;工具路径零 I/O,不读当前目录,
也不读当前 catalog。untrack 按当前 thread 与受校验逻辑 name 定位唯一
active tracked registration,不解析当前 effective entry,不读 source。
snapshot/tracked 命中同 normalized name 的旧 active registration 且 effective entry
已变时,返回 status=rebound 且 source_rebound=true(不含路径)。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.agents.tool_identity import SKILL_LOAD_NAME
from app.agents.tool_result_text import ToolFailure
from app.services.infrastructure.rollout_context.runtime.context_sources.context_source_manager import (
    ContextSourceManager,
    ContextSourceTrackingStateConflict,
    SkillCatalogSnapshotConflict,
    SkillLoadMode,
)
from app.services.infrastructure.rollout_context.runtime.context_sources.models import (
    SkillCatalogActivationSnapshot,
)


class SkillLoadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, description="要激活的 Skill 名称，不是文件路径。")
    mode: SkillLoadMode = Field(
        default="snapshot",
        description="snapshot（默认）刷新到本次冻结版本并停止已有追踪；tracked 刷新并建立或保持追踪；同版本复用正文仍切换模式。untrack 仅停止追踪，不移除已有内容。",
    )


SKILL_LOAD_TOOL = StructuredTool(
    name=SKILL_LOAD_NAME, args_schema=SkillLoadInput,
    # 由 control_admission 按来源控制变更，独立名称不必等待兄弟结果发布。
    metadata={"backyard_independent_operation": True},
    description="按名称激活尚未在当前上下文生效的 Skill，或显式刷新、切换追踪。正文已生效时直接复用，不因新轮次重复调用。",
)


def _error_result(name: str, mode: str, code: str, message: str) -> str:
    """固定的显式错误结果;不伪造成功,也不泄露 locator/正文。"""
    return json.dumps(
        {
            "status": "error",
            "name": name,
            "mode": mode,
            "display_uri": None,
            "revision": None,
            "content_hash": None,
            "append_status": "none",
            "tracked": False,
            "queued": False,
            "source_rebound": False,
            "error": {"code": code, "message": message},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def create_skill_load_tool(
    manager: ContextSourceManager, *,
    control_admission: Callable[[str, SkillLoadMode], AbstractAsyncContextManager[None]],
    activation_snapshot_resolver: Callable[[str], SkillCatalogActivationSnapshot] | None = None,
) -> BaseTool:
    async def skill_load(name: str, mode: SkillLoadMode = "snapshot") -> str:
        try:
            async with control_admission(name, mode):
                frozen = None if mode == "untrack" or activation_snapshot_resolver is None else activation_snapshot_resolver(name)
                receipt = manager.load_skill(name, mode, activation_snapshot=frozen)
        except KeyError as error:
            return _error_result(name, mode, "skill-not-found", str(error))
        except SkillCatalogSnapshotConflict as error:
            return _error_result(name, mode, error.code, str(error))
        except ContextSourceTrackingStateConflict as error:
            return _error_result(name, mode, error.code, str(error))

        # not_tracked/already_active 是确定性结果状态；error 只在 status=="error" 时非空。
        return json.dumps(
            {
                "status": receipt.status,
                "name": receipt.name,
                "mode": receipt.mode,
                "display_uri": receipt.display_uri,
                "revision": receipt.revision,
                "content_hash": receipt.content_hash,
                "append_status": receipt.append_status,
                "tracked": receipt.tracked,
                "queued": receipt.queued,
                "source_rebound": receipt.source_rebound,
                "error": None,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def execute(name: str, mode: SkillLoadMode = "snapshot"):
        result = await skill_load(name, mode)
        error = json.loads(result)["error"]
        return result, ToolFailure(error["code"], error["message"]) if error else None

    return SKILL_LOAD_TOOL.model_copy(update={"coroutine": execute, "response_format": "content_and_artifact"})


__all__ = ["SkillLoadInput", "create_skill_load_tool"]
