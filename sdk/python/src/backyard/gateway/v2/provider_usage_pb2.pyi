from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ProviderUsageMetricsDTO(_message.Message):
    __slots__ = ("attempts", "succeeded", "failed", "cancelled", "unknown", "retries", "fallbacks", "cache_samples", "cache_read_tokens", "cache_input_tokens", "speed_samples", "speed_output_tokens", "speed_elapsed_ms", "upstream_samples", "reference_samples", "quantities", "quantity_samples", "upstream", "reference", "first_output_ms", "elapsed_ms", "bucket_version", "pending")
    class QuantitiesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...
    class QuantitySamplesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: int
        def __init__(self, key: _Optional[str] = ..., value: _Optional[int] = ...) -> None: ...
    class UpstreamEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    class ReferenceEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    ATTEMPTS_FIELD_NUMBER: _ClassVar[int]
    SUCCEEDED_FIELD_NUMBER: _ClassVar[int]
    FAILED_FIELD_NUMBER: _ClassVar[int]
    CANCELLED_FIELD_NUMBER: _ClassVar[int]
    UNKNOWN_FIELD_NUMBER: _ClassVar[int]
    RETRIES_FIELD_NUMBER: _ClassVar[int]
    FALLBACKS_FIELD_NUMBER: _ClassVar[int]
    CACHE_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    CACHE_READ_TOKENS_FIELD_NUMBER: _ClassVar[int]
    CACHE_INPUT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    SPEED_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    SPEED_OUTPUT_TOKENS_FIELD_NUMBER: _ClassVar[int]
    SPEED_ELAPSED_MS_FIELD_NUMBER: _ClassVar[int]
    UPSTREAM_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    QUANTITIES_FIELD_NUMBER: _ClassVar[int]
    QUANTITY_SAMPLES_FIELD_NUMBER: _ClassVar[int]
    UPSTREAM_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_FIELD_NUMBER: _ClassVar[int]
    FIRST_OUTPUT_MS_FIELD_NUMBER: _ClassVar[int]
    ELAPSED_MS_FIELD_NUMBER: _ClassVar[int]
    BUCKET_VERSION_FIELD_NUMBER: _ClassVar[int]
    PENDING_FIELD_NUMBER: _ClassVar[int]
    attempts: int
    succeeded: int
    failed: int
    cancelled: int
    unknown: int
    retries: int
    fallbacks: int
    cache_samples: int
    cache_read_tokens: int
    cache_input_tokens: int
    speed_samples: int
    speed_output_tokens: int
    speed_elapsed_ms: int
    upstream_samples: int
    reference_samples: int
    quantities: _containers.ScalarMap[str, int]
    quantity_samples: _containers.ScalarMap[str, int]
    upstream: _containers.ScalarMap[str, str]
    reference: _containers.ScalarMap[str, str]
    first_output_ms: _containers.RepeatedScalarFieldContainer[int]
    elapsed_ms: _containers.RepeatedScalarFieldContainer[int]
    bucket_version: int
    pending: int
    def __init__(self, attempts: _Optional[int] = ..., succeeded: _Optional[int] = ..., failed: _Optional[int] = ..., cancelled: _Optional[int] = ..., unknown: _Optional[int] = ..., retries: _Optional[int] = ..., fallbacks: _Optional[int] = ..., cache_samples: _Optional[int] = ..., cache_read_tokens: _Optional[int] = ..., cache_input_tokens: _Optional[int] = ..., speed_samples: _Optional[int] = ..., speed_output_tokens: _Optional[int] = ..., speed_elapsed_ms: _Optional[int] = ..., upstream_samples: _Optional[int] = ..., reference_samples: _Optional[int] = ..., quantities: _Optional[_Mapping[str, int]] = ..., quantity_samples: _Optional[_Mapping[str, int]] = ..., upstream: _Optional[_Mapping[str, str]] = ..., reference: _Optional[_Mapping[str, str]] = ..., first_output_ms: _Optional[_Iterable[int]] = ..., elapsed_ms: _Optional[_Iterable[int]] = ..., bucket_version: _Optional[int] = ..., pending: _Optional[int] = ...) -> None: ...

