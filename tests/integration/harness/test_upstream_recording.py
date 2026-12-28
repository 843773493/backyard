"""用独立 pytest 进程通过原收据发布和消费真实 SDK 可读取的受控录制。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from tests.harness.python.run_context import TestRunContext


async def _joint_call(context, environment, run_model, monkeypatch):
    """子进程只替换两个上游出口和 Thread 存储，协商、委派和模型 SDK 都走原入口。"""
    from app.core.identifier import create_prefixed_id
    from app.runtime import voice_live
    from app.runtime.network_proxy import ProxyRoutes
    from app.schemas.internal_v2.message import ComposerInputAccepted
    from app.schemas.voice_calls import VoiceCallRequest
    from app.services.orchestration import voice_calls
    from tests.support import voice_exchange

    desktop = os.environ["INSTRUCTION"] == "desktop"
    expected = 'The two new words are "orange river".' if desktop else "completed"
    exchange = voice_exchange.VoiceExchange(**json.loads(environment["BACKYARD_TEST_VOICE_EXCHANGE"]), tool_model=desktop)
    exchange.bind()
    sends = context.output_root / "voice-sends"
    sid = uuid4().hex

    async def create(_transport, request):
        with sends.open("a") as output:
            output.write("https\n")
        return httpx.Response(201, json={"session": {"id": sid}, "transport": {"type": "webrtc", "sdp": "private-answer"}})

    async def connect(url, **options):
        with sends.open("a") as output:
            output.write("wss\n")
        delta = {"type": "session.input_transcript.delta", "event": 0, "start_ms": 0, "end_ms": 10,
                 "delta": "Read synthetic file."}
        delegated = {"type": "session.delegation.created", "offset_ms": 10}
        return voice_exchange.ReplaySocket(sid, [delta, delta, delegated, delegated], lambda: expected)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", create)
    monkeypatch.setattr(voice_exchange, "_NoRedirect", connect)
    target = VoiceCallRequest(session_id=create_prefixed_id("ses"), thread_id=create_prefixed_id("thr"), sdp="private-offer")
    model = {"api_key": "synthetic-key", "model": "gpt-live-1.2", "endpoint": "https://api.openai.com/v1",
             "proxy_routes": ProxyRoutes(())}
    results = []

    async def submit(session_id, request, *, thread_id):
        assert request.message.content.count("Read synthetic file.") == 1
        results.append(run_model(request.message.content, exchange.call, target, expected))
        return ComposerInputAccepted(
            session_id=session_id, thread_id=thread_id, operation_id=request.operation_id, message_id="mid",
            delivery=request.run.delivery, disposition="opened", received_commit_id=1, revision=1,
            job_id="job", execution_id="execution", turn_id="turn", assembly_id=None, execution_outcome="completed",
        )

    owner = SimpleNamespace(messages=SimpleNamespace(submit_user_message=submit),
                            jobs=SimpleNamespace(advancement_paused=lambda *_: False),
                            saver=SimpleNamespace(execution_output=lambda *args, **kwargs: (results[0], None)))
    async with voice_live.attach(model, target) as (_, session, socket):
        assert json.loads(await anext(socket))["session"]["id"] == session
        handler = voice_calls.Delegations(owner, uuid4().hex, target, socket)
        missing_ack = os.environ["CHECK"] == "missing-ack"
        for _ in range(6 if missing_ack else 7):
            event = json.loads(await anext(socket))
            await handler.receive(event)
        assert results == [expected] and bool(handler.awaiting_ack) == missing_ack
    if os.environ["CHECK"] == "voice-damage":
        (context.artifacts_dir / "voice-asset.json").write_bytes(b"{}")


@pytest.fixture
def project(request: pytest.FixtureRequest):
    root = TestRunContext.from_test_file(request.path).artifacts_dir / "project"
    suite = root / "tests"
    originals = {}
    for source in ("configs/tests/model_stream/model_stream_chat_basic.jsonc",
                   "configs/tests/model_stream/model_stream_schema.jsonc",
                   "tests/fixtures/model_stream/scenarios/basic-text.jsonc",
                   "tests/fixtures/model_stream/handwritten/openai_chat/basic-text.json"):
        target = root / source
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(source, target)
        originals[target] = target.read_bytes()
    (suite / "conftest.py").write_text('pytest_plugins = ["tests.harness.python.upstream", "tests.harness.python.artifacts"]\n')
    (suite / "test_case.py").write_text('''
import os
import json
from pathlib import Path

import httpx
import pytest
from openai import OpenAI

from app.testing.model_stream import (
    ModelCallIdentity, ModelStreamHTTPTransport, chat_completion_frames, get_protocol_codec,
    load_model_stream_config, load_scenario, replay_model_call,
)
from tests.harness.python.upstream_assets import register_recording
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamRecording, prepare_e2e_model_stream_config


JOINT = os.environ["JOINT"] == "1"


@pytest.mark.upstream(*(("voice", "model") if JOINT else ("model",)))
def test_case(request, upstream, monkeypatch):
    context = TestRunContext.from_test_file(request.path)
    config = Path("configs/tests/model_stream/model_stream_chat_basic.jsonc")
    if JOINT:
        import asyncio
        from app.runtime.network_proxy import ProxyRoutes
        from tests.integration.harness.test_upstream_recording import _joint_call
        from tests.support.voice_live_upstream import LiveVoiceUpstream

        live = LiveVoiceUpstream(context.backyard_home, context.artifacts_dir, ProxyRoutes(()), None)
        answer = "orange river" if os.environ["INSTRUCTION"] == "desktop" else "completed"
        env, seed = live.scenario(request, upstream, operation="call", phrase="Read synthetic file.", answer=answer,
                                  audio_sha256="synthetic", model_source=config, inputs=os.environ["INSTRUCTION"],
                                  seed=314 if upstream.mode != "replay" else 0)
        assert seed == 314
        def run(content, voice, target, expected):
            return run_model(context, env["BACKYARD_TEST_MODEL_STREAM_CONFIG"], content, voice, target, expected)
        asyncio.run(_joint_call(context, env, run, monkeypatch))
        return
    runtime = context.runtime_root_for_node(request.node.nodeid)
    nodes = (request.node.nodeid,)
    recording = ModelStreamRecording.start(
        context, config, upstream=upstream, nodes=nodes,
        inputs={"instruction": os.environ["INSTRUCTION"]}, artifacts_dir=context.artifacts_dir,
    )
    selected = recording.replay_root(runtime)
    register_recording(request.config, nodes, recording)
    config = prepare_e2e_model_stream_config(config, runtime_root=runtime, artifacts_dir=context.artifacts_dir,
                                             upstream=upstream, recorded_fixture_root=selected)
    run_model(context, config, "synthetic request")
    if os.environ["CHECK"] == "publish":
        import tests.harness.python.upstream_assets as owner
        original = owner.atomic_write

        def interrupted(path, data):
            if path == recording.cache.index:
                raise OSError("synthetic-disk-failure")
            original(path, data)

        owner.atomic_write = interrupted


def run_model(context, config, message, voice=None, target=None, expected="completed"):
    transport = load_model_stream_config(config).transport
    scenario = load_scenario(transport.fixture_root, transport.scenario_id)

    def respond(request):
        with (context.output_root / "sends").open("a") as log:
            log.write("sent\\n")
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "user":
            delta = {"tool_calls": [{"index": 0, "id": "file", "type": "function",
                     "function": {"name": "read", "arguments": "{}"}}]}
            finish = "tool_calls"
        else:
            delta, finish = {"content": expected}, "stop"
        frames = chat_completion_frames(response_id="resp", model="fixture-chat", deltas=[delta], finish_reason=finish)
        codec = get_protocol_codec("openai_chat_sse")
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=b"".join(codec.encode(frame) for frame in frames))

    owner = ModelStreamHTTPTransport(scenario=scenario, mode=transport.mode, replay_policy=transport.replay_policy,
                                    artifact_root=transport.artifact_root, sync_live_transport=httpx.MockTransport(respond))
    if voice and voice.tool_model:
        from functools import partial
        from tests.e2e.clients.web.cua_voice_inputs import desktop_response
        owner.observe_response = partial(desktop_response, call=voice)
    messages = [{"role": "user", "content": message}]
    answer = None
    with OpenAI(base_url="https://provider.invalid/v1", api_key="synthetic-key", max_retries=0,
                http_client=httpx.Client(transport=owner)) as client:
        def call(index):
            number = os.getpid()
            identity = ModelCallIdentity(target.session_id if target else f"ses_000000004000700080000000{number:08x}",
                                         target.thread_id if target else f"thr_000000004000700080000000{number:08x}",
                                         f"00000000-4000-7000-8000-{number:08x}{index:04x}")
            with replay_model_call(identity):
                return list(client.chat.completions.create(model="fixture-chat", stream=True, messages=messages))
        tool, = call(1)[0].choices[0].delta.tool_calls
        assert tool.function.name == "read"
        filename = context.output_root / "synthetic.txt"
        filename.write_text(os.environ["TOOL_RESULT"])
        messages.extend([{"role": "assistant", "tool_calls": [{"type": "function", "id": tool.id,
                           "function": tool.function.model_dump()}]},
                         {"role": "tool", "tool_call_id": tool.id, "content": filename.read_text()}])
        if os.environ["CHECK"] != "omit":
            answer = call(2)[0].choices[0].delta.content
            assert answer == expected
    if os.environ["CHECK"] == "failure":
        pytest.fail("controlled business failure")
    if os.environ["CHECK"] == "damage":
        next(transport.artifact_root.glob("basic-text-*.json")).unlink()
    return answer
''', encoding="utf-8")
    output = root / "out/tests/test_case"

    def run(*args, ok=True, check="", instruction="read", result="approved", joint=False):
        run_id = uuid4().hex
        command = [sys.executable, "-m", "pytest", "-q", "--import-mode=importlib", "tests", *args]
        completed = subprocess.run(command, cwd=root, check=False, capture_output=True, text=True, timeout=45, env=os.environ | {
            "PYTHONPATH": str(Path.cwd()), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "",
            "BACKYARD_TEST_RUN_ID": run_id, "BACKYARD_TEST_PERF_DIR": "",
            "CHECK": check, "INSTRUCTION": instruction, "TOOL_RESULT": result, "JOINT": str(int(joint)),
            "LITELLM_LOCAL_MODEL_COST_MAP": "true",
        })
        (root / f"{run_id}.json").write_text(json.dumps({"command": command, "exit_code": completed.returncode,
            "stdout": completed.stdout, "stderr": completed.stderr}))
        assert completed.returncode == (0 if ok else 1), completed.stdout + completed.stderr
        assert all(target.read_bytes() == initial for target, initial in originals.items())
        return json.loads((output / json.loads((output / "latest.json").read_text())["run"]).read_text())

    return output, run


def test_automatic_model_recording_is_published_only_after_success_and_replayed_across_processes(project):
    output, run = project
    run(ok=False)
    assert not (output / "sends").exists()
    recorded = run("--upstream=record")["upstream"]
    assert recorded["sent"] == 2 and recorded["manifest"]
    index = output / "upstream/index.json"
    original = index.read_bytes()
    recorded_run = output / json.loads((output / "latest.json").read_text())["run"]
    for fault, reason in (("failure", "business_incomplete"), ("damage", "FileNotFoundError"), ("publish", "OSError")):
        failed = run("--upstream=record", check=fault, ok=False)
        assert failed["upstream"]["sent"] == 2 and failed["upstream"]["error"] == reason
        assert not failed["upstream"]["accepted"] and failed["upstream"]["manifest"] is None
        if fault != "failure":
            assert failed["business_status"] == "passed"
        assert index.read_bytes() == original
    run("--upstream=live")
    assert index.read_bytes() == original
    assert (output / "sends").read_text().count("sent") == 10
    run(ok=False, instruction="write")
    run(ok=False, result="denied")
    omitted = run(ok=False, check="omit")
    assert omitted["business_status"] == "passed" and omitted["upstream"]["remaining"] == 1
    assert not recorded_run.exists()
    replay = run()["upstream"]
    assert replay["sent"] == 0 and replay["manifest"] == recorded["manifest"]
    assert (output / "sends").read_text().count("sent") == 10
    assert not list((output / "runs").glob("*/nodes/*/artifacts/model-stream/basic-text-*.json"))


def test_voice_and_model_use_one_snapshot_after_both_finish(project):
    output, run = project
    recorded = run("--upstream=record", joint=True)["upstream"]
    assert recorded["sent"] == recorded["model"]["sent"] == 2 and recorded["manifest"]
    index = output / "upstream/index.json"
    original = index.read_bytes()
    entry, = json.loads(original)["entries"].values()
    assert entry["manifest"]["dependencies"] == ["model", "voice"]
    assert set(entry["manifest"]["assets"]) == {"voice", "cassette", "response/0", "response/1"}
    for fault in ("damage", "voice-damage", "missing-ack"):
        failure = run("--upstream=record", joint=True, check=fault, ok=False)
        assert failure["business_status"] == "passed" and not failure["upstream"]["accepted"]
        assert failure["upstream"]["sent"] == failure["upstream"]["model"]["sent"] == 2
        assert failure["upstream"]["manifest"] is None
        if fault == "missing-ack":
            assert failure["upstream"]["model"]["accepted"] and not failure["upstream"].get("confirmed")
        assert index.read_bytes() == original
    live = run("--upstream=live", joint=True)["upstream"]
    assert live["manifest"] is None and index.read_bytes() == original
    run(joint=True, instruction="changed", ok=False)
    replay = run(joint=True)["upstream"]
    assert replay["sent"] == replay["model"]["sent"] == 0
    assert replay["manifest"] == recorded["manifest"] and replay["confirmed"]
    assert (output / "sends").read_text().count("sent") == 10
    assert (output / "voice-sends").read_text().splitlines() == ["https", "wss"] * 5
    for asset in (output / "upstream/objects").iterdir():
        assert all(value not in asset.read_bytes() for value in (b"private-offer", b"private-answer", b"synthetic-key"))


def test_desktop_model_reply_and_current_call_share_one_recording(project):
    output, run = project
    options = {"joint": True, "instruction": "desktop"}
    recorded = run("--upstream=record", **options)["upstream"]
    index = output / "upstream/index.json"
    original = index.read_bytes()
    assert recorded["manifest"] and recorded["confirmed"]
    failed = run("--upstream=record", **options, check="missing-ack", ok=False)["upstream"]
    assert not failed["accepted"] and not failed["manifest"] and index.read_bytes() == original
    replay = run(**options)["upstream"]
    assert replay["confirmed"] and replay["sent"] == replay["model"]["sent"] == 0
    assert replay["manifest"] == recorded["manifest"] and replay["public_sha256"] == recorded["public_sha256"]
    assert replay["model_call_id"] != recorded["model_call_id"]
    assert replay["model_call_id"] == replay["model"]["attempts"][-1]["model_call_id"]
