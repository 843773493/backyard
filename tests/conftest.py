from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from functools import lru_cache
from hashlib import sha1
from pathlib import Path
from uuid import uuid4

import pytest
from dotenv import load_dotenv

from app.core.path_utils import workspace_context
from app.core.workspace_identity import load_or_create_workspace_id
from app.gateway.plugins.packages import PluginPackageStore
from configs.installer import install_bundled_plugins
from tests.harness.python.run_context import TestRunContext, observe_test_path
from tests.support.developer_tools import prepared_developer_tools_installation
from tests.support.fork_deadline import ForkDeadlineRegistry
from tests.support.gateway_config import (
    prepare_test_home,
    write_source_launcher_manifest,
)
from tests.support.processes.scope import capture_test_processes
from tests.support.session_catalog_owner import (
    FixtureCatalogOwner,
    fixture_catalog_scope,
)
from tests.support.workspaces import (
    prepare_test_workspace,
    render_test_workspace_config,
)

pytest_plugins = [
    "tests.harness.performance.plugin",
    "tests.harness.python.integration_gate",
    "tests.harness.python.web_workbench",
    "tests.harness.python.artifacts",
]


@pytest.fixture
def empty_workspace_scope(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """文件工具显式绑定隔离工作区，不借用其它测试目录的 fixture。"""
    root = prepare_test_workspace(
        workspace_root=tmp_path / "workspace",
        template_root=Path.cwd() / "tests/fixtures/workspaces/default_test_workspace",
        template_items=(),
    )
    workspace_id = load_or_create_workspace_id(root)
    with workspace_context(workspace_id, root):
        yield workspace_id, root


@pytest.fixture(scope="session")
def workspace_config_schema() -> dict[str, object]:
    """配置与模型解析用例消费同一正式 schema，不复制合并规则。"""
    from configs.runtime import read_jsonc_object

    return read_jsonc_object(Path.cwd() / "configs/workspace_schema.jsonc")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--prepared-developer-tools-package",
        default=None,
        help="已安装并准备依赖的开发工具插件包目录",
    )


@pytest.fixture(scope="session")
def prepared_developer_tools_package(request: pytest.FixtureRequest) -> Iterator[Path]:
    """一次准备不可变开发工具包，供隔离 Gateway Home 复制使用。"""
    project_root = Path.cwd().resolve()
    prepared_root = request.config.getoption("--prepared-developer-tools-package", default=None)
    if prepared_root:
        installed = prepared_developer_tools_installation(Path(prepared_root))
        root = installed.root
        manifest = installed.manifest
        if manifest.target is None or not (root / "node_modules").is_dir():
            raise ValueError("预备开发工具包缺少目标元数据或已准备的 Node 依赖")
        node_bin = shutil.which("node")
        if node_bin is None:
            raise RuntimeError("开发工具插件测试需要 PATH 中存在 node")
        subprocess.run(
            ["bun", "scripts/plugins/pack-developer-tools.mjs", "--verify-installed", str(root), node_bin],
            cwd=project_root, timeout=60, check=True,
        )
        yield root
        return

    from tests.support.developer_tools import build_developer_tools_package

    context = TestRunContext.from_test_file(Path("tests/conftest.py")).prepare()
    artifacts_dir = context.run_root / "artifacts" / "prepared-developer-tools"
    runtime_dir = context.runtime_root_for_node("prepared-developer-tools")
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    archive = artifacts_dir / "developer-tools.zip"
    receipt = archive.with_suffix(".build-receipt.json")
    build_developer_tools_package(project_root, archive, receipt=receipt)

    node_bin = shutil.which("node")
    if node_bin is None:
        raise RuntimeError("开发工具插件测试需要 PATH 中存在 node")
    previous_node_bin = os.environ.get("BACKYARD_NODE_BIN")
    os.environ["BACKYARD_NODE_BIN"] = node_bin
    try:
        package_store = PluginPackageStore(runtime_dir / "backyard-home" / "plugins" / "packages")
        installed = package_store.install_zip(archive)
    finally:
        if previous_node_bin is None:
            os.environ.pop("BACKYARD_NODE_BIN", None)
        else:
            os.environ["BACKYARD_NODE_BIN"] = previous_node_bin
    shutil.copyfile(receipt, installed.root.with_name(f".{installed.root.name}.build-receipt.json"))
    yield installed.root

