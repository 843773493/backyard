"""同一工作台连续续聊，只有模型上游使用手工 SSE 精确回放。"""

import hashlib
import json
import os
import platform
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event

import psutil
import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.web_workbench import (
    web_workbench_assets as web_workbench_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_backend as chat_backend,  # noqa: PLC0414
)
from tests.integration.clients.web.test_basic_chat_tool_loop import (
    chat_loop_web_assets as chat_loop_web_assets,  # noqa: PLC0414
)
from tests.integration.clients.web.test_tool_continuation_history import (
    FILES,
    PROMPT,
    REPLY,
    _drive,
    _size,
    _source,
    _verify,
)
from tests.support.e2e_control.harness import control_request
from tests.support.e2e_control.warm_turn_seed import (
    SEED_TURNS,
    restore_seed,
    save_seed,
    seed_key,
)
from tests.support.e2e_control.warm_turn_timing import LIMITS, summarize, verify_samples
from tests.support.ports import integration_ports_for_file
from tests.support.processes.gateway import close_gateway_process, start_gateway_process
from tests.support.workspaces import (
    install_test_workspace_config,
    prepare_default_test_workspace,
)

COUNT = 40


@pytest.fixture
def warm_history(request, prior, integration_workspace_root_path, integration_config_path):
    if prior != SEED_TURNS + 1 or os.getenv("BACKYARD_WARM_TURN_FIXTURE") != "1":
        return None
    started = time.monotonic()
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    workspace = Path(integration_workspace_root_path)
    assert workspace == run.output_root / "workspace"
    config = Path(integration_config_path)
    prepare_default_test_workspace(
        workspace_root=workspace, template_root=Path("tests/fixtures/workspaces/default_test_workspace"),
        shared_skill_root=Path("resources/skills"),
    )
    install_test_workspace_config(workspace_root=workspace, config_path=config,
                                  schema_path=Path("configs/workspace_schema.jsonc"))
    path = run.output_root / "history-seed.zip"
    key = seed_key(config)
    status, seed = restore_seed(path, workspace / ".bkyd", key=key)
    return path, seed, {"key": key, "status": status, "turns": SEED_TURNS,
                        "prepareMs": (time.monotonic() - started) * 1000}


@pytest.fixture
def chat_backend_backyard_home(request, warm_history):
    run = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    if not warm_history:
        return run.backyard_home_for_node(request.node.getparent(pytest.Module).nodeid)
    # setup_test_config 会重置 pytest 节点自己的 Home，服务组单独持有身份和配置。
    home = run.runtime_root_for_node(request.node.nodeid) / "warm-history-home"
    if warm_history[1]:
        owner = warm_history[1]["previous"]["owner"]
        identity = home / "state/gateway/identity.json"
        identity.parent.mkdir(parents=True, exist_ok=True)
        identity.write_text(json.dumps({"gateway_id": owner["gateway_id"]}))
    return home


def _sample_footprint(data: Path, process: psutil.Process, stop: Event) -> list[tuple[float, int, int, int]]:
    """独立观察整个测试工作区的逻辑大小，记录采样时刻以区分建历史和热续聊。"""
    samples = []
    while not stop.is_set():
        size = 0
        for path in data.rglob("*"):
            try:
                if path.is_file():
                    size += path.stat().st_size
            except FileNotFoundError:
                # WAL 等临时文件可以在枚举与取大小之间消失。
                continue
        samples.append((time.time() * 1000, size, process.memory_info().rss, process.io_counters().write_bytes))
        stop.wait(1)
    return samples


def _fingerprint():
    digest = hashlib.sha256(_source().encode())
    for path in ("test_warm_thread_turn.py", "warm_thread_turn.mjs"):
        digest.update((Path("tests/integration/clients/web") / path).read_bytes())
    for lock in ("uv.lock", "bun.lock"):
        digest.update(Path(lock).read_bytes())
    return digest.hexdigest()


@pytest.mark.parametrize("chat_backend", [{"assisted_settings": True, "tool_continuation": True}],
                         indirect=True, scope="function")
