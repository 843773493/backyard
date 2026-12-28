"""在无真实账号的独立项目验证 pytest、xdist、矩阵与子进程的上游边界。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def upstream_project(tmp_path: Path, request: pytest.FixtureRequest):
    root = Path.cwd()
    artifacts = TestRunContext.from_test_file(request.path).artifacts_dir
    artifacts.mkdir(parents=True, exist_ok=True)
    project = tmp_path / "project"
    (project / "tests/runner").mkdir(parents=True)
    (project / "tests/conftest.py").write_text('pytest_plugins = ["tests.harness.python.upstream"]\n')
    (project / ".env").write_text("CCTQ_API_KEY=fixture-file\nKILO_API_KEY=unselected-provider\n")
    (project / "tests/test_cases.py").write_text('''
import os
import subprocess
import sys
from pathlib import Path

import pytest

def check_environment():
    assert all(name not in os.environ for name in (
        "OPENAI_API_KEY", "CCTQ_API_KEY", "KILO_API_KEY", "CHATGPT_TOKEN_DIR",
    ))
    for name in ("BACKYARD_HOME", "CODEX_HOME"):
        assert Path(os.environ[name]).is_relative_to(Path.cwd() / "out/tests")

check_environment()

@pytest.mark.upstream("model")
def test_selected(upstream):
    check_environment()
    mode = os.environ["EXPECTED_MODE"]
    assert upstream.mode_for("model") == mode
    assert upstream.mode_for("voice") == "replay"
    with pytest.raises(pytest.UsageError):
        upstream.credentials("voice", "OPENAI_API_KEY")
    if mode == "replay":
        with pytest.raises(pytest.UsageError):
            upstream.credentials("model", "CCTQ_API_KEY")
    else:
        if upstream.credentials("model", "CCTQ_API_KEY") != {"CCTQ_API_KEY": "fixture-file"}:
            pytest.fail("真实步骤没有使用隔离项目的合成凭据", pytrace=False)
    subprocess.run([sys.executable, "-c", "import os; assert not any(k.endswith('_API_KEY') for k in os.environ)"],
                   check=True, timeout=5)
    Path("ran").write_text(mode)

@pytest.mark.upstream("oauth", live_only=True)
def test_oauth(upstream):
    upstream.require_real("oauth")
    Path("oauth").touch()

def test_unmarked(upstream):
    check_environment()
    assert upstream.mode_for("model") == "replay"
    with pytest.raises(pytest.UsageError):
        upstream.account_home("oauth")
''', encoding="utf-8")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "xdist.plugin", "--import-mode=importlib", "tests"]

    def run(*args: str, mode: str = "replay", matrix: bool = False, **environment: str):
        invocation = ["bun", str(root / "tests/runner/run-tests.mjs")] if matrix else command
        run_id = uuid4().hex
        result = subprocess.run([*invocation, *args], cwd=project, check=False, capture_output=True, text=True, timeout=30,
            env=os.environ | {"PYTHONPATH": str(root), "BACKYARD_PROJECT_ROOT": str(project),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "",
                "BACKYARD_TEST_RUN_ID": run_id, "EXPECTED_MODE": mode,
                "CODEX_HOME": str(tmp_path / "user-codex"), "CHATGPT_TOKEN_DIR": str(tmp_path / "auth"),
                "BACKYARD_HOME": str(tmp_path / "user-home"), "OPENAI_API_KEY": "fixture-secret",
                **environment})
        output = result.stdout + result.stderr
        assert "fixture-secret" not in output
        (artifacts / f"{run_id}.json").write_text(json.dumps({
            "args": result.args, "exit_code": result.returncode, "output": output,
        }), encoding="utf-8")
        return result.returncode, output

    return project, command, run


def test_sdk_import_does_not_restore_host_credentials(upstream_project):
    project, _, run = upstream_project
    (project / "tests/test_sdk.py").write_text("""
import os

def test_sdk(monkeypatch):
    from dotenv import main
    monkeypatch.setattr(main, "find_dotenv", lambda: os.path.abspath(".env"))
    from app.runtime.litellm_runtime import load_litellm
    load_litellm()
    assert not any(key.endswith("_API_KEY") for key in os.environ)
