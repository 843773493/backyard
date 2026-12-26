from __future__ import annotations

from typing import Literal, Self

from backyard_plugin_sdk.logging import RuntimeLoggingService
from backyard_plugin_sdk.observation import RuntimeObservationStatus
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    field_validator,
    model_validator,
)

from app.schemas.canonical_params import CanonicalGatewayId, CanonicalWorkspaceId
from app.schemas.gateway.service_plugin import PluginInstanceView
from app.schemas.gateway.workspace_identity import GatewaySearchWorkspaceOwnerDTO
from app.schemas.gateway.workspaces import GatewayConnectionKind, GatewayWorkspaceStatus

GatewayDiagnosticStatus = Literal["ready", "degraded", "offline"]


GatewayDiagnosticLogStatus = Literal["available", "empty", "unavailable"]


GatewayDiagnosticLogSource = Literal["gateway", "workspace"]


class GatewayHealthDTO(BaseModel):
    gateway_id: str
    status: Literal["ok"] = "ok"
    active_workspace: GatewaySearchWorkspaceOwnerDTO | None = None
    process_id: int = Field(gt=0)
    development_restart_available: bool = False


class GatewayDiagnosticLogRangeDTO(BaseModel):
    file_id: str
    start_offset: int = Field(ge=0)
    end_offset: int = Field(ge=0)
    start_cursor: str
    end_cursor: str


class GatewayDiagnosticLogCutDTO(BaseModel):
    offset: int = Field(ge=0)
    codepoint: int = Field(ge=0)
    cursor: str


class GatewayDiagnosticLogPositionDTO(BaseModel):
    range: GatewayDiagnosticLogRangeDTO
    observation_id: str
    cuts: list[GatewayDiagnosticLogCutDTO] = Field(default_factory=list)


class GatewayDiagnosticLogDTO(BaseModel):
    log_id: str
    source: GatewayDiagnosticLogSource
    workspace_id: str | None = None
    workspace_name: str | None = None
    service: str
    label: str
    status: GatewayDiagnosticLogStatus
    tail: str = ""
    truncated: bool = False
    line_count: int = Field(default=0, ge=0)
    size_bytes: int = Field(default=0, ge=0)
    updated_at: str | None = None
    error: str | None = None
    position: GatewayDiagnosticLogPositionDTO | None = None


class GatewayDiagnosticLogHistoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    log_id: str = Field(min_length=1, max_length=512)
    workspace_id: CanonicalWorkspaceId | None = None
    cursor: str = Field(min_length=1, max_length=4096)
    direction: Literal["before", "after"]
    floor_offset: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_floor(self) -> Self:
        if self.direction == "after" and self.floor_offset is not None:
            raise ValueError("日志展示下限仅适用于前读")
        return self


class GatewayDiagnosticLogWindowDTO(BaseModel):
    gateway_id: CanonicalGatewayId
    log_id: str
    workspace_id: CanonicalWorkspaceId | None = None
    text: str
    range: GatewayDiagnosticLogRangeDTO
    has_newer: bool


class GatewayDiagnosticWorkspaceDTO(BaseModel):
    workspace_id: str
    name: str
    connection_kind: GatewayConnectionKind
    status: GatewayWorkspaceStatus
    managed: bool
    system_default: bool
    connection_error: str | None = None


class GatewayDiagnosticLogSinkDTO(BaseModel):
    log_id: str | None = None
    owner_id: str
    role: str
    source: str
    device: str
    inode: str


class GatewayDiagnosticLoggingStateDTO(BaseModel):
    service: RuntimeLoggingService
    pid: int = Field(gt=0)
    runtime_instance_id: str
    applied_revision: str | None
    level: str
    pretty: bool
    log_sink: GatewayDiagnosticLogSinkDTO | None


class GatewayDiagnosticProcessDTO(BaseModel):
    service: RuntimeLoggingService
    workspace_ids: list[str] = Field(default_factory=list)
    state: GatewayDiagnosticLoggingStateDTO | None = None
    output_mode: Literal["file", "stdout-only", "unknown"]
    error: str | None = None


class PluginRuntimeObservationDTO(BaseModel):
    instance: PluginInstanceView
    observation: RuntimeObservationStatus | None = None
    error: str | None = None


class GatewayInstanceResourcesDTO(BaseModel):
    """目标 Gateway 读得的实例组计数，不是各进程 RSS 明细的汇总。"""

    instance_id: str
    status: Literal["disabled", "unavailable", "sample", "failed"]
    sampled_at: str | None = None
    memory_bytes: int | None = Field(default=None, ge=0)
    cpu_seconds: FiniteFloat | None = Field(default=None, ge=0)
    cpu_percent: FiniteFloat | None = Field(default=None, ge=0)


