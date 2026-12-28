from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from app.testing.model_stream import (
    build_cassette,
    load_cassette_from_object,
    load_model_stream_config,
    load_scenario,
    responses_frames,
)
from app.testing.model_stream.config import DEFAULT_FIXTURE_ROOT
from app.testing.model_stream.matcher import semantic_target
from app.testing.model_stream.recording import validate_recording
from configs.runtime import read_jsonc_object
from tests.harness.python.retention import write_receipt
from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream import UpstreamSelection
from tests.harness.python.upstream_assets import ScenarioCache, register_recording
from tests.support.e2e_control.harness import E2ETestControlHarness
from tests.support.ports import TestFilePorts
from tests.support.processes.gateway import (
    LOCAL_TOKEN_HEADERS,
    close_gateway_process,
    start_gateway_process,
)

_FIXED_REPLAY = UpstreamSelection()


@pytest.fixture(scope="module", name="e2e_workspace_config_path")
def live_workspace_config(e2e_workspace_config_path: str, e2e_service_ports: TestFilePorts) -> str:
    """这些用例跨多次模型调用核对日志，保留本次测试的多轮记录。"""
    path = Path(e2e_workspace_config_path)
    source = read_jsonc_object(path)
    workspace = source["settings"]["workspace"]
    workspace.setdefault("runtime", {}).setdefault("gateway", {}).setdefault("connection", {})["url"] = (
        f"http://127.0.0.1:{e2e_service_ports.port(1)}"
    )
    workspace["logging"] = {"llm_requests": {"retention": {"max_records": 32, "max_bytes": 32 * 1024 * 1024}}}
    path.write_text(json.dumps(source, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return e2e_workspace_config_path


@pytest.fixture
async def gateway_client(
    e2e_backend_process: object,
    e2e_workspace_root_path: str,
    e2e_service_ports: TestFilePorts,
    client_base_url: str,
) -> AsyncIterator[httpx.AsyncClient]:
    gateway = start_gateway_process(
        workspace_root=Path(e2e_workspace_root_path),
        default_backend_url=client_base_url,
        port=e2e_service_ports.port(1),
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway.port}", headers=LOCAL_TOKEN_HEADERS, timeout=30, trust_env=False,
        ) as client:
            yield client
    finally:
        close_gateway_process(gateway)


@dataclass(frozen=True, slots=True)
class ModelStreamReplay:
    control: E2ETestControlHarness
    config_path: Path
    artifacts: Path
    planned: set[str] = field(default_factory=set)
    cache: None = field(default=None, init=False)

    @property
    def environment(self) -> dict[str, str]:
        return {**self.control.environment, "BACKYARD_TEST_MODEL_STREAM_CONFIG": str(self.config_path)}

    def plan_responses(self, session: str, thread: str, outputs: list[str | list[dict]]) -> list[str]:
        """只规划固定 Responses 输出。工具执行和下一轮输入仍由本次 Agent 产生。"""
        template = load_scenario(DEFAULT_FIXTURE_ROOT, "responses-reasoning-tool").cassette
        protocol, url, model = semantic_target(template)
        entries = []
        for index, output in enumerate(outputs):
            identity = f"{thread}-{index}"
            if isinstance(output, str):
                output = [{"type": "message", "id": f"msg-{identity}", "role": "assistant", "status": "completed",
                           "content": [{"type": "output_text", "text": output, "annotations": []}]}]
            frames = responses_frames(response_id=f"resp-{identity}", model=model, output=output)
            item = build_cassette(asset_id="planned-responses", model=model, url=url, protocol=protocol, frames=frames)
            entries.append({**item.raw["interactions"][0], "protocol": protocol})
        calls = self.control.plan_model_calls(session, thread, entries)
        self.planned.update(calls)
        return calls

    def receipt(self) -> dict:
        captured = {path.stem for path in self.artifacts.glob("*.json")}
        return {
            "schema_version": 1, "mode": "replay", "dependency": "model", "source": "handwritten",
            "accepted": bool(self.planned) and captured == self.planned,
            "sent": 0, "planned": len(self.planned), "replayed": len(captured), "usage": None,
        }

    def publish(self, receipt: dict) -> None:
        raise RuntimeError("手写响应不得发布到上游录制缓存")


@pytest.fixture(scope="module")
def fixed_provider(request: pytest.FixtureRequest, module_upstream: UpstreamSelection) -> Iterator[ModelStreamReplay | None]:
    """声明固定响应的业务只切换模型出口；访问现场须单独选择 live。"""
    if module_upstream.mode_for("model") == "live":
        yield None
        return
    if module_upstream.mode_for("model") == "record":
        pytest.fail("该专项使用固定响应，现场检查请选择 --upstream=live", pytrace=False)
    context = TestRunContext.from_test_file(request.path)
    with model_stream_replay(
        context.run_root / "artifacts", runtime_root=context.runtime_root_for_node(request.node.nodeid),
        business_assertion=request.node.nodeid,
    ) as replay:
        nodes = tuple(item.nodeid for item in request.session.items if item.path == request.path
                      and "fixed_provider" in item.fixturenames)
        register_recording(request.config, nodes, replay)
        yield replay


@contextmanager
def model_stream_replay(
    artifacts_dir: Path, *, runtime_root: Path, business_assertion: str,
) -> Iterator[ModelStreamReplay]:
    """管理业务测试共用的精确回放资产、配置与控制端生命周期。"""
    fixture_root = runtime_root / "model-stream-fixture"
    (fixture_root / "scenarios").mkdir(parents=True, exist_ok=True)
    cassette = json.loads((Path.cwd() / "tests/fixtures/model_stream/handwritten/openai_chat/basic-text.json").read_text(encoding="utf-8"))
    # loader 要求非空资产；占位身份不能匹配产品 owner，不提供兜底响应。
    cassette["interactions"][0]["identity"] = {
        "session_id": "ses_00000000400070008000000000000000",
        "thread_id": "thr_00000000400070008000000000000000",
        "model_call_id": "00000000-4000-7000-8000-000000000000",
    }
    cassette_path = fixture_root / "calls.json"
    cassette_path.write_text(json.dumps(cassette, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (fixture_root / "scenarios/basic-chat-tool-loop.jsonc").write_text(json.dumps({
        "scenario_id": "basic-chat-tool-loop", "asset": "calls.json",
        "business_assertion": business_assertion,
    }) + "\n", encoding="utf-8")
    control = E2ETestControlHarness(runtime_root / "test-control")
    try:
        control.bind_cassette(cassette_path)
        config = prepare_e2e_model_stream_config(
            Path.cwd() / "configs/tests/model_stream/model_stream_web_basic_chat_tool_loop.jsonc",
            runtime_root=runtime_root, artifacts_dir=artifacts_dir,
            exact_fixture_root=fixture_root,
        )
        control.start()
        yield ModelStreamReplay(control, config, artifacts_dir / "model-stream")
    finally:
        control.close()


def _object(value: object, *, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} 必须是 JSON object")
    return value


def prepare_e2e_model_stream_config(
    source_path: Path | str,
    *,
    runtime_root: Path,
    artifacts_dir: Path,
    upstream: UpstreamSelection = _FIXED_REPLAY,
    exact_fixture_root: Path | None = None,
    recorded_fixture_root: Path | None = None,
) -> Path:
    """配置及录制产物归调用方的运行目录，不改写源配置或长期 fixture。"""

    source = Path(source_path).expanduser().resolve()
    config = read_jsonc_object(source)
    model_stream = _object(config.get("model_stream"), label="model_stream")
    transport = _object(
        model_stream.get("transport"),
        label="model_stream.transport",
    )
    if transport.get("mode") != "replay":
        raise ValueError("测试配置只能声明 replay，真实请求须通过 --upstream 显式选择")
    dependencies = upstream.dependencies & {"model", "composer_prediction"}
    if len(dependencies) > 1:
        raise ValueError("不同模型用途须使用独立的上游装具")
    mode = upstream.mode if dependencies else "replay"
    if recorded_fixture_root is not None and (not dependencies or mode != "replay" or exact_fixture_root):
        raise ValueError("已录制资产仅供声明了模型依赖的自动回放场景使用")
    if exact_fixture_root is not None:
        if mode != "replay":
            raise ValueError("精确产品 E2E 只能使用 replay，禁止触发真实 Provider")
        transport["fixture_root"] = str(exact_fixture_root)
        transport["replay"] = {"policy": "call_identity"}
    elif dependencies:
        scenario_id = str(transport["scenario_id"])
        template = load_scenario(str(transport.get("fixture_root", DEFAULT_FIXTURE_ROOT)), scenario_id)
        target = semantic_target(template.cassette)
        if mode == "replay":
            if recorded_fixture_root is None:
                raise ValueError(f"场景 {scenario_id} 缺少可用的本机录制")
            recorded = load_scenario(recorded_fixture_root, scenario_id)
            if recorded.cassette.metadata["source"] != "recorded" or semantic_target(recorded.cassette) != target:
                raise ValueError(f"场景 {scenario_id} 资产来源或目标与模板不符")
            transport["fixture_root"] = str(recorded_fixture_root.resolve())
        transport["replay"] = {
            "policy": "semantic", "purpose": "composer_prediction" if "composer_prediction" in dependencies else "agent",
        }
    transport["mode"] = "off" if mode == "live" else mode

    recording = _object(
        transport.get("recording", {}),
        label="model_stream.transport.recording",
    )
    recording["artifact_root"] = str((artifacts_dir / "model-stream").resolve())
    transport["recording"] = recording

    raw_schema = config.get("$schema")
    if not isinstance(raw_schema, str) or not raw_schema:
        raise ValueError(f"model stream 配置缺少有效 $schema: {source}")
    schema_source = (source.parent / raw_schema).resolve()
    if not schema_source.is_file():
        raise FileNotFoundError(
            f"model stream 配置 schema 不存在: config={source} schema={schema_source}"
        )

    config_root = runtime_root / "model-stream-config"
    config_root.mkdir(parents=True, exist_ok=True)
    runtime_schema = config_root / "model_stream_schema.jsonc"
    runtime_config = config_root / "model_stream.jsonc"
    shutil.copyfile(schema_source, runtime_schema)
    config["$schema"] = runtime_schema.name
    runtime_config.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return runtime_config


@dataclass
class ModelStreamRecording:
    """仅选择和发布一组模型调用。业务成功与否由原 pytest 收据决定。"""

    mode: str
    artifacts: Path
    cache: ScenarioCache | None
    scenario_id: str
    target: tuple[str, str, str]

    @classmethod
    def from_template(cls, source: str | Path, *, mode: str, artifacts_dir: Path) -> ModelStreamRecording:
        """联合场景由外层一次选择清单，模型仍按原模板核对协议和目标。"""
        config = load_model_stream_config(source).transport
        if config.mode != "replay" or not config.scenario_id:
            raise ValueError("模型场景模板必须为 replay")
        template = load_scenario(config.fixture_root, config.scenario_id)
        return cls(mode, artifacts_dir / "model-stream", None, config.scenario_id, semantic_target(template.cassette))

    @classmethod
    def start(
        cls, context: TestRunContext, source: str | Path, *, upstream: UpstreamSelection,
        nodes: tuple[str, ...], inputs: object, artifacts_dir: Path,
    ) -> ModelStreamRecording:
        if upstream.dependencies not in ({"model"}, {"composer_prediction"}):
            raise ValueError("模型场景不能单独结算其它依赖")
        recording = cls.from_template(source, mode=upstream.mode, artifacts_dir=artifacts_dir)
        recording.cache = None if upstream.mode == "live" else ScenarioCache(
            context, nodes=nodes, dependencies=upstream.dependencies, inputs={
                "version": 1, "plan": upstream.model_plan, "scenario": recording.scenario_id,
                "target": recording.target, "inputs": inputs,
            },
        )
        return recording

    def replay_root(self, runtime_root: Path, *, assets: dict[str, bytes] | None = None) -> Path | None:
        if self.mode != "replay":
            return None
        if assets is None:
            assets, _ = self.cache.read()
        root = runtime_root / "recorded-model"
        cassette = json.loads(assets["cassette"])
        for index, entry in enumerate(cassette["interactions"]):
            entry["response"] = json.loads(assets[f"response/{index}"])
        self._validate(cassette)
        write_receipt(root / "calls.json", cassette)
        write_receipt(root / "scenarios" / f"{self.scenario_id}.jsonc", {
            "scenario_id": self.scenario_id, "asset": "calls.json",
        })
        return root

    def _validate(self, cassette: dict) -> None:
        loaded = load_cassette_from_object(cassette)
        if semantic_target(loaded) != self.target:
            raise ValueError("资产目标与当前模型场景不匹配")
        validate_recording(loaded)

    def receipt(self) -> dict:
        """先核对出口收据，即使业务失败或发布中断也能独立查看实际发送。"""
        receipt = json.loads((self.artifacts / "receipt.json").read_bytes())
        receipt["source"] = "local" if self.mode == "replay" else "provider"
        if (receipt["schema_version"] != 1 or receipt["mode"] != self.mode
                or receipt["dependency"] != "model" or not receipt["accepted"]):
            receipt["accepted"] = False
        return receipt

    def assets(self, receipt: dict) -> dict[str, bytes]:
        """只有已通过的场景才读取并校验本次暂存。"""
        attempts = receipt["attempts"]
        if not attempts or receipt["sent"] != len(attempts):
            raise ValueError("模型录制与实际发送次数不符")
        interactions = []
        for row in attempts:
            name = row["asset"]
            if not name or Path(name).name != name or row["status"] != "complete":
                raise ValueError("模型录制缺少已完成的交互")
            payload = (self.artifacts / name).read_bytes()
            if sha256(payload).hexdigest() != row["asset_sha256"]:
                raise ValueError("模型录制暂存摘要不匹配")
            raw = json.loads(payload)
            entry, = raw["interactions"]
            if any(entry["identity"][key] != row[key] for key in ("model_call_id", "thread_id", "session_id")):
                raise ValueError("模型录制与本次发送身份不符")
            interactions.append(entry)
        cassette = {**raw, "interactions": interactions}
        self._validate(cassette)
        # 大响应按内容独立复用，调用身份、请求摘要和因果顺序保留在本组。
        assets = {f"response/{i}": json.dumps(entry.pop("response"), ensure_ascii=False).encode()
                  for i, entry in enumerate(interactions)}
        assets["cassette"] = json.dumps(cassette, ensure_ascii=False).encode()
        return assets

    def publish(self, receipt: dict) -> None:
        self.cache.publish(self.assets(receipt))