@pytest.mark.parametrize("delay", [0, 3000], ids=["immediate", "spaced"])
@pytest.mark.parametrize("prior", [1, 128], ids=["short", "long"])
def test_warm_thread_turn(chat_backend, chat_backend_backyard_home, chat_loop_web_assets, request, prior, delay,
                          warm_history):
    backend, workspace, replay = chat_backend
    path = Path(request.node.path)
    run = TestRunContext.from_test_file(path).prepare()
    runtime = run.runtime_root_for_node(request.node.nodeid)
    directory = run.artifacts_dir
    ports = integration_ports_for_file(path)
    files = list(FILES)[:1]
    (workspace / files[0]).write_text(FILES[files[0]])
    history, catalog = [], []
    data = workspace / ".bkyd"
    address = json.loads(replay.environment["BACKYARD_E2E_TEST_CONTROL"])
    backend_control = {"action": "process", "name": "chat_backend"}

    def launch(directory):
        return start_gateway_process(
            workspace_root=workspace, default_backend_url=backend, port=ports.port(20),
            backyard_home=chat_backend_backyard_home, artifacts_dir=directory / "gateway",
            extra_env={"BACKYARD_WEB_ASSETS": str(chat_loop_web_assets)},
        )

    evidence = {"source": _fingerprint(), "system": platform.platform(), "prior": prior, "delay": delay,
                "historyMode": "fixture-diagnostic" if warm_history else "full", "transport": "httpx manual SSE",
                "build": json.loads((chat_loop_web_assets / "build-receipt.json").read_text())}
    plan = {"phase": "seed", "files": files, "prompt": PROMPT, "reply": REPLY}
    previous = None
    generated = []
    turns = prior if prior > 1 else 0
    if warm_history:
        path, seed, info = warm_history
        evidence["fixture"] = info
        turns -= SEED_TURNS
        if seed:
            history, catalog, previous = seed["history"], seed["catalog"], seed["previous"]
        else:
            started = time.monotonic()
            build = directory / "seed"
            build.mkdir()
            gateway = launch(build)
            try:
                replay.control.bind_process_control("verify_turn", partial(
                    _verify, replay, files=files, history=history, catalog=catalog, results={}))
                result = _drive(run, runtime, ports, replay, gateway, build, {
                    **plan, "turns": SEED_TURNS, "previous": None,
                })
                generated = result["cases"]
                assert len(generated) == SEED_TURNS
                assert [e["operation_id"] for e in replay.control.events if e["phase"] == "model.request_received"] == [
                    call for case in generated for call in case["calls"]
                ]
                previous = {"owner": result["owner"], "target": result["target"], "lastTurn": generated[-1]["turn"]}
            finally:
                replay.control.unbind_process_control("verify_turn")
                close_gateway_process(gateway)
            control_request(address, {**backend_control, "operation": "stop"})
            save_seed(path, data, key=info["key"], history=history, catalog=catalog, previous=previous)
            control_request(address, {**backend_control, "operation": "start"})
            info["generateMs"] = (time.monotonic() - started) * 1000
    process = psutil.Process(control_request(address, {**backend_control, "operation": "status"})["pid"])
    initial_writes = process.io_counters().write_bytes
    evidence.update(initialBytes=_size(data), initialRssBytes=process.memory_info().rss, load=psutil.getloadavg())
    gateway = launch(directory)
    try:
        replay.control.bind_process_control("verify_turn", partial(
            _verify, replay, files=files, history=history, catalog=catalog, results={}))
        stop = Event()
        with ThreadPoolExecutor(max_workers=1) as observer:
            footprint = observer.submit(_sample_footprint, data, process, stop)
            try:
                offset = time.time() - time.monotonic()
                evidence.update(_drive(run, runtime, ports, replay, gateway, directory, {
                    **plan, "turns": turns, "previous": previous,
                    "warm": {"delay": delay, "count": COUNT, "priorTurns": SEED_TURNS if warm_history else 0},
                }))
                evidence["clockOffsets"] = [offset, time.time() - time.monotonic()]
            finally:
                stop.set()
                evidence["footprintMsBytesRssWrites"] = footprint.result()
        assert abs(evidence["clockOffsets"][1] - offset) < .005
        assert len(evidence["cases"]) == turns
        assert len(history) == 4 * (prior if prior > 1 else 0)
        evidence["cases"] = generated + evidence["cases"]
        summary = evidence["summary"] = verify_samples(
            replay, evidence, history, catalog, offset, seed_prompt=PROMPT, count=COUNT,
        )
        samples = evidence["samples"]
        warm = [row for row in footprint.result() if samples[0]["click"] <= row[0] <= samples[-1]["ready"]]
        assert warm
        evidence.update(sampledPeakBytes=max(row[1] for row in warm), sampledPeakRssBytes=max(row[2] for row in warm))
        if len(samples) == 40:
            evidence["halves"] = [summarize(samples[i:i + 20], count=20) for i in (0, 20)]
        evidence.update(beforeStopBytes=_size(data), rssBytes=process.memory_info().rss,
                        backendWriteBytes=process.io_counters().write_bytes - initial_writes)
    finally:
        (directory / "measurements.json").write_text(json.dumps(evidence, indent=2))
        replay.control.unbind_process_control("verify_turn")
        close_gateway_process(gateway)
    start = time.monotonic()
    control_request(address, {**backend_control, "operation": "stop"})
    evidence.update(stopMs=(time.monotonic() - start) * 1000, settledBytes=_size(data))
    evidence["netBytes"] = evidence["settledBytes"] - evidence["initialBytes"]
    (directory / "measurements.json").write_text(json.dumps(evidence, indent=2))
    # 正式样本均已结束，重开计时单列。新后端与新浏览器必须读回末轮，不能重跑旧请求。
    last = samples[-1]
    reopened = directory / "reopened"
    reopened.mkdir()
    started = time.monotonic()
    restarted = control_request(address, {**backend_control, "operation": "start"})
    assert restarted["port"] == ports.port(0)
    gateway = launch(reopened)
    try:
        evidence["reopened"] = _drive(run, runtime, ports, replay, gateway, reopened, {
            "phase": "reopened", "turns": 0, "files": files, "prompt": PROMPT, "reply": last["reply"],
            "previous": {"owner": evidence["owner"], "target": evidence["target"], "lastTurn": last["turn"]},
        })
        evidence["reopenMs"] = (time.monotonic() - started) * 1000
        assert [e["operation_id"] for e in replay.control.events if e["phase"] == "model.request_received"] == [
            item[0] for item in evidence["arrivals"]
        ]
    finally:
        close_gateway_process(gateway)
        (directory / "measurements.json").write_text(json.dumps(evidence, indent=2))
    assert _fingerprint() == evidence["source"]
    assert all(summary[key][f"firstExcessP{rank}"] == 0 for key, limits in LIMITS.items() for rank in limits), summary
