"""真实双工作区挂载、模型回放及按 owner 验证关闭顺序的测试装具。"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from app import container as container_module
from app import main
from app.container import AppContainer
from app.core.path_utils import (
    get_workspace_id,
    get_workspace_root,
)
from app.core.session_thread_context import current_session_thread_owner
from app.core.workspace_identity import load_or_create_workspace_id
from app.runtime import provider_model
from app.services.infrastructure.resource_platform.bootstrap import ResourcePlatform
from app.testing.model_stream import (
    build_cassette,
    chat_completion_frames,
)
from app.workspace_lifecycle import WorkspaceLifespan
from configs.installer import install_user_configuration
from tests.harness.python.run_context import TestRunContext
from tests.support.model_stream.config import ModelStreamReplay
from tests.support.workspaces import (
    prepare_default_test_workspace,
    render_test_workspace_config,
)


def _plan_model_call(
    replay: ModelStreamReplay, container: AppContainer, session_id: str, thread_id: str,
    *, response_status: int = 200,
) -> str:
    selected = container.session_service.path_resolver.thread_selection(session_id, thread_id)
    provider = container.config_service.get_agent_runtime_config(selected.agent_id, selected.model_plan_id)["models"][0]
    interaction = build_cassette(
        asset_id="mounted-workspace", model=provider["model"],
        url=provider["endpoint"].rstrip("/") + "/chat/completions",
        status=response_status,
        frames=chat_completion_frames(
            response_id="mounted-workspace", model=provider["model"],
            deltas=({"role": "assistant", "content": f"工作区 {container.workspace_id} 的真实编译图"},),
            finish_reason="stop",
        ),
    ).raw["interactions"][0]
    call_id, = replay.control.plan_model_calls(session_id, thread_id, [interaction])
    return call_id


@dataclass
class MountedCase:
    roots: dict[str, Path]
    containers: list[AppContainer] = field(default_factory=list)
    closed: list[tuple[str, str]] = field(default_factory=list)
    close_started: list[str] = field(default_factory=list)
    compiled: list[tuple[str, Path, str, str]] = field(default_factory=list)
    fail_second: bool = False


@pytest.fixture
def mounted_case(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    install_user_configuration(config_root=context.boxteam_home / "config", profile="default", project_root=context.project_root)
    roots = {}
    for name in ("a", "b"):
        root = context.workspace_root / name
        prepare_default_test_workspace(workspace_root=root, template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace")
        (root / ".boxteam/workspace-identity.json").unlink(missing_ok=True)
        roots[load_or_create_workspace_id(root)] = root
    monkeypatch.setenv("BOXTEAM_HOME", str(context.boxteam_home))
    # 旧进程根刻意指向未挂载目录，任何隐式回退都会破坏隔离或在此留下数据。
    unmounted_root = context.workspace_root / "unmounted-process-default"
    monkeypatch.setenv("WORKSPACE_ROOT", str(unmounted_root))
    monkeypatch.setenv("BOXTEAM_MOUNTED_WORKSPACES", json.dumps([{"workspace_id": identity, "workspace_root": str(root), "config_candidate_ref": None, "config_generation": None, "config_fencing_token": None} for identity, root in roots.items()]))
    monkeypatch.setattr(main, "_model_stream_controller", None)
    case = MountedCase(roots)
    factory = container_module.build_app_container
    platform_close = ResourcePlatform.close

    async def close_platform(platform):
        owner = next(container for container in case.containers if container.resource_platform is platform)
        case.closed.append((owner.workspace_id, "platform"))
        await platform_close(platform)

    monkeypatch.setattr(ResourcePlatform, "close", close_platform)
    original_close = WorkspaceLifespan.close

    async def close_workspace(workspace):
        case.close_started.append(workspace.container.workspace_id)
        await original_close(workspace)

    monkeypatch.setattr(WorkspaceLifespan, "close", close_workspace)

    def build(**kwargs):
        container = factory(**kwargs)
        case.containers.append(container)
        drain = container.job_service.force_interrupt_active
        shutdown = container.agent_execution_service.shutdown
        validate = container.config_service.validate_workspace_config

        async def drain_jobs(**options):
            case.closed.append((container.workspace_id, "jobs"))
            await drain(**options)

        async def shutdown_runtime():
            case.closed.append((container.workspace_id, "runtime"))
            await shutdown()

        def validate_config():
            validate()
            if case.fail_second and len(case.containers) == 2:
                raise RuntimeError("第二工作区启动校验失败")

        monkeypatch.setattr(container.job_service, "force_interrupt_active", drain_jobs)
        monkeypatch.setattr(container.agent_execution_service, "shutdown", shutdown_runtime)
        monkeypatch.setattr(container.config_service, "validate_workspace_config", validate_config)
        return container

    monkeypatch.setattr(container_module, "build_app_container", build)

    model_builder = provider_model.build_model_from_provider
    def model_runtime(*args, **kwargs):
        owner = current_session_thread_owner()
        assert owner is not None
        identity, root = get_workspace_id(), get_workspace_root()
        assert roots[identity] == root
        case.compiled.append((identity, root, owner.session_id, owner.thread_id))
        return model_builder(*args, **kwargs)

    # 只观察真实编译绑定；模型请求沿共用 model_stream 和实际 SDK 流转。
    monkeypatch.setattr(provider_model, "build_model_from_provider", model_runtime)
    yield case
    assert not unmounted_root.exists(), "Backend 不得使用未挂载的进程默认根"


@pytest.fixture
def maintenance_case(mounted_case: MountedCase) -> MountedCase:
    # 关闭验收只创建 Session，不调用模型或读取个人 Provider 凭据。
    config = json.loads(render_test_workspace_config(
        (Path.cwd() / "configs/tests/workspace/default.jsonc").read_text(encoding="utf-8"),
    ))
    for provider in config["settings"]["workspace"]["llm"]["providers"].values():
        profile_name = provider["config_ref"].removeprefix("#/profiles/")
        options = config["profiles"][profile_name]["settings"]["model_options"]
        options["api_key"] = ""
        options.pop("auth", None)
    for root in mounted_case.roots.values():
        (root / ".boxteam/workspace.jsonc").write_text(json.dumps(config, ensure_ascii=False) + "\n")
    return mounted_case


def assert_closed(case: MountedCase, *, retried_jobs: str | None = None):
    identities = list(case.roots)
    assert case.close_started[:len(identities)] == list(reversed(identities))
    assert {identity for identity, _phase in case.closed} == set(identities)
    for identity in identities:
        phases = ("jobs", "jobs", "runtime", "platform") if identity == retried_jobs else ("jobs", "runtime", "platform")
        # 不同挂载可交错完成；同一挂载的完整阶段、次数与依赖顺序保持精确。
        assert [phase for owner, phase in case.closed if owner == identity] == list(phases)
    for container in case.containers:
        assert container.agent_execution_service._sweep_task is None
        assert container.resource_platform.process_root_scope.is_closed
        assert container.session_catalog_service.operations._worker_task is None
        with pytest.raises(RuntimeError, match="已关闭|closed"):
            _ = container.session_catalog.resolver.catalog_store.connection
    assert main.app.state.workspace_container_registry is None
