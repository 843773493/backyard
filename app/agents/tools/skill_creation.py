from __future__ import annotations

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field

from app.agents.custom_tools import CustomToolFactoryContext
from app.agents.workspace_filesystem_tools import (
    require_workspace_file_write_permission,
)
from app.core.resource_uri import parse_resource_uri
from app.domain.skill_frontmatter import (
    SKILL_DESCRIPTION_MAX_LENGTH,
    SKILL_NAME_MAX_LENGTH,
    SKILL_NAME_PATTERN,
    SkillFrontmatterError,
    parse_skill_frontmatter,
)
from app.schemas.internal_v2.text_mutation import PatchText
from app.services.infrastructure.resource_platform.virtual_resources.resolver import (
    ResourceUriResolveError,
)
from app.services.infrastructure.workspace_files.text_mutation import (
    text_mutation_failure,
)


class CreateSkillInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=SKILL_NAME_MAX_LENGTH, pattern=SKILL_NAME_PATTERN.pattern, description="Skill 名称，也是目录名。")
    description: str = Field(
        min_length=1, max_length=SKILL_DESCRIPTION_MAX_LENGTH,
        description="用于发现和选择 Skill 的单行描述，说明何时使用。",
    )
    instructions: str = Field(min_length=1, description="完整 Markdown 正文，省略 frontmatter。")


def create_skill_tool(context: CustomToolFactoryContext) -> BaseTool:
    async def create_skill(name: str, description: str, instructions: str) -> dict[str, object]:
        if context.invocation_context.thread_binding is None or context.text_mutations is None:
            raise RuntimeError("创建 Skill 缺少当前 Thread 或工作区文本修改 owner")
        if description.splitlines() != [description]:
            raise ToolException("Skill description 必须为单行")
        if not instructions.strip():
            raise ToolException("Skill 正文不能为空")
        content = f"---\nname: {name}\ndescription: {description}\n---\n\n{instructions}"
        try:
            parse_skill_frontmatter(content)
        except SkillFrontmatterError as error:
            raise ToolException(str(error)) from error
        target_parts = (".bkyd", "skills", name, "SKILL.md")

        def authorize(uri: str, native_path: str | None) -> None:
            target = parse_resource_uri(uri)
            if target.tail_segments[1:] != target_parts:
                raise ResourceUriResolveError("capability_denied", "Skill 必须发布到目录使用的固定路径")
            require_workspace_file_write_permission(target, context.filesystem_permissions, native_path)

        # 普通补丁发布从工作区根创建文件和缺失的父目录，复用它的原子发布及冲突回执。
        lines = "\n".join(f"+{line}" for line in content.split("\n"))
        patch = f"*** Begin Patch\n*** Add File: {'/'.join(target_parts)}\n{lines}\n*** End Patch"
        try:
            return await context.text_mutations.execute_async(
                PatchText(target=".", input=patch, explanation=f"创建 Skill：{name}"), authorize=authorize,
            )
        except (OSError, RuntimeError, ValueError) as error:
            return text_mutation_failure(error)

    return StructuredTool.from_function(
        coroutine=create_skill, name="create_skill", args_schema=CreateSkillInput,
        description="校验并在当前工作区创建 .bkyd/skills/<name>/SKILL.md，已存在时拒绝覆盖。"
                    "新建或改进 Skill 前先加载 skill-creator；修改现有 Skill 使用普通文件工具。"
                    "返回文件发布回执，发现与加载由原 Skill 目录负责。",
    )