# 测试进程显式加载仓库环境；产品运行时只读取 BACKYARD_HOME/config/.env。
load_dotenv(Path.cwd() / ".env", override=False)

CONFIGS_DIR = os.path.join(Path.cwd(), "configs")
TEST_CONFIG_PATH = os.path.join(CONFIGS_DIR, "tests", "workspace", "default.jsonc")


def pytest_collection_modifyitems(config: pytest.Config, items: Sequence[pytest.Item]) -> None:
    """目录表达验证目标；模型模式不改变层级，文件级共享服务在所属层内分组。"""
    if config.getoption("keep_docker_runtime", default=False) and len(items) != 1:
        raise pytest.UsageError(
            "--keep-docker-runtime 只能配合一个已收集的测试使用，避免遗留大量端口进程"
        )
    tests_root = config.rootpath / "tests"
    markers = {"unit": "unit", "contracts": "contract", "integration": "integration", "e2e": "e2e"}
    for item in items:
        if not item.path.is_relative_to(tests_root):
            continue
        layer = item.path.relative_to(tests_root).parts[0]
        if layer in markers:
            item.add_marker(markers[layer])
        if layer in {"integration", "e2e"}:
            suffix = sha1(item.path.as_posix().encode("utf-8")).hexdigest()[:8]
            item.add_marker(pytest.mark.xdist_group(name=f"{layer}_file_{suffix}"))


@pytest.fixture
def text_mutations_factory():
    """仅为显式测试工作区装配正式文件 owner，不替换执行逻辑。"""
    from app.core.workspace_identity import load_or_create_workspace_id
    from app.services.infrastructure.workspace_files.paths import WorkspaceFilePaths
    from app.services.infrastructure.workspace_files.text_owner import (
        WorkspaceTextMutationOwner,
    )

    def create(root: Path) -> WorkspaceTextMutationOwner:
        return WorkspaceTextMutationOwner(paths=WorkspaceFilePaths(
            workspace=root, workspace_id=load_or_create_workspace_id(root), bindings=None,
        ))

    return create


@pytest.fixture
def test_config_path() -> str:
    return TEST_CONFIG_PATH


@pytest.fixture
def fork_deadlines(request: pytest.FixtureRequest) -> Iterator[ForkDeadlineRegistry]:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    deadlines = ForkDeadlineRegistry(context.artifacts_dir)
    try:
        yield deadlines
    finally:
        deadlines.close()


@pytest.fixture
def frozen_provider_wire() -> Callable[[str, str], dict[str, object]]:
    """为不发送 HTTP 的 Saver 用例显式提供冻结 profile 与语义参数。"""
    from tests.support.model_stream.frozen_provider import frozen_provider_wire

    return frozen_provider_wire
@pytest.fixture
def frozen_provider_activation() -> Callable[..., dict[str, object]]:
    """正式 prepare 的显式冻结前置；只消费测试已建立的真实 admission。"""
    from tests.support.model_stream.frozen_provider import (
        create_frozen_provider_activation,
    )

    return create_frozen_provider_activation()


@pytest.fixture
def frozen_summary_prepare(frozen_provider_wire, frozen_provider_activation):
    """独立摘要只经冻结来源和自己的 internal execution 准备。"""
    from tests.support.model_stream.frozen_provider import create_frozen_summary_prepare

    return create_frozen_summary_prepare(frozen_provider_wire, frozen_provider_activation)


@pytest.fixture
def frozen_provider_prepare(frozen_provider_wire, frozen_provider_activation):
    """历史 fixture 经真实封存和 ModelCall 登记激活当前 admission，不发送 Provider 请求。"""
    from tests.support.model_stream.frozen_provider import (
        create_frozen_provider_prepare,
    )

    return create_frozen_provider_prepare(frozen_provider_wire, frozen_provider_activation)


