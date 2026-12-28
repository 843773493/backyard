"""真实 Workbench 同一 Turn 百次截图与小文件对照。仅模型 HTTPX 接收端使用精确回放。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path

import httpx
import psutil
import pytest
from backyard_process_runtime import bounded_command_args
from PIL import Image

from app.core.path_utils import get_session_path_resolver
from app.core.workspace_identity import read_workspace_id
from app.services.business.browser_resources.captures import resolve_browser_capture
from tests.harness.performance.resources import run as sample_resources
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import source_workbench_assets
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend_backyard_home as chat_backend_backyard_home,  # noqa: PLC0414
)
from tests.support.developer_tools import (
    enable_developer_tools_plugins,
    seed_developer_tools_package,
)
from tests.support.e2e_control.harness import control_request
from tests.support.e2e_control.tool_timing import measure_tool_batch
from tests.support.paths import chromium_temporary_environment
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)
from tests.support.session_catalog_owner import fixture_catalog_scope

COUNT = 100
FILE = "continuation-0.txt"
CONTENT = "continuation-0:" + "x" * 497
PROMPT = "请按指定顺序检查所有内容。"
REPLY = "全部检查完成。"
MODELS = {"screenshots": "browser-chat-tool-loop-stub", "file": "browser-chat-tool-loop-stub",
          "vision": "browser-chat-tool-loop-stub", "text": "browser-chat-text-stub"}


def _source():
    digest = hashlib.sha256()
    for root in ("app", "configs", "tests/support/e2e_control", "plugins/developer-tools/src"):
        for path in sorted(Path(root).rglob("*")):
            if path.suffix in {".py", ".js", ".mjs", ".jsonc"} and path.is_file():
                digest.update(str(path).encode())
                digest.update(path.read_bytes())
    for name in ("test_basic_chat_tool_loop.py", "test_tool_continuation_media.py", "tool_continuation_media.mjs"):
        digest.update((Path("tests/integration/clients/web") / name).read_bytes())
    return digest.hexdigest()


@pytest.fixture(scope="module")
def media_gateway(request, chat_backend, chat_backend_backyard_home, prepared_developer_tools_package):
    backend, workspace, replay = chat_backend
    assets = source_workbench_assets(request, os.getenv("BACKYARD_SOURCE_WEB_ASSETS"))
    seed_developer_tools_package(prepared_developer_tools_package, chat_backend_backyard_home)
    ports = integration_ports_for_file(Path(request.node.path))
    gateway = start_gateway_process(
        workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
        backyard_home=chat_backend_backyard_home, extra_env={"BACKYARD_WEB_ASSETS": str(assets)},
    )
    base = f"http://127.0.0.1:{gateway.port}"

    async def enable():
        async with httpx.AsyncClient(base_url=base, headers=LOCAL_TOKEN_HEADERS, timeout=60) as client:
            owner = (await client.get("/api/gateway/workspaces")).raise_for_status().json()["data"]["active_workspace"]
            assert owner["workspace_id"] == read_workspace_id(workspace)
            await enable_developer_tools_plugins(
                client, **owner, plugin_ids=("browser",), package_version=prepared_developer_tools_package.name,
            )
            return owner

    try:
        assert (workspace / FILE).write_bytes(CONTENT.encode()) == 512
        yield base, asyncio.run(enable()), assets
    finally:
        # Workspace 关停需要经仍存活的 Gateway 结算浏览器资源。
        try:
            address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
            control_request(address, {"action": "process", "name": "chat_backend", "operation": "stop"})
        finally:
            close_gateway_process(gateway)


def _drive(run, runtime, ports, replay, base, kind, pid, *, count=COUNT):
    directory = run.artifacts_dir
    chromium = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which("chromium")
    assert chromium
    command = [
        *bounded_command_args(run.project_root), "--memory-limit-kb", "4194304", "--timeout-seconds", "3600",
        "--", "bun", "tests/integration/clients/web/tool_continuation_media.mjs",
    ]
    plan = {"testFile": str(run.test_file), "kind": kind, "count": count, "file": FILE, "prompt": PROMPT, "reply": REPLY, "model": MODELS[kind]}

    def screenshot_uri(operation):
        replay.control.acknowledged(operation, "test.tool.business", timeout=60)
        event, = [e for e in replay.control.events if e["operation_id"] == operation and e["phase"] == "test.tool.business"]
        return event["details"]["screenshot_uri"]

    with chromium_temporary_environment(runtime / "chromium-tmp") as temporary, ThreadPoolExecutor(1) as pool:
        resources = pool.submit(sample_resources, pid, directory, 0.25, 64 * 1024 * 1024, 3620)
        replay.control.bind_process_control("media_completed", lambda job: {"job": job, "at": time.monotonic()})
        replay.control.bind_process_control("screenshot_uri", screenshot_uri)
        try:
            completed = subprocess.run(command, timeout=3615, check=False, capture_output=True, env={
                **os.environ, **temporary, **replay.environment,
                "PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH": chromium, "BACKYARD_BROWSER_BASE_URL": base,
                "BACKYARD_BROWSER_MODEL_ENDPOINT": f"http://127.0.0.1:{ports.port(10)}/v1/chat/completions",
                "BACKYARD_MEDIA_PLAN": json.dumps(plan),
            })
        finally:
            replay.control.unbind_process_control("screenshot_uri")
            replay.control.unbind_process_control("media_completed")
            (directory / "stop-sampling").touch()
            resources.result()
    (directory / "browser.stdout.raw").write_bytes(completed.stdout)
    (directory / "browser.stderr.raw").write_bytes(completed.stderr)
    (directory / "browser-process.json").write_text(json.dumps({"command": command, "exitCode": completed.returncode}))
    assert completed.returncode == 0, completed.stderr.decode()
    return json.loads((directory / "browser-result.json").read_text())


def _image(raw, expected):
    with Image.open(BytesIO(raw)) as image:
        assert image.format == expected and image.size == (320, 180)
        left, right = (image.getpixel((x, 90)) for x in (80, 240))
        assert left[0] > 240 and left[2] < 15 and right[0] < 15 and right[2] > 240
        return {"bytes": len(raw), "format": image.format, "size": image.size, "sha256": hashlib.sha256(raw).hexdigest()}


def _verify(evidence, events, replay, workspace, samples, *, count=COUNT):
    calls, tools = evidence["calls"], evidence["tools"]
    kind = evidence["kind"]
    paired = kind in {"vision", "text"}
    assert len(calls) == len(set(calls)) == len(tools) + 1 == count * (2 if paired else 1) + 1
    assert [event["operation_id"] for event in events if event["phase"] == "model.request_received"] == calls
    assert [event["operation_id"] for event in events if event["phase"] == "test.tool.business"] == [
        f"{call}:tool-call:{tool['id']}" for call, tool in zip(calls[:-1], tools, strict=True)
    ]
    uris = []
    previous = []
    catalog = None
    for index, call in enumerate(calls):
        record = json.loads((replay.artifacts / f"{call}.json").read_text())
        assert record["identity"] == {**evidence["target"], "model_call_id": call}
        request = record["request"]
        assert request["model"] == MODELS[kind] and request["stream"]
        messages = request["messages"]
        if not index:
            assert messages[-1] == {"role": "user", "content": PROMPT}
            catalog = request["tools"]
            previous = messages
            continue
        assert request["tools"] == catalog and messages[:len(previous)] == previous
        emitter, result, *extra = messages[len(previous):]
        expected = tools[index - 1]
        declared, = emitter["tool_calls"]
        assert emitter["role"] == "assistant" and result["role"] == "tool"
        assert declared["id"] == result["tool_call_id"] == expected["id"]
        assert declared["function"]["name"] == expected["name"]
        assert json.loads(declared["function"]["arguments"]) == expected["arguments"]
        sample = measure_tool_batch(events, calls[index - 1], call, [declared["id"]])
        tool, = sample["tools"]
        assert tool["job_id"] == evidence["job"]
        assert all(tool[key] == value for key, value in evidence["target"].items())
        encoded, = [e["details"] for e in events if e["operation_id"] == call and e["phase"] == "test.model.encode"]
        assert encoded["requestBytes"] == sample["requestBytes"]
        assert tool["end"] <= encoded["start"] <= encoded["end"] <= sample["received"]
        sample.update(historyMessages=len(previous), encodeMs=1000 * (encoded["end"] - encoded["start"]),
                      encodeToReceiveMs=1000 * (sample["received"] - encoded["end"]))
        key = f"{calls[index - 1]}:tool-call:{declared['id']}"
        for event in events:
            if event["operation_id"] == key and event["phase"].startswith("test.media."):
                duration = event["details"]["end"] - event["details"]["start"]
                sample[event["phase"].removeprefix("test.media.") + "Ms"] = duration * 1000
        if samples:
            sample["interToolMs"] = 1000 * (tool["start"] - samples[-1]["tools"][0]["end"])
        output = result["content"]
        if kind == "file":
            assert not extra and expected["arguments"] == {"path": FILE} and CONTENT in output
            sample.update(kind="file", resultBytes=len(output.encode()))
        elif not paired or index % 2 == 1:
            assert expected["name"] == "invoke_extension_tool"
            assert expected["arguments"] == {"tool_name": "screenshotPage",
                                             "arguments": {"pageId": evidence["pageId"], "selector": "#target"}}
            shot = json.loads(output)
            assert not extra and shot["pageId"] == evidence["pageId"] and shot["mime_type"] == "image/png"
            uri = shot["screenshot_uri"]
            assert uri == tool["screenshot_uri"] and uri not in uris
            uris.append(uri)
            raw = resolve_browser_capture(workspace, **evidence["owner"], uri=uri).path.read_bytes()
            assert len(raw) == shot["byte_length"]
            sample.update(kind="capture", image=_image(raw, "PNG"))
        else:
            uri = uris[-1]
            assert expected["arguments"] == {"path": uri} and uri.split("/resources/")[-1] in str(output)
            if kind == "vision":
                media, = extra
                source, image = media["content"]
                assert media["role"] == "user" and declared["id"] in source["text"]
                prefix, payload = image["image_url"]["url"].split(",", 1)
                assert image["type"] == "image_url" and prefix == "data:image/webp;base64"
                sample.update(kind="image", image=_image(base64.b64decode(payload, validate=True), "WEBP"))
            else:
                assert not extra and "工具结果包含 1 个图片媒体" in str(output)
                assert all(block["type"] == "text" for block in output)
                sample.update(kind="placeholder")
        samples.append(sample)
        previous = messages
    assert evidence["completed"]["job"] == evidence["job"]
    assert len({s["tools"][0]["execution_id"] for s in samples}) == 1


def _verify_file_selections(workspace, evidence):
    # 在计时结束后独立读回每次冻结的调用与结果，执行回执不得混进模型选集。
    with fixture_catalog_scope():
        resolver = get_session_path_resolver(workspace / ".bkyd/sessions")
        index = resolver.resolve_thread_node(**evidence["target"]) / "rollout/index.sqlite"
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
        expected = []
        for number, call in enumerate(evidence["calls"]):
            if number:
                tool = evidence["tools"][number - 1]
                expected.extend((kind, tool["id"]) for kind in ("tool_call", "tool_result"))
            actual = db.execute(
                "SELECT i.semantic_kind,i.tool_call_id FROM model_calls c "
                "JOIN context_assembly_selections s USING(assembly_id) JOIN item_catalog i ON i.item_id=s.ref_id "
                "WHERE c.model_call_id=? AND s.included=1 AND s.ref_type='canonical_item' "
                "AND i.semantic_kind IN ('tool_call','tool_result') ORDER BY s.plan_ordinal", (call,),
            ).fetchall()
            assert actual == expected
        rows, segments = db.execute(
            "SELECT count(*),sum(member_count/run_length) FROM context_assembly_ranges"
        ).fetchone()
        assert 0 < rows < segments
        return {"rows": rows, "segments": segments}


@pytest.mark.parametrize("chat_backend", [{"tool_continuation": True, "media": True, "assisted_settings": True}], indirect=True)
@pytest.mark.parametrize("kind", MODELS)
def test_tool_continuation_media_replay(request, chat_backend, media_gateway, kind):
    _, workspace, replay = chat_backend
    base, owner, assets = media_gateway
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    directory = run.artifacts_dir
    runtime = run.runtime_root_for_node(request.node.nodeid)
    ports = integration_ports_for_file(path)
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    pid = control_request(address, {"action": "process", "name": "chat_backend", "operation": "status"})["pid"]
    measurement = {
        "sourceSha256": _source(), "platform": platform.platform(), "cpuCount": psutil.cpu_count(),
        "memoryBytes": psutil.virtual_memory().total, "loadAverage": psutil.getloadavg(),
        "transport": "HTTPX exact replay", "build": json.loads((assets / "build-receipt.json").read_text()),
        "kind": kind, "count": COUNT, "samples": [],
    }
    first = len(replay.control.events)
    before = set(replay.artifacts.glob("*.json"))
    try:
        evidence = _drive(run, runtime, ports, replay, base, kind, pid)
        assert evidence["owner"] == owner
        assert {p.stem for p in set(replay.artifacts.glob("*.json")) - before} == set(evidence["calls"])
        measurement.update(request_id=evidence["request_id"], job=evidence["job"], turn=evidence["turn"])
        _verify(evidence, replay.control.events[first:], replay, workspace, measurement["samples"])
        samples = measurement["samples"]
        measurement["requestBytes"] = sum(s["requestBytes"] for s in samples)
        measurement["toolCalls"] = len(samples)
        measurement["modelCalls"] = len(evidence["calls"])
        measurement["settlementMs"] = 1000 * (evidence["completed"]["at"] - samples[-1]["received"])
        measurement["totalMs"] = evidence["completedMs"]
        measurement["backendResources"] = json.loads((directory / "resources-summary.json").read_text())
        writes, = [event["details"] for event in replay.control.events[first:]
                   if event["phase"] == "test.execution.writes" and event["operation_id"] == evidence["target"]["thread_id"]
                   and event["details"]["accepted"]]
        measurement["executionWrites"] = writes
        if kind == "file":
            measurement["selectionRanges"] = _verify_file_selections(workspace, evidence)
        assert writes["session_id"] == evidence["target"]["session_id"]
        assert 0 < writes["peakCount"] <= writes["maxCount"]
        assert 0 < writes["peakBytes"] <= writes["maxBytes"]
        assert writes["accepted"] == writes["committed"] and writes["remainingBytes"] == 0
        assert [d["modelCallId"] for d in writes["dispatches"]] == evidence["calls"]
        for sample, dispatch in zip(samples, writes["dispatches"][1:], strict=True):
            assert dispatch["floor"] <= dispatch["committed"]
            assert dispatch["start"] <= dispatch["end"] <= sample["received"]
            sample["dispatchMs"] = 1000 * (dispatch["end"] - dispatch["start"])
            sample["waitedForCommit"] = dispatch["prior"] < dispatch["floor"]
        measurement["unmeasured"] = ["浏览器服务内部截图与发布的单独时长"]
        assert measurement["settlementMs"] >= 0
        assert measurement["sourceSha256"] == _source()
    finally:
        (directory / "events.json").write_text(json.dumps(replay.control.events[first:]))
        (directory / "measurements.json").write_text(json.dumps(measurement, indent=2))
