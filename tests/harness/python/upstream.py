"""本次 pytest 调用的上游选择。凭据只交给已声明依赖的运行装具。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import pytest
from dotenv import dotenv_values

from tests.harness.python.run_context import TestRunContext

UpstreamMode = Literal["replay", "record", "live"]
_LEGACY = (
    "BACKYARD_RUN_LIVE_MODEL_TESTS", "BACKYARD_CONFIGURATION_LIVE",
    "BACKYARD_E2E_MODEL_STREAM_MODE", "BACKYARD_TEST_MODEL_STREAM_CONFIG",
)
_ACCOUNT_PATHS = ("BACKYARD_HOME", "CODEX_HOME", "CHATGPT_TOKEN_DIR", "CHATGPT_AUTH_FILE")
_SOURCES = pytest.StashKey[dict[str, str]]()


@dataclass(frozen=True, slots=True)
class UpstreamSelection:
    mode: UpstreamMode = "replay"
    dependencies: frozenset[str] = frozenset()
    model_plan: str = "default"
    _sources: dict[str, str] = field(default_factory=dict, repr=False, compare=False)

    def mode_for(self, dependency: str) -> UpstreamMode:
        return self.mode if dependency in self.dependencies else "replay"

    def require_real(self, dependency: str) -> None:
        if self.mode_for(dependency) == "replay":
            raise pytest.UsageError(f"本次用例未授权真实上游 {dependency}")

    def credentials(self, dependency: str, *names: str) -> dict[str, str]:
        self.require_real(dependency)
        if not names or any(not name.endswith("_API_KEY") for name in names):
            raise ValueError("必须指定所需的上游 API 密钥名")
        values = self._sources
        if not all(values.get(name) for name in names):
            values = dotenv_values(Path.cwd() / ".env", interpolate=False) | values
        missing = [name for name in names if not values.get(name)]
        if missing:
            pytest.fail(f"UNMET_PREREQUISITE: 缺少 {', '.join(missing)}", pytrace=False)
        return {name: str(values[name]) for name in names}

    def account_home(self, dependency: str) -> Path:
        self.require_real(dependency)
        return Path(self._sources.get("BACKYARD_HOME") or "~/.backyard").expanduser()

    def codex_home(self) -> Path:
        self.require_real("oauth")
        return Path(self._sources.get("CODEX_HOME") or "~/.codex").expanduser()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--upstream", action="append", choices=("replay", "record", "live"),
        help="默认 replay。record 录制已声明的真实依赖，live 仅验证当前上游。",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "upstream(*dependencies, live_only=False): 本场景允许的真实上游")
    # append 保留解析器实际收到的每次选择，包括项目和环境默认参数。
    parsed = config.getoption("upstream") or []
    raw = config.invocation_params.args
    if "--" in raw:
        raw = raw[:raw.index("--")]
    explicit = [arg for arg in raw if arg == "--upstream" or arg.startswith("--upstream=")]
    if len(parsed) > 1 or len(explicit) > 1:
        raise pytest.UsageError("--upstream 只能指定一次，包括默认参数")
    mode = parsed[0] if parsed else "replay"
    if mode != "replay" and not explicit:
        raise pytest.UsageError("--upstream 必须由本次命令显式指定，禁止通过 addopts 授权")
    worker = getattr(config, "workerinput", None)
    if worker is not None and mode != worker["upstream"] and not config.option.collectonly:
        raise pytest.UsageError("xdist worker 与控制进程的 --upstream 不一致")
    config.option.upstream = "replay" if config.option.collectonly else mode

    for name in _LEGACY:
        if os.environ.get(name):
            raise pytest.UsageError(f"移除 {name}，请通过本次命令的 --upstream 选择上游")

    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    # LiteLLM 的 DEV 模式在首次导入时自动搜索 .env，会把宿主密钥重新交给后续用例和子进程。
    patch.setenv("LITELLM_MODE", "PRODUCTION")
    sources = config.stash[_SOURCES] = {}
    original_home = os.environ.get("BACKYARD_HOME")
    for name in tuple(os.environ):
        if name in _ACCOUNT_PATHS or name.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN")):
            if config.option.upstream != "replay":
                sources[name] = os.environ[name]
            patch.delenv(name)
    # 装具之前的收集和模块导入也不能查到宿主的账号或已安装配置。
    context = TestRunContext.from_test_file(Path("tests/conftest.py"))
    home = context.backyard_home_for_node("upstream")
    patch.setenv("CODEX_HOME", str(home / "codex"))
    patch.setenv("BACKYARD_HOME", str(home))
    if worker is not None:
        sources.update(worker["upstream_account_paths"])
    if original_home and (Path(original_home).parent / ".remote-plugin-server-mode").is_file():
        patch.setenv("BACKYARD_HOME", original_home)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    node.workerinput["upstream"] = node.config.option.upstream
    sources = node.config.stash[_SOURCES]
    node.workerinput["upstream_account_paths"] = {name: sources[name] for name in _ACCOUNT_PATHS if name in sources}


def _selection(item: pytest.Item) -> UpstreamSelection:
    marker = item.get_closest_marker("upstream")
    if marker is None:
        return UpstreamSelection()
    if not marker.args or any(not isinstance(name, str) or not name.strip() for name in marker.args):
        raise pytest.UsageError(f"{item.nodeid} 必须声明上游依赖")
    if set(marker.kwargs) - {"live_only", "model_plan"} or not isinstance(marker.kwargs.get("live_only", False), bool):
        raise pytest.UsageError(f"{item.nodeid} 的 upstream 标记参数无效")
    mode = item.config.option.upstream
    if marker.kwargs.get("live_only") and mode == "record":
        raise pytest.UsageError(f"{item.nodeid} 仅支持 --upstream=live，无法录制")
    return UpstreamSelection(mode, frozenset(marker.args), marker.kwargs.get("model_plan", "default"),
                             item.config.stash[_SOURCES])


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        marker = item.get_closest_marker("upstream")
        if marker and _selection(item).mode == "replay" and marker.kwargs.get("live_only"):
            item.add_marker(pytest.mark.skip(reason="仅现场检查，须显式 --upstream=live"))


@pytest.fixture
def upstream(request: pytest.FixtureRequest) -> UpstreamSelection:
    return _selection(request.node)


@pytest.fixture(scope="module")
def module_upstream(request: pytest.FixtureRequest) -> UpstreamSelection:
    """同一模块的真实后端只能在所有消费者的授权相同时复用。"""
    choices = {_selection(item) for item in request.session.items if item.path == request.path and "module_upstream" in item.fixturenames}
    if len(choices) > 1 and any(choice.mode != "replay" for choice in choices):
        raise pytest.UsageError(f"{request.node.nodeid} 不能共用不同上游范围的模块装具，请分别选择用例")
    return choices.pop() if len(choices) == 1 else UpstreamSelection()
