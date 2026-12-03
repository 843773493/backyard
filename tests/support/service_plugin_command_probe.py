"""可供命令与观察用例共享的双语言插件探针。"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import commentjson

from tests.support.plugin_package import native_plugin_target

PYTHON_COMMAND_SOURCE = '''
import sys, os, asyncio, json
sys.path.insert(0, os.environ['BOXTEAM_PROJECT_ROOT'])
from fastapi import FastAPI
import uvicorn
from boxteam_plugin_sdk.logging import configure_application_logging
from app.core.trace_middleware import TraceMiddleware
from boxteam_plugin_sdk.commands import plugin_command_router
configure_application_logging(service='command-proof')
# 模拟同协议新增的可选展示字段，不改变执行合同。
commands = json.loads(os.environ['BOXTEAM_PLUGIN_COMMANDS'])
os.environ['BOXTEAM_PLUGIN_COMMANDS'] = json.dumps([{**command, 'future_optional': {'icon': 'inspect'}} for command in commands])
async def execute(arguments, context):
    await context.progress(1, 2, context.request_id + ':' + context.call.call_id)
    if arguments['mode'] == 'wait': await asyncio.Event().wait()
    if arguments['mode'] == 'error': raise ValueError('command-proof-error')
    if arguments['mode'] == 'bad-result': return {'wrong': True}
    if arguments['mode'] == 'null': return None
    if arguments['mode'] == 'configured': return {'runtime': 'python', 'pid': os.getpid(), 'value': context.parameters['prefix'] + arguments['value']}
    return {'runtime': 'python', 'pid': os.getpid(), 'value': arguments['value']}
async def shutdown(): server.should_exit = True
app = FastAPI()
app.add_middleware(TraceMiddleware)
app.include_router(plugin_command_router({'execute': execute}, shutdown=shutdown))
server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=int(os.environ['BOXTEAM_PLUGIN_PORT']),
    log_config=None))
asyncio.run(server.serve())
'''

NODE_COMMAND_SOURCE = '''
import http from 'node:http';
import { createPluginRuntimeManagement } from '@boxteam/plugin-sdk/runtime';
import { createRuntimeLogger } from '@boxteam/plugin-sdk/logging';
const logger = createRuntimeLogger('command-proof');
const readJson = async req => { let text=''; for await (const part of req) text+=part; return text ? JSON.parse(text) : {}; };
// 模拟同协议新增的可选展示字段，不改变执行合同。
process.env.BOXTEAM_PLUGIN_COMMANDS = JSON.stringify(JSON.parse(process.env.BOXTEAM_PLUGIN_COMMANDS)
  .map(command => ({...command, future_optional: {icon: 'inspect'}})));
const management = createPluginRuntimeManagement({service:'command-proof', logger, readJson,
  shutdown: () => new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve())),
  commands: { execute: async (args, {signal, progress, requestId, call, parameters}) => {
    await progress(1, 2, requestId + ':' + call.call_id);
    if (args.mode === 'wait') await new Promise((resolve, reject) => {
      signal.throwIfAborted(); signal.addEventListener('abort', () => reject(signal.reason), {once:true});
    });
    if (args.mode === 'error') throw new Error('command-proof-error');
    if (args.mode === 'bad-result') return {wrong:true};
    if (args.mode === 'null') return null;
    if (args.mode === 'configured') return {runtime:'node', pid:process.pid, value:parameters.prefix + args.value};
    return {runtime:'node', pid:process.pid, value:args.value};
  }} });
const server = http.createServer(async(req,res) => {
  try { if (!await management.handleRequest(req,res,new URL(req.url,'http://localhost').pathname)) {
    res.writeHead(404);res.end();
  }} catch(error) { logger.error('request failed',error); res.writeHead(error.statusCode ?? 500);res.end(JSON.stringify({detail:error.message})); }
});
server.listen(management.port, '127.0.0.1');
'''


def build_command_probe_archive(destination: Path, prepared_package_root: Path, *, python_source: str = PYTHON_COMMAND_SOURCE,
             version: str = "1.0.0", scope: str = "gateway") -> None:
    command = {"id": "execute", "title": "Execute", "handler": "execute", "required_capabilities": ["read"],
        "arguments_schema": {"type": "object", "additionalProperties": False, "required": ["mode", "value"],
            "properties": {"mode": {"enum": ["return", "wait", "error", "bad-result", "null", "configured"]}, "value": {"type": "string"}}},
        "result_schema": {"anyOf": [{"type": "null"}, {"type": "object", "additionalProperties": False, "required": ["runtime", "pid", "value"],
            "properties": {"runtime": {"enum": ["python", "node"]}, "pid": {"type": "integer"}, "value": {"type": "string"}}}
        ]}}
    manifest = {"package_id": "proof.commands", "version": version, "name": "Command proof",
        "target": native_plugin_target("python", "node"), "plugins": [
        {"id": runtime, "name": runtime, "instance_scope": scope, "runtime": runtime,
         "entrypoint": ["entry.py" if runtime == "python" else "entry.mjs"], "management_protocol_version": 1,
         "requires": [{"extension_point": "commands", "version": 1}, {"extension_point": "configuration", "version": 1}],
         "contributes": {"commands": [command], "configuration": {"type": "object", "additionalProperties": False,
             "properties": {"prefix": {"type": "string"}, "credentialValue": {"type": "string", "writeOnly": True}}}}}
        for runtime in ("python", "node")]}
    package = json.loads((prepared_package_root / "package.json").read_text())
    package["name"] = "command-proof"
    lock = commentjson.loads((prepared_package_root / "bun.lock").read_text())
    lock["workspaces"][""] = {"name": package["name"], "dependencies": package["dependencies"]}
    with zipfile.ZipFile(destination, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest))
        archive.writestr("entry.py", python_source)
        archive.writestr("entry.mjs", NODE_COMMAND_SOURCE)
        archive.writestr("package.json", json.dumps(package))
        archive.writestr("bun.lock", json.dumps(lock))
        for source_root in (prepared_package_root / "node_modules", prepared_package_root / "vendor"):
            for file in sorted(source_root.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(prepared_package_root).as_posix())