""")
    status, output = run("-k", "test_sdk", LITELLM_MODE="DEV")
    assert status == 0, output


@pytest.mark.parametrize(("args", "env"), [
    ([], {"PYTEST_ADDOPTS": "--upstream=live"}),
    (["-o", "addopts=--upstream=record"], {}),
    (["--upstream=live", "--upstream=live"], {}),
    (["--upstream=live", "--upstream=replay"], {}),
    (["--upstream=record"], {}),
    (["--live-tool-tests"], {}),
    (["--live-voice-tests"], {}),
    (["--model-stream-mode=off"], {}),
    ([], {"BACKYARD_RUN_LIVE_MODEL_TESTS": "1"}),
    ([], {"BACKYARD_CONFIGURATION_LIVE": "1"}),
    ([], {"BACKYARD_TEST_MODEL_STREAM_CONFIG": "off.jsonc"}),
    ([], {"BACKYARD_E2E_MODEL_STREAM_MODE": "off"}),
    (["--", "--upstream=live"], {"PYTEST_ADDOPTS": "--upstream=live"}),
])
def test_implicit_conflicting_or_retired_selection_is_rejected(upstream_project, args, env):
    project, _, run = upstream_project
    status, output = run(*args, **env)
    assert status == pytest.ExitCode.USAGE_ERROR, output
    assert not (project / "ran").exists() and not (project / "oauth").exists()


@pytest.mark.parametrize(("args", "mode"), [
    ([], "replay"),
    (["--upstream=replay", "-n", "1"], "replay"),
    (["--upstream=record", "-n", "1", "-k", "not oauth"], "record"),
    (["--upstream", "live"], "live"),
    (["--upstream=live", "--collect-only"], None),
])
def test_selection_is_limited_to_declared_consumers(upstream_project, args, mode):
    project, _, run = upstream_project
    status, output = run(*args, mode=mode or "replay")
    assert status == 0, output
    assert (project / "oauth").exists() == (mode == "live")
    if mode is None:
        assert not (project / "ran").exists()
    else:
        assert (project / "ran").read_text() == mode


def test_matrix_applies_only_current_selection_and_keeps_other_prerequisites(upstream_project):
    project, command, run = upstream_project
    builder = project / "sdk/node/build.mjs"
    builder.parent.mkdir(parents=True)
    builder.write_text('if (process.env.OPENAI_API_KEY || process.env.CCTQ_API_KEY) throw Error("SDK 获得上游密钥")')
    matrix = project / "tests/runner/matrix.jsonc"
    suite = {"id": "isolated", "layer": "unit", "enabled": True, "command": command,
             "requiredEnvironment": ["CCTQ_API_KEY", "FIXTURE_REQUIRED"], "timeoutMs": 20_000, "dataLimitKb": 4194304}

    def execute(*args: str, **env):
        matrix.write_text(json.dumps({"schemaVersion": 1, "suites": [suite]}))
        return run("--suite=isolated", "--perf=off", *args, matrix=True, **env)

    status, output = execute()
    assert status == 2 and '["FIXTURE_REQUIRED"]' in output, output
    suite["requiredEnvironment"].append("FIXTURE_REQUIRED_API_KEY")
    status, output = execute(FIXTURE_REQUIRED="1")
    assert status == 2 and '["FIXTURE_REQUIRED_API_KEY"]' in output, output
    suite["requiredEnvironment"].pop()
    (project / ".env").unlink()
    status, output = execute(FIXTURE_REQUIRED="1", OPENAI_API_KEY="")
    assert status == 0 and (project / "ran").read_text() == "replay", output
    (project / ".env").write_text("CCTQ_API_KEY=fixture-file\n")
    status, output = execute("--upstream=live", mode="live", FIXTURE_REQUIRED="1")
    assert status == 0 and (project / "ran").read_text() == "live", output
    status, output = execute("--upstream=live", "--upstream=replay")
    assert status and "--upstream" in output
    command.append("--upstream=record")
    status, output = execute()
    assert status and "禁止预设" in output


def test_shared_backend_requires_matching_authorization(upstream_project):
    project, _, run = upstream_project
    (project / "tests/test_mixed.py").write_text("""
import pytest
from pathlib import Path

@pytest.mark.upstream("model")
def test_model(module_upstream):
    Path("model-backend").touch()

def test_offline(module_upstream):
    Path("offline-backend").touch()
""")
    status, output = run("--upstream=live", "-k", "test_mixed")
    assert status != 0 and "不能共用不同上游范围" in output, output
    assert not (project / "model-backend").exists() and not (project / "offline-backend").exists()
    status, output = run("--upstream=live", "-k", "test_mixed and test_offline")
    assert status == 0 and (project / "offline-backend").exists(), output
    assert not (project / "model-backend").exists()
