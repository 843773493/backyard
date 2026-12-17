from __future__ import annotations

import json

from deepagents.middleware.filesystem import _check_fs_permission
from deepagents.middleware.permissions import FilesystemPermission
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from app.core.resource_uri import parse_resource_uri
from app.schemas.internal_v2.text_mutation import PatchText
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.text_mutation import (
    text_mutation_failure,
)
from app.services.infrastructure.workspace_files.text_owner import (
    WorkspaceTextMutationOwner,
)

APPLY_PATCH_TOOL_NAME = "apply_patch"


class ApplyPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: str = Field(description="要应用的 V4A 文件补丁。")
    explanation: str = Field(description="本次工具调用要实现的目标的简短说明。")
    target: str = Field(default=".", description="固定目录根：工作区相对路径、目标原生绝对路径或 files 资源 URI。")


APPLY_PATCH_DESCRIPTION = """编辑文本文件。不要使用此工具编辑 Jupyter notebook。
apply_patch 使用专用的 V4A diff 格式修改文件。input 必须使用以下结构：

*** Begin Patch
[一个或多个文件操作]
*** End Patch

target 固定一个目录根，默认当前工作区。补丁内部文件名必须相对该根，禁止绝对路径、URI 和越界。
补丁基于执行时的当前文件匹配上下文；上下文不匹配时重新读取并调整补丁，无需提供文件 hash。
每个文件操作必须使用以下一种路径头：
*** Add File: src/new_file.py - 创建文件，后续每一行都必须以 + 开头。
*** Delete File: src/old_file.py - 删除文件，后面不能跟内容。
*** Update File: src/main.py - 更新文件，可紧跟 *** Move to: src/new_main.py。

Update File 由一个或多个 @@ hunk 组成。上下文行以空格开头，删除行以 - 开头，新增行以 + 开头。
默认在修改前后提供三行上下文；上下文不唯一时，在 @@ 后写类、函数或其它定位行；仍不唯一时可以连续使用多个 @@。
不要使用行号。必须保持原文件的缩进风格。一次调用可以包含多个文件操作；整批预检后，逐文件重新读取并匹配当前原件，再原子发布。
结果 files 公布每个 URI 的 published/not_published/not_attempted/unknown 与成功发布的版本，不代表之后的磁盘现态。多文件及移动不保证跨路径事务，失败不自动回滚；部分或未知结果必须重新读取原目标核实，禁止自动重放。"""


def create_apply_patch_tool(*, text_mutations: WorkspaceTextMutationOwner,
                            permissions: list[FilesystemPermission] | None = None) -> BaseTool:
    permission_rules = permissions or []

    def authorize(uri: str) -> None:
        parsed = parse_resource_uri(uri)
        path = "/" + "/".join(parsed.tail_segments[1:])
        if _check_fs_permission(permission_rules, "write", path) == "deny":
            raise ResourceUriResolveError("capability_denied", "补丁文件被当前工具写入规则拒绝")

    def request(input: str, explanation: str, target: str) -> PatchText:
        return PatchText(input=input, explanation=explanation, target=target)

    def failure(error: Exception, explanation: str) -> dict[str, object]:
        result = text_mutation_failure(error)
        result["explanation"] = explanation
        return result

    def apply_patch(input: str, explanation: str, target: str = ".") -> str:
        try:
            result = text_mutations.execute(request(input, explanation, target), authorize=authorize)
        except (OSError, RuntimeError, ValueError) as error:
            result = failure(error, explanation)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    async def async_apply_patch(input: str, explanation: str, target: str = ".") -> str:
        try:
            result = await text_mutations.execute_async(request(input, explanation, target), authorize=authorize)
        except (OSError, RuntimeError, ValueError) as error:
            result = failure(error, explanation)
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    return StructuredTool.from_function(
        func=apply_patch,
        coroutine=async_apply_patch,
        name=APPLY_PATCH_TOOL_NAME,
        metadata={"ui": {"activity": {"running": {"zh-cn": "正在编辑代码", "en": "Editing code"}}}},
        description=APPLY_PATCH_DESCRIPTION,
        args_schema=ApplyPatchInput,
    )