class ProviderUsageSourceDTO(_message.Message):
    __slots__ = ("workspace_id", "started_at", "synced_at", "has_gap", "closed", "removed", "pending")
    WORKSPACE_ID_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_FIELD_NUMBER: _ClassVar[int]
    SYNCED_AT_FIELD_NUMBER: _ClassVar[int]
    HAS_GAP_FIELD_NUMBER: _ClassVar[int]
    CLOSED_FIELD_NUMBER: _ClassVar[int]
    REMOVED_FIELD_NUMBER: _ClassVar[int]
    PENDING_FIELD_NUMBER: _ClassVar[int]
    workspace_id: str
    started_at: str
    synced_at: str
    has_gap: bool
    closed: bool
    removed: bool
    pending: bool
    def __init__(self, workspace_id: _Optional[str] = ..., started_at: _Optional[str] = ..., synced_at: _Optional[str] = ..., has_gap: _Optional[bool] = ..., closed: _Optional[bool] = ..., removed: _Optional[bool] = ..., pending: _Optional[bool] = ...) -> None: ...

class ProviderUsageDayDTO(_message.Message):
    __slots__ = ("day", "metrics")
    DAY_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    day: str
    metrics: ProviderUsageMetricsDTO
    def __init__(self, day: _Optional[str] = ..., metrics: _Optional[_Union[ProviderUsageMetricsDTO, _Mapping]] = ...) -> None: ...

class ProviderUsageProviderDTO(_message.Message):
    __slots__ = ("provider_id", "provider_source", "metrics")
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_SOURCE_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    provider_id: str
    provider_source: str
    metrics: ProviderUsageMetricsDTO
    def __init__(self, provider_id: _Optional[str] = ..., provider_source: _Optional[str] = ..., metrics: _Optional[_Union[ProviderUsageMetricsDTO, _Mapping]] = ...) -> None: ...

class ProviderUsageCredentialDTO(_message.Message):
    __slots__ = ("credential_ref", "credential_version")
    CREDENTIAL_REF_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_VERSION_FIELD_NUMBER: _ClassVar[int]
    credential_ref: str
    credential_version: str
    def __init__(self, credential_ref: _Optional[str] = ..., credential_version: _Optional[str] = ...) -> None: ...

class ProviderUsageDTO(_message.Message):
    __slots__ = ("gateway_id", "sources", "metrics", "days", "providers", "models", "purposes", "credentials")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    SOURCES_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    DAYS_FIELD_NUMBER: _ClassVar[int]
    PROVIDERS_FIELD_NUMBER: _ClassVar[int]
    MODELS_FIELD_NUMBER: _ClassVar[int]
    PURPOSES_FIELD_NUMBER: _ClassVar[int]
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    sources: _containers.RepeatedCompositeFieldContainer[ProviderUsageSourceDTO]
    metrics: ProviderUsageMetricsDTO
    days: _containers.RepeatedCompositeFieldContainer[ProviderUsageDayDTO]
    providers: _containers.RepeatedCompositeFieldContainer[ProviderUsageProviderDTO]
    models: _containers.RepeatedScalarFieldContainer[str]
    purposes: _containers.RepeatedScalarFieldContainer[str]
    credentials: _containers.RepeatedCompositeFieldContainer[ProviderUsageCredentialDTO]
    def __init__(self, gateway_id: _Optional[str] = ..., sources: _Optional[_Iterable[_Union[ProviderUsageSourceDTO, _Mapping]]] = ..., metrics: _Optional[_Union[ProviderUsageMetricsDTO, _Mapping]] = ..., days: _Optional[_Iterable[_Union[ProviderUsageDayDTO, _Mapping]]] = ..., providers: _Optional[_Iterable[_Union[ProviderUsageProviderDTO, _Mapping]]] = ..., models: _Optional[_Iterable[str]] = ..., purposes: _Optional[_Iterable[str]] = ..., credentials: _Optional[_Iterable[_Union[ProviderUsageCredentialDTO, _Mapping]]] = ...) -> None: ...

