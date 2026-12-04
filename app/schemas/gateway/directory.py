from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, PlainSerializer

from app.core.resource_uri import parse_resource_uri


def _directory_uri(value: str) -> str:
    parsed = parse_resource_uri(value)
    if parsed.scope != "gateway" or parsed.kind != "files" or parsed.gateway_authority is not None:
        raise ValueError("目录选择回执必须是原生 Gateway 目录 URI")
    return parsed.display_uri


DirectoryUri = Annotated[str, AfterValidator(_directory_uri), PlainSerializer(_directory_uri)]


class GatewayDirectoryEntryDTO(BaseModel):
    name: str
    path: DirectoryUri = Field(description="目标 Gateway 的原生目录资源 URI")


class GatewayMissingDirectoryDTO(BaseModel):
    path: DirectoryUri
    display_path: str


class GatewayDirectoryListDTO(BaseModel):
    name: str
    path: DirectoryUri = Field(description="当前可浏览目录的 URI")
    parent_path: DirectoryUri | None = None
    home_path: DirectoryUri
    entries: list[GatewayDirectoryEntryDTO] = Field(default_factory=list)
    volumes: list[GatewayDirectoryEntryDTO] = Field(default_factory=list)
    truncated: bool = False
    limit: int
    display_path: str | None = Field(default=None, description="工作区选择地址栏使用的可编辑地址")
    missing: GatewayMissingDirectoryDTO | None = Field(default=None, description="尚不存在的工作区选择目标")
