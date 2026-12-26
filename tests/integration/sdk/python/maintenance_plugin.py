"""独立插件资产：真实维护写盘、具名命令和原 SDK 管理入口。"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path

import backyard_plugin_sdk
import uvicorn
from backyard.gateway.v2.service_plugin_pb2 import PluginContributions
from backyard_plugin_sdk.commands import plugin_command_router
from backyard_plugin_sdk.lifecycle import LifetimeScope
from backyard_plugin_sdk.logging import configure_application_logging
from backyard_plugin_sdk.maintenance import MaintenanceTask, start_maintenance
from backyard_plugin_sdk.request_context import require_current_request_id
from fastapi import FastAPI
from google.protobuf.json_format import MessageToDict

configure_application_logging(service="offline-sdk-probe")
logger = logging.getLogger("offline-sdk-probe")
scope = LifetimeScope("offline-plugin")
receipt = Path(os.environ["MAINTENANCE_RECEIPT"])
count = 0


async def maintain() -> None:
    global count
    count += 1
    pending = receipt.with_suffix(".pending")
    pending.write_text(json.dumps({"count": count, "cwd": str(Path.cwd())}), encoding="utf-8")
    pending.replace(receipt)


@asynccontextmanager
async def lifespan(app: FastAPI):
    start_maintenance([MaintenanceTask("write-receipt", 20, True, maintain)], scope=scope,
        identity="offline-plugin", report_error=lambda task, identity, elapsed, error: logger.error(
            "维护失败: task=%s identity=%s elapsed=%s", task, identity, elapsed, exc_info=error))
    try:
        yield
    finally:
        await scope.close()
        logger.warning("MAINTENANCE_DRAINED count=%s", count)


async def inspect(arguments, context):
    request_id = require_current_request_id("inspect")
    logger.debug("SDK_DEBUG_MARKER request=%s", request_id)
    logger.warning("SDK_WARNING_MARKER request=%s", request_id)
    declarations = PluginContributions()
    declarations.presentation.setup_skill_id = "setup"
    declarations.skills.add(id="setup", path="skills/setup")
    declarations.services.add(service_id="observer", service_type="hook", protocol="http")
    declarations.hooks.add(id="created", version=1, event="thread.created", service_id="observer", purpose="Observe")
    declarations.templates.add(id="defaults", name="Defaults", kind="configuration", format_version=1,
                               values={"auto_summarize": True})
    decoded = PluginContributions.FromString(declarations.SerializeToString())
    return {"contributions": MessageToDict(decoded, preserving_proto_field_name=True),
        "count": count, "request_id": request_id, "sdk": backyard_plugin_sdk.__file__,
        "contract": json.loads(files("backyard_plugin_sdk").joinpath("resources/runtime-contract.json").read_text()),
        "cwd": str(Path.cwd())}


async def shutdown() -> None:
    server.should_exit = True


app = FastAPI(lifespan=lifespan)


app.include_router(plugin_command_router({"inspect": inspect}, shutdown=shutdown))
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1",
    port=int(os.environ["BACKYARD_PLUGIN_PORT"]), log_config=None))
server.run()
if not server.started or server.lifespan.shutdown_failed:
    raise SystemExit(3)
