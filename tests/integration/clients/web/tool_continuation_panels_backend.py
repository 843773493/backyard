"""只在面板专项的 Workspace 子进程记录实际调用及 SQLite 语句类别。"""

import json
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from types import CodeType

# isort: off
# 先安装原来的模型与实际工具计时装具。
from tests.support.e2e_control.tool_timing_backend_app import app as backend

from app.agents.agent_factory import assemble_deep_agent
from app.agents.tools.file_transfers import create_workspace_file_transfer_tool
from app.api.workspace_file_transfers import _file_transfer_actor
from app.core.config_sources import config_revision, parse_stable_config_file, read_stable_config_file
from app.core.execution_admission_context import _current_admission
from app.core.model_delta_context import _CURRENT_TOOL_INVOCATION
from app.services.business.browser_resources.operations import BrowserOperations
from app.services.business.browser_resources.owner import BrowserResourceOwner
from app.services.business.persistent_task_service import PersistentTaskService
from app.services.business.workspace_resources.operations import ResourceOperations
from app.services.business.workspace_resources.owner import WorkspaceResourceOwner
from app.services.infrastructure.browser_plugin_client import BrowserPluginClient
from app.services.infrastructure.config.snapshot import ConfigSnapshot, build_config_snapshot
from app.services.infrastructure.config_service.config_runtime_accessors import ConfigRuntimeAccessorsMixin
from app.services.infrastructure.config_service.config_source_layers import ConfigSourceLayersMixin
from app.services.infrastructure.external_resource_leases.ledger import ExternalResourceLeaseLedger
from app.services.infrastructure.gateway_channel_client import GatewayChannelClient
from app.services.infrastructure.mcp.catalog_owner import McpCatalogOwner
from app.services.infrastructure.mcp.connection_service import McpConnectionService
from app.services.infrastructure.mcp.execution_handles import McpExecutionHandles
from app.services.infrastructure.mcp.session_runtime import McpServerRuntime, _McpServerSession
from app.services.infrastructure.persistent_tasks.goals import TaskGoals
from app.services.infrastructure.workspace_files.receiving import WorkspaceUploadReceiver
from app.services.infrastructure.workspace_files.sending import WorkspaceServerFileSender
from app.services.infrastructure.workspace_files.store import WorkspaceFileStore
# isort: on

_directory = Path(os.environ["BACKYARD_PANEL_ARTIFACTS"])
_counts = Counter()
_sql = Counter()
_access, = (code for code in create_workspace_file_transfer_tool.__code__.co_consts
            if isinstance(code, CodeType) and code.co_name == "require_access")
_codes = {func.__code__ for func in (
    ConfigSourceLayersMixin._build_source_graph, ConfigSourceLayersMixin._read_effective_config,
    read_stable_config_file, parse_stable_config_file, config_revision,
    build_config_snapshot, ConfigSnapshot.to_dict, ConfigSnapshot.graph_model_inputs, assemble_deep_agent,
    ConfigRuntimeAccessorsMixin.get_source_message_grouping, ConfigRuntimeAccessorsMixin.get_compaction_policy,
    ConfigRuntimeAccessorsMixin.get_llm_request_log_limits, TaskGoals.goal_model_input, TaskGoals._read_goal_model_state,
    PersistentTaskService.snapshot, GatewayChannelClient.context, GatewayChannelClient.send,
    BrowserResourceOwner._watch_runtime, BrowserPluginClient.changes, BrowserPluginClient.issue_transport_grant,
    BrowserPluginClient.perform, BrowserPluginClient.create_browser,
    BrowserOperations.call_locked, ResourceOperations._acquire_lease, WorkspaceResourceOwner._list_runtime_resources,
    McpConnectionService._subscribe_catalog, McpConnectionService._management_baseline,
    McpCatalogOwner.management_snapshot, McpCatalogOwner._apply_relist, McpExecutionHandles.reserve_model_call.__wrapped__,
    McpExecutionHandles._register_qualification, McpExecutionHandles._execution_qualification,
    McpServerRuntime._serve, _McpServerSession.list_tools, ExternalResourceLeaseLedger.get_lease,
    ExternalResourceLeaseLedger.acquire_operation, _file_transfer_actor, WorkspaceServerFileSender.collect,
    WorkspaceUploadReceiver.observation_snapshot, WorkspaceUploadReceiver.release_observation,
    WorkspaceFileStore.transfer_changes, WorkspaceFileStore.transfer_snapshot, WorkspaceFileStore.get_transfer,
)} | {_access}


def _enter(code, _offset):
    admission = _current_admission.get()
    tool = _CURRENT_TOOL_INVOCATION.get()
    args = sys._getframe(1).f_locals
    execution = admission.execution_id if admission else args.get("execution_id")
    model = tool.model_call_id if tool else args.get("model_call_id")
    resource = revision = None
    if code in (BrowserOperations.call_locked.__code__, ResourceOperations._acquire_lease.__code__):
        resource, revision = args["record"].resource_id, args["record"].owner_revision
    if code is McpExecutionHandles.reserve_model_call.__wrapped__.__code__:
        revision = args["binding"].binding_hash
    _counts[code.co_qualname, execution, model, tool.tool_call_id if tool else None, resource, revision] += 1


def _query(statement):
    # 不记录 SQL、路径、参数或展开后的正文。只分明确的读写动词，含 CTE 的语句另列。
    verb = statement.lstrip()[:10].upper().split(maxsplit=1)
    kind = verb[0] if verb and verb[0] in {"SELECT", "INSERT", "DELETE", "UPDATE", "REPLACE", "WITH"} else "other"
    _sql[kind] += 1


_connect = sqlite3.connect


def _observed_connect(*args, **kwargs):
    connection = _connect(*args, **kwargs)
    connection.set_trace_callback(_query)
    return connection


sqlite3.connect = _observed_connect
_monitor = sys.monitoring
_slot = _monitor.COVERAGE_ID
_monitor.use_tool_id(_slot, "panel-observation")
_monitor.register_callback(_slot, _monitor.events.PY_START, _enter)
for _code in _codes:
    _monitor.set_local_events(_slot, _code, _monitor.events.PY_START)


async def app(scope, receive, send):
    await backend(scope, receive, send)
    # 在完成 Job 查询之后输出累计收据，采集端按相邻组做差，不在每个工具交接时写盘。
    if scope["type"] == "http" and (scope["path"].startswith("/api/v1/jobs/") or (
        scope["path"] == "/api/v1/sessions" and scope["method"] == "POST"
    )):
        record = {"at": time.monotonic(), "pid": os.getpid(), "path": scope["path"],
                  "observed": sorted(code.co_qualname for code in _codes), "sql": _sql.copy(),
                  "calls": [[*key, n] for key, n in _counts.copy().items()]}
        with (_directory / "owners.jsonl").open("a") as stream:
            stream.write(json.dumps(record) + "\n")
