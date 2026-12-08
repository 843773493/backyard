"""真实 HTTP MCP schema 与执行归属装具。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.agents.tools.extension_invocation import (
    create_extension_tool_invoker_tool,
    sealed_extension_catalog_binding_resolver,
)
from app.core.identifier import create_uuid_hex
from app.domain.itemized.identity.tool_call_identity import software_tool_operation_id
from app.services.infrastructure.events.event_channel_service import EventChannelService
from app.services.infrastructure.external_resource_leases import (
    ExternalResourceLeaseLedger,
)
from app.services.infrastructure.mcp import McpCatalogOwner
from app.services.infrastructure.mcp.invocation import McpResourceUse
from tests.support.mcp.http_endpoint import sdk_http_session_factory


@dataclass
class SchemaServerCase:
    owner: McpCatalogOwner
    definitions: Path
    receipts: Path
    workspace_root: Path
    expected_shutdown_failure: ExceptionGroup[Exception] | None = None

    @asynccontextmanager
    async def started(self) -> AsyncIterator[SchemaServerCase]:
        await self.owner.start()
        try:
            yield self
        finally:
            await self.owner.shutdown()

    def publish(self, schema: dict[str, object]) -> None:
        self.definitions.write_text(json.dumps({"probe": schema}), encoding="utf-8")

    def received(self) -> list[dict[str, object]]:
        if not self.receipts.exists():
            return []
        return [json.loads(line) for line in self.receipts.read_text(encoding="utf-8").splitlines()]

    @contextmanager
    def execution_target(self, binding, use):
        # 独立协议测试显式注入归属；真实 Agent 路径仍由调用中间件取得身份。
        assert use is None  # 这组协议测试不装配 Agent，归属由夹具显式提供。
        model_call_id, call_id = create_uuid_hex(), create_uuid_hex()
        operation_id = software_tool_operation_id("mcp_call", "schema-test", "schema-test-thread", model_call_id, call_id)
        use = McpResourceUse(
            holder_id=operation_id, operation_id=operation_id,
            session_id="schema-test", thread_id="schema-test-thread", model_call_id=model_call_id,
        )
        with self.owner.execution_handles.reserve_model_call(
            self.owner.binding_snapshot(), session_id=use.session_id, thread_id=use.thread_id, model_call_id=model_call_id,
        ) as retain:
            retain([{"name": "invoke_extension_tool", "id": call_id, "args": {"tool_name": binding.target_id}}])
        with self.owner.execution_handles.execution_target(binding, use) as execution:
            yield execution

    def invoker(self):
        return create_extension_tool_invoker_tool(
            self.owner.get_tools(),
            catalog_binding_resolver=sealed_extension_catalog_binding_resolver(self.owner.binding_snapshot()),
            target_resolver=self.execution_target,
        )


@pytest.fixture
async def schema_server_case(request: pytest.FixtureRequest, bridge_endpoint_factory) -> AsyncIterator[SchemaServerCase]:
    async with bridge_endpoint_factory() as (endpoint, token):
        root = endpoint.context.workspace_root
        owner = McpCatalogOwner(
            leases=ExternalResourceLeaseLedger(state_path=root / ".boxteam/resources.sqlite"),
            raw_config={"supervision": {"sealed_call_timeout_seconds": getattr(request, "param", 1800)}, "servers": {"schema": {
                "enabled": True, "transport": "streamable_http", "url": endpoint.url,
                "headers": {"X-Local-Token": token},
            }}},
            workspace_root=root, event_service=EventChannelService(), session_factory=sdk_http_session_factory,
        )
        case = SchemaServerCase(owner, endpoint.definitions, endpoint.receipts, root)
        try:
            yield case
        finally:
            try:
                await owner.shutdown()
            except ExceptionGroup as error:
                expected = case.expected_shutdown_failure
                if expected is None or _exception_leaf_ids(error) != _exception_leaf_ids(expected):
                    raise


def contains_error(error: BaseException, expected: BaseException) -> bool:
    if error is expected:
        return True
    if isinstance(error, BaseExceptionGroup) and any(contains_error(child, expected) for child in error.exceptions):
        return True
    return error.__cause__ is not None and contains_error(error.__cause__, expected)


def _exception_leaf_ids(error: BaseException) -> tuple[int, ...]:
    if isinstance(error, BaseExceptionGroup):
        return tuple(sorted(
            identity for child in error.exceptions for identity in _exception_leaf_ids(child)
        ))
    if error.__cause__ is not None:
        return _exception_leaf_ids(error.__cause__)
    return (id(error),)
