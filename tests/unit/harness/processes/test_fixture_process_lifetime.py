from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from tests.support.terminal_runtime import workspace_mounts


@dataclass
class DualTerminalStartup:
    fixture: Generator[list[tuple[str, object, Path]], None, None]
    services: list[Mock]
    start: Mock
    stop: Mock


@pytest.fixture
def dual_terminal_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> DualTerminalStartup:
    services = [Mock(name=name) for name in ("plugin-a", "plugin-b")]
    context = Mock()
    context.workspace_root = tmp_path / "workspace"
    context.artifacts_dir = tmp_path / "artifacts"
    context.prepare.return_value = context
    monkeypatch.setattr(workspace_mounts, "TestRunContext", SimpleNamespace(
        from_test_file=Mock(return_value=context),
    ))
    monkeypatch.setattr(workspace_mounts, "prepare_test_workspace", Mock())
    monkeypatch.setattr(workspace_mounts, "load_or_create_workspace_id", lambda root: f"workspace-{root.name}")
    start = Mock(side_effect=services)
    stop = Mock()
    monkeypatch.setattr(workspace_mounts, "start_developer_tools_plugin", start)
    monkeypatch.setattr(workspace_mounts, "stop_developer_tools_plugin", stop)
    request = Mock()
    request.node.path = Path(__file__)
    ports = SimpleNamespace(port=lambda key: {40: 18040, 42: 18042}[key])
    fixture = workspace_mounts.terminal_mounts.__wrapped__(
        request=request, e2e_service_ports=ports, prepared_developer_tools_package=tmp_path / "package",
    )
    return DualTerminalStartup(
        fixture, services, start, stop,
    )


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("stage", ["complete", "second-service-start"])
def test_dual_terminal_fixture_attempts_all_owned_cleanup_after_error(
    dual_terminal_startup: DualTerminalStartup, stage: str, interrupted: bool,
) -> None:
    startup = dual_terminal_startup
    startup_error = RuntimeError("第二组 Terminal 创建失败")
    cleanup_error = KeyboardInterrupt("清理中断") if interrupted else RuntimeError("清理失败")
    owned = startup.services
    if stage == "second-service-start":
        startup.start.side_effect = [startup.services[0], startup_error]
        owned = startup.services[:1]

    def stop(service: Mock) -> None:
        if service is owned[-1]:
            raise cleanup_error

    startup.stop.side_effect = stop
    with pytest.raises(type(cleanup_error)) as failure:
        if stage == "complete":
            assert len(next(startup.fixture)) == 2
            startup.fixture.close()
        else:
            next(startup.fixture)

    assert failure.value is cleanup_error
    assert startup.stop.call_args_list == [call(service) for service in reversed(owned)]
    if stage != "complete":
        assert failure.value.__context__ is startup_error