class ProviderUsageGroupDTO(_message.Message):
    __slots__ = ("day", "provider_id", "provider_source", "model", "purpose", "credential_ref", "credential_version", "revision", "metrics")
    DAY_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_ID_FIELD_NUMBER: _ClassVar[int]
    PROVIDER_SOURCE_FIELD_NUMBER: _ClassVar[int]
    MODEL_FIELD_NUMBER: _ClassVar[int]
    PURPOSE_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_REF_FIELD_NUMBER: _ClassVar[int]
    CREDENTIAL_VERSION_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    METRICS_FIELD_NUMBER: _ClassVar[int]
    day: str
    provider_id: str
    provider_source: str
    model: str
    purpose: str
    credential_ref: str
    credential_version: str
    revision: int
    metrics: ProviderUsageMetricsDTO
    def __init__(self, day: _Optional[str] = ..., provider_id: _Optional[str] = ..., provider_source: _Optional[str] = ..., model: _Optional[str] = ..., purpose: _Optional[str] = ..., credential_ref: _Optional[str] = ..., credential_version: _Optional[str] = ..., revision: _Optional[int] = ..., metrics: _Optional[_Union[ProviderUsageMetricsDTO, _Mapping]] = ...) -> None: ...

class ProviderUsageSyncRequest(_message.Message):
    __slots__ = ("gateway_id", "generation", "after_revision", "revision", "latest_revision", "started_at", "has_gap", "closed", "groups", "open_epoch", "open_id")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    GENERATION_FIELD_NUMBER: _ClassVar[int]
    AFTER_REVISION_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    LATEST_REVISION_FIELD_NUMBER: _ClassVar[int]
    STARTED_AT_FIELD_NUMBER: _ClassVar[int]
    HAS_GAP_FIELD_NUMBER: _ClassVar[int]
    CLOSED_FIELD_NUMBER: _ClassVar[int]
    GROUPS_FIELD_NUMBER: _ClassVar[int]
    OPEN_EPOCH_FIELD_NUMBER: _ClassVar[int]
    OPEN_ID_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    generation: str
    after_revision: int
    revision: int
    latest_revision: int
    started_at: str
    has_gap: bool
    closed: bool
    groups: _containers.RepeatedCompositeFieldContainer[ProviderUsageGroupDTO]
    open_epoch: int
    open_id: str
    def __init__(self, gateway_id: _Optional[str] = ..., generation: _Optional[str] = ..., after_revision: _Optional[int] = ..., revision: _Optional[int] = ..., latest_revision: _Optional[int] = ..., started_at: _Optional[str] = ..., has_gap: _Optional[bool] = ..., closed: _Optional[bool] = ..., groups: _Optional[_Iterable[_Union[ProviderUsageGroupDTO, _Mapping]]] = ..., open_epoch: _Optional[int] = ..., open_id: _Optional[str] = ...) -> None: ...

class ProviderUsageSyncReceipt(_message.Message):
    __slots__ = ("gateway_id", "revision")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    revision: int
    def __init__(self, gateway_id: _Optional[str] = ..., revision: _Optional[int] = ...) -> None: ...

class ProviderUsageChangedDTO(_message.Message):
    __slots__ = ("gateway_id", "revision")
    GATEWAY_ID_FIELD_NUMBER: _ClassVar[int]
    REVISION_FIELD_NUMBER: _ClassVar[int]
    gateway_id: str
    revision: str
    def __init__(self, gateway_id: _Optional[str] = ..., revision: _Optional[str] = ...) -> None: ...
