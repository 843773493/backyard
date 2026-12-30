"""Gateway 与 Workspace 共用的已解析配置节点投影。"""

from pydantic import BaseModel

from app.core.config_sources import ConfigSourceURI


class ConfigNodeInspectionDTO(BaseModel):
    node_id: str
    parent_id: str | None
    source_key: str
    source_uri: ConfigSourceURI
    definition_path: str
    reference: str


class ConfigFieldMatchDTO(BaseModel):
    id: str
    name: str
    match: str
    evidence: str
    writable: bool
    definition_path: str | None = None
    rank: int
    installation_id: str | None = None


class ConfigFieldPageDTO(BaseModel):
    gateway_id: str
    workspace_id: str | None = None
    source_key: str
    items: list[ConfigFieldMatchDTO]
    next_offset: int | None = None
    revision: str
