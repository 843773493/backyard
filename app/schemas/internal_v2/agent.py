from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .model_reference import ModelReferenceDTO

ModelPlanId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")]
VoiceModelStatus = Literal["available", "unknown", "unsupported"]


class VoiceModelCapabilitiesDTO(BaseModel):
    mode: str | None = None
    supported_endpoints: list[str] = Field(default_factory=list)
    sources: dict[str, Literal["provider", "litellm"]] = Field(default_factory=dict)
    transcription_status: VoiceModelStatus
    realtime_status: VoiceModelStatus
    coding: bool
    transcription_reason: str | None = None
    realtime_reason: str | None = None


class ConfiguredModelDTO(BaseModel):
    model_ref: ModelReferenceDTO
    model: str
    name: str | None = None
    provider_name: str | None = None
    voice: VoiceModelCapabilitiesDTO | None = None


class ModelPlanDTO(BaseModel):
    model_plan_id: ModelPlanId
    name: str
    primary: ConfiguredModelDTO
    fallbacks: list[ConfiguredModelDTO]


class ModelPlansDTO(BaseModel):
    workspace_id: str
    active_revision: int
    active_digest: str
    plans: list[ModelPlanDTO]
    configured_models: list[ConfiguredModelDTO] | None = None
    voice_models: list[ConfiguredModelDTO] | None = None


class AgentDTO(BaseModel):
    agent_id: str
    name: str
    description: str | None = None
    default_model_plan_id: ModelPlanId | Literal[""]
    workspace_default_model_plan_id: ModelPlanId | None = None
    tools: list[str]
    capabilities: list[str]
    workspace_default: bool = False
    workspace_default_override: bool = False


class WorkspaceDefaultAgentUpdateRequest(BaseModel):
    agent_id: str


class WorkspaceDefaultModelPlanUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_plan_id: ModelPlanId