@pytest.fixture
def extension_catalog_policy_resolver():
    """默认仅导航，完整定义须显式搜索或打开可见性。"""
    from app.agents.policy import ToolPolicyResolver

    resolver = ToolPolicyResolver(policy_defaults={"model_visible": False}, policy_rules={}, restrictions={})
    return lambda metadata: {entry.tool_id: resolver.resolve(entry) for entry in metadata}


@pytest.fixture
def registered_tool_set_producer_factory(tmp_path):
    """按测试运行目录建立真实 selection owner，schema 仍由正式 producer 冻结。"""
    from app.agents.policy import ToolMetadata, ToolPolicyResolver
    from app.agents.tool_identity import tool_definition_name
    from app.agents.tool_set_producer import RegisteredToolSetProducer
    from app.services.infrastructure.tool_selection_store import ToolSelectionStore

    store = ToolSelectionStore(backyard_root=tmp_path / ".bkyd")

    def create(tools=()):
        return RegisteredToolSetProducer(
            agent_id="dispatch-test", selection_reader=store,
            policy_resolver=ToolPolicyResolver(
                policy_defaults={}, policy_rules={}, restrictions={},
            ),
            tools=tools, metadata={tool_definition_name(tool): ToolMetadata(
                tool_id=tool_definition_name(tool), origin="builtin", kind="default",
                group_id="filesystem",
            ) for tool in tools},
        )

    return create


def use_config(name: str) -> str:
    return os.path.join(CONFIGS_DIR, "tests", "workspace", f"{name}.jsonc")


@lru_cache(maxsize=16)
def _read_test_config_text(config_path: Path) -> str:
    """复用只读测试配置模板正文；每个用例仍写入自己的工作区副本。"""
    return config_path.read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def test_process_lifetime(test_module_process_lifetime: None) -> Iterator[None]:
    del test_module_process_lifetime
    with capture_test_processes():
        yield


@pytest.fixture(scope="session")
def test_session_port_lifetime() -> Iterator[None]:
    from tests.support.ports import release_all_ports

    try:
        yield
    finally:
        release_all_ports()


@pytest.fixture(scope="module", autouse=True)
def test_module_process_lifetime(
    request: pytest.FixtureRequest, test_session_port_lifetime: None,
) -> Iterator[None]:
    """模块装具的服务先退出，再归还端口；准备失败或中断也走同一清理。"""
    from tests.support.ports import release_ports_for_file

    del test_session_port_lifetime
    try:
        with capture_test_processes():
            yield
    finally:
        release_ports_for_file(Path(request.node.path))


@pytest.fixture(autouse=True)
def session_catalog_owner(
    test_process_lifetime: None,
) -> Iterator[FixtureCatalogOwner]:
    """standalone helper 显式委派本用例 owner；生产 registry scope 会覆盖它。"""
    del test_process_lifetime
    with fixture_catalog_scope() as owner:
        yield owner


@pytest.fixture
def session_bundle_factory() -> Callable[[Path, str], Path]:
    """在显式 sessions 根目录中创建最小合法会话 bundle。"""
    from tests.support.catalog_session_bundle import seed_catalog_session_bundle

    def create(sessions_root: Path, session_id: str) -> Path:
        return seed_catalog_session_bundle(sessions_root, session_id).directory

    return create


@pytest.fixture(autouse=True)
def setup_test_config(
    test_config_path: str,
    source_test_config_template: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    test_process_lifetime: None,
) -> None:
    """每个测试通过独立 BACKYARD_HOME 使用标准 Workspace 配置路径。"""
    del test_process_lifetime
    run_context = TestRunContext.from_test_file(Path(request.node.path))
    configured_home = os.environ.get("BACKYARD_HOME")
    remote_gateway_server = (
        request.node.get_closest_marker("windows_gateway_server") is not None
        and configured_home is not None
        and (Path(configured_home).parent / ".remote-plugin-server-mode").is_file()
    )
    backyard_home = (
        Path(configured_home)
        if remote_gateway_server
        else run_context.backyard_home_for_node(request.node.nodeid)
    )
    observe_test_path(backyard_home, "workspace")
    if backyard_home.exists():
        shutil.rmtree(backyard_home)
    config_root = backyard_home / "config"
    if os.path.exists(test_config_path):
        shutil.copytree(source_test_config_template, config_root)
        (config_root / "workspace.jsonc").write_text(
            render_test_workspace_config(
                _read_test_config_text(Path(test_config_path).resolve()),
            ),
            encoding="utf-8",
        )
    else:
        config_root.mkdir(parents=True)
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))