class GatewayDiagnosticsDTO(BaseModel):
    gateway_id: str
    gateway_name: str
    gateway_connection_id: str | None = None
    connection_kind: GatewayConnectionKind
    status: GatewayDiagnosticStatus
    checked_at: str
    selected_workspace_id: str | None = None
    selected_log_id: str | None = None
    workspaces: list[GatewayDiagnosticWorkspaceDTO] = Field(default_factory=list)
    logs: list[GatewayDiagnosticLogDTO] = Field(default_factory=list)
    processes: list[GatewayDiagnosticProcessDTO] = Field(default_factory=list)
    observation: RuntimeObservationStatus | None = None
    plugin_observations: list[PluginRuntimeObservationDTO] = Field(default_factory=list)
    control_directory: str | None = Field(default=None, description="目标机器的控制面数据展示位置，不作资源定位")
    log_directory: str | None = Field(default=None, description="目标机器的产品日志展示位置，不作资源定位")


class GatewayDiagnosticLogQueryScopeDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: GatewayDiagnosticLogSource
    workspace_ids: tuple[CanonicalWorkspaceId, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def validate_source_scope(self) -> Self:
        if (self.source == "workspace") != bool(self.workspace_ids):
            raise ValueError("工作区日志需要明确工作区集合；Gateway 自有日志不接受工作区集合")
        if len(set(self.workspace_ids)) != len(self.workspace_ids):
            raise ValueError("运行日志范围不能重复包含工作区")
        return self


class GatewayDiagnosticLogQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: GatewayDiagnosticLogQueryScopeDTO
    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=50, ge=0, le=100)
    cursor: str | None = Field(default=None, max_length=32768)
    deadline_at: FiniteFloat | None = None

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("运行日志查询只接受单行字面量")
        return value


class GatewayDiagnosticLogQuerySourceDTO(BaseModel):
    log_id: str
    source: GatewayDiagnosticLogSource
    service: str
    label: str
    workspace_ids: list[CanonicalWorkspaceId]
    status: GatewayDiagnosticLogStatus
    error: str | None = None


class GatewayDiagnosticLogReferenceDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway_id: CanonicalGatewayId
    log_id: str = Field(min_length=1, max_length=512)
    device: str = Field(min_length=1, max_length=64)
    inode: str = Field(min_length=1, max_length=64)
    line_start: int = Field(ge=0, description="物理行 UTF-8 字节半开区间起点")
    line_end: int = Field(gt=0, description="物理行 UTF-8 字节半开区间终点")
    content_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    start_codepoint: int = Field(ge=0, description="去行尾原文的 Unicode 码点半开区间起点")
    end_codepoint: int = Field(gt=0, description="去行尾原文的 Unicode 码点半开区间终点")

    @model_validator(mode="after")
    def validate_ranges(self) -> Self:
        if self.line_end <= self.line_start or self.end_codepoint <= self.start_codepoint:
            raise ValueError("运行日志行及正文位置必须是非空半开区间")
        return self


class GatewayDiagnosticLogMatchDTO(BaseModel):
    source: GatewayDiagnosticLogQuerySourceDTO
    reference: GatewayDiagnosticLogReferenceDTO
    preview: str
    preview_start_codepoint: int = Field(ge=0, description="去行尾原文的 Unicode 码点半开区间起点")


class GatewayDiagnosticLogQueryResultDTO(BaseModel):
    gateway_id: CanonicalGatewayId
    scope: GatewayDiagnosticLogQueryScopeDTO
    query: str
    items: list[GatewayDiagnosticLogMatchDTO]
    sources: list[GatewayDiagnosticLogQuerySourceDTO]
    complete: bool
    cursor: str | None = None
    limited_reason: Literal["result_limit", "scan_limit", "byte_limit", "deadline", "item_size_limit", "source_limit", "source_unavailable"] | None = None
    scanned_sources: int = Field(ge=0)
    scanned_lines: int = Field(ge=0)
    scanned_bytes: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_sources(self) -> Self:
        if self.complete != (self.limited_reason is None) or self.complete and self.cursor is not None:
            raise ValueError("日志查询覆盖状态、原因和续点不一致")
        sources = {source.log_id: source for source in self.sources}
        if len(sources) != len(self.sources):
            raise ValueError("日志查询重复披露同一来源")
        for source in self.sources:
            if source.source != self.scope.source or (
                not source.workspace_ids if self.scope.source == "workspace" else bool(source.workspace_ids)
            ) or (self.scope.source == "workspace" and not set(source.workspace_ids).intersection(self.scope.workspace_ids)):
                raise ValueError("日志查询包含未选择的来源")
        if any(item.reference.gateway_id != self.gateway_id or item.reference.log_id != item.source.log_id
               or sources.get(item.source.log_id) != item.source or item.source.status == "unavailable" for item in self.items):
            raise ValueError("日志命中与公开来源或 Gateway 身份不一致")
        return self

    @property
    def provider_id(self) -> str:
        return "gateway-runtime-logs"

    @property
    def result_count(self) -> int:
        return len(self.items)

    @property
    def state(self) -> Literal["complete", "limited"]:
        return "complete" if self.complete else "limited"


class GatewayDiagnosticLogLocateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: GatewayDiagnosticLogQueryScopeDTO
    reference: GatewayDiagnosticLogReferenceDTO
    include_context: bool | None = None


class GatewayDiagnosticLogSelectionDTO(BaseModel):
    start_codepoint: int = Field(ge=0)
    end_codepoint: int = Field(gt=0)


class GatewayDiagnosticLogLocationDTO(BaseModel):
    source: GatewayDiagnosticLogQuerySourceDTO
    reference: GatewayDiagnosticLogReferenceDTO
    text: str | None = Field(default=None, exclude_if=lambda value: value is None,
                            description="原诊断物理行去除行尾后的 UTF-8 替换解码文本")
    window: GatewayDiagnosticLogWindowDTO | None = Field(default=None, exclude_if=lambda value: value is None)
    selection: GatewayDiagnosticLogSelectionDTO | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        if self.source.log_id != self.reference.log_id:
            raise ValueError("日志定位正文与原来源或码点范围不符")
        if self.window is None:
            if self.text is None or self.selection is not None or self.reference.end_codepoint > len(self.text):
                raise ValueError("日志定位正文与原码点范围不符")
        elif (self.text is not None or self.selection is None
              or self.window.log_id != self.reference.log_id or self.window.gateway_id != self.reference.gateway_id
              or not self.selection.start_codepoint < self.selection.end_codepoint <= len(self.window.text)):
            raise ValueError("日志定位窗口与原来源或选区不符")
        return self


class DevelopmentRuntimeRestartDTO(BaseModel):
    status: Literal["scheduled"] = "scheduled"
    previous_process_id: int = Field(gt=0)
    helper_process_id: int = Field(gt=0)
    delay_ms: int = Field(ge=0)


class GatewayDiagnosticHistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["resources", "http", "events"]
    window_ms: int = Field(gt=0, le=90 * 86400000)
    end_ms: int | None = Field(default=None, gt=0, le=253402300799999)
    instance_id: str | None = Field(default=None, min_length=1, max_length=512)
    gateway_connection_id: str | None = Field(default=None, min_length=1, max_length=512)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=1000000)

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.kind != "events" and self.window_ms > 30 * 86400000:
            raise ValueError("运行统计最多保留 30 天")
        if self.offset and not self.end_ms:
            raise ValueError("翻页需要指定原查询的截止时间")
        return self


class GatewayResourceSampleDTO(BaseModel):
    instance_id: str
    source: str
    generation: str
    at_ms: int
    precision: Literal["sample", "minute", "hour"]
    samples: int
    observed_ms: FiniteFloat
    cpu_percent: FiniteFloat | None
    memory_bytes: int | None
    peak_bytes: int | None
    process_count: int | None


class GatewayHttpTotalsDTO(BaseModel):
    scope: Literal["all", "proxy"]
    requests: int
    failures: int
    duration_ms: FiniteFloat
    p50_ms: int | None
    p95_ms: int | None


class GatewayHttpHourDTO(GatewayHttpTotalsDTO):
    instance_id: str
    at_ms: int


class GatewayRuntimeIncidentDTO(BaseModel):
    at_ms: int
    instance_id: str
    service: str
    kind: Literal["gateway", "backend", "plugin"]
    reason: Literal["exit", "signal", "restart_failed"]
    exit_code: int | None
    signal: str | None
    recovered_ms: int | None
    log_name: str | None
    log_expired: bool


class GatewayDiagnosticHistoryDTO(BaseModel):
    gateway_id: CanonicalGatewayId
    start_ms: int
    end_ms: int
    resources: list[GatewayResourceSampleDTO]
    http: list[GatewayHttpHourDTO]
    events: list[GatewayRuntimeIncidentDTO]
    http_totals: list[GatewayHttpTotalsDTO]
    enabled: bool
    has_more: bool
    coverage_start_ms: int | None
    last_sample_ms: int | None
    error: str | None