@pytest.fixture(scope="session")
def source_test_config_template() -> Path:
    """同一测试进程只安装一次模板，各节点复制后独立修改。"""
    context = TestRunContext.from_test_file(Path("tests/conftest.py"))
    home = context.runtime_root_for_node("source-test-config-template") / uuid4().hex
    return prepare_test_home(
        home, gateway_template=(Path(CONFIGS_DIR) / "gateway_inline.jsonc").read_bytes(),
    ).parent


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest) -> Path:
    """把 pytest 临时文件隔离到当前正式测试文件的输出目录。"""
    run_context = TestRunContext.from_test_file(Path(request.node.path))
    temp_root = run_context.runtime_root_for_node(request.node.nodeid) / "tmp"
    if temp_root.exists():
        shutil.rmtree(temp_root)
    temp_root.mkdir(parents=True)
    return temp_root


@pytest.fixture(scope="session", autouse=True)
def runtime_manifest_path(integration_test_gate: None) -> Iterator[Path]:
    """会话独占 manifest，不参与并发重写或 pytest basetemp 的跨会话清理。"""
    context = TestRunContext.from_test_file(Path("tests/conftest.py"))
    manifest = context.runtime_root_for_node("runtime-manifest") / f"runtime-manifest-{uuid4().hex}.json"
    write_source_launcher_manifest(manifest, python_executable=Path(sys.executable))
    previous_manifest = os.environ.get("BACKYARD_RUNTIME_MANIFEST")
    os.environ["BACKYARD_RUNTIME_MANIFEST"] = str(manifest)
    try:
        yield manifest
    finally:
        if previous_manifest is None:
            os.environ.pop("BACKYARD_RUNTIME_MANIFEST", None)
        else:
            os.environ["BACKYARD_RUNTIME_MANIFEST"] = previous_manifest


@pytest.fixture(scope="session")
def team_runtime_manifest_path(runtime_manifest_path: Path, team_bundled_package: dict[str, str]) -> Path:
    manifest = runtime_manifest_path.with_name(f"team-launcher-{uuid4().hex}.json")
    payload = json.loads(runtime_manifest_path.read_text(encoding="utf-8"))
    payload["bundled_plugins"] = [team_bundled_package]
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    return manifest


@pytest.fixture
def bundled_workspace_team(
    setup_test_config: None, team_runtime_manifest_path: Path, team_bundled_package: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Path], None]:
    monkeypatch.setenv("BACKYARD_RUNTIME_MANIFEST", str(team_runtime_manifest_path))

    def install(home: Path) -> None:
        install_bundled_plugins(backyard_home=home, packages=[team_bundled_package])

    install(Path(os.environ["BACKYARD_HOME"]))
    return install


@pytest.fixture(scope="session")
def team_bundled_package(integration_test_gate: None) -> dict[str, str]:
    context = TestRunContext.from_test_file(Path("tests/conftest.py"))
    artifact = context.runtime_root_for_node("team-bundled-package") / uuid4().hex / "team.zip"
    packed = subprocess.run([
        "bun", "-e", ('import { packTeam } from "./plugins/team/assemble.mjs"; '
                     'console.log(JSON.stringify(await packTeam({ output: process.argv.at(-1), bundled: true })));'),
        str(artifact),
    ], check=True, timeout=30, capture_output=True, text=True)
    return {**json.loads(packed.stdout), "archive": str(artifact)}
