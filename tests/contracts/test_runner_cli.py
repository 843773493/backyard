import json
import os
import shutil
import subprocess
from pathlib import Path

import commentjson
import pytest

RUNNER = Path.cwd() / "tests" / "runner" / "run-tests.mjs"
WORKSPACE_SERVICES_RUNNER = RUNNER.with_name("run-workspace-services.mjs")
VALID_SUITE_ID = "unit-synthetic"
VALID_SUITE_COMMAND = [
    "bun",
    "-e",
    "await Bun.write(process.env.CLI_SENTINEL, 'spawned')",
]
INVALID_ARGUMENTS = [
    pytest.param([], "--suite=<id>", id="missing-selection"),
    pytest.param(["--unknown"], "未知参数", id="unknown-option"),
    pytest.param(["--suite=not-configured"], "不存在 suite", id="unknown-suite-id"),
    pytest.param(["--suite"], "--suite 缺少值", id="suite-without-value"),
    pytest.param(["--suite", VALID_SUITE_ID], "--suite 缺少值", id="suite-separated-value"),
    pytest.param(["--suite="], "值不能为空", id="empty-suite"),
    pytest.param(["--suite=   "], "值不能为空", id="blank-suite"),
    pytest.param(
        ["--suite=" + VALID_SUITE_ID, "--suite=" + VALID_SUITE_ID],
        "不能重复",
        id="duplicate-suite",
    ),
    pytest.param(["--list", "--list"], "--list 不能重复", id="duplicate-list"),
    pytest.param(
        ["--list", "--suite=" + VALID_SUITE_ID],
        "不能同时使用",
        id="list-and-suite",
    ),
    pytest.param(["--all"], "不支持 --all", id="all-option"),
    pytest.param(["--suite=all"], "不支持 --suite=all", id="all-suite"),
    pytest.param([VALID_SUITE_ID], "未知参数", id="positional-suite"),
    pytest.param([f"--suite={VALID_SUITE_ID}", "--perf=invalid"], "未知 performance mode", id="invalid-performance-mode"),
]


def run_runner(project: Path, arguments: list[str], sentinel: Path) -> subprocess.CompletedProcess[str]:
    environment = {
        **os.environ,
        "BACKYARD_PROJECT_ROOT": str(project),
        "CLI_SENTINEL": str(sentinel),
    }
    return subprocess.run(
        ["bun", str(RUNNER), *arguments],
        cwd=project,
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


@pytest.fixture
def synthetic_project(tmp_path: Path) -> tuple[Path, Path]:
    runner_dir = tmp_path / "tests" / "runner"
    runner_dir.mkdir(parents=True)
    matrix = {
        "schemaVersion": 1,
        "suites": [
            {
                "id": VALID_SUITE_ID,
                "layer": "unit",
                "client": None,
                "enabled": True,
                "dataLimitKb": 4194304,
                "command": VALID_SUITE_COMMAND,
            }
        ],
    }
    (runner_dir / "matrix.jsonc").write_text(json.dumps(matrix), encoding="utf-8")
    builder = tmp_path / "sdk/node/build.mjs"
    builder.parent.mkdir(parents=True)
    builder.write_text("import { writeFileSync } from 'node:fs';\n"
                       "writeFileSync('sdk-build.marker', 'prepared');\n", encoding="utf-8")
    # 正常矩阵入口会启动性能采样与报告；隔离项目也必须带上这两项真实依赖。
    for name in ("resources.py", "report.py"):
        target = tmp_path / "tests/harness/performance" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path.cwd() / "tests/harness/performance" / name, target)
    return tmp_path, tmp_path / "spawned.marker"


@pytest.mark.parametrize(("arguments", "message"), INVALID_ARGUMENTS)
def test_invalid_cli_arguments_fail_before_starting_suite(
    synthetic_project: tuple[Path, Path], arguments: list[str], message: str,
) -> None:
    project, sentinel = synthetic_project
    protected_output = project / "protected-output.txt"
    protected_output.write_text("preserve", encoding="utf-8")

    result = run_runner(project, arguments, sentinel)

    assert result.returncode != 0
    assert message in result.stderr
    assert not sentinel.exists(), "非法参数启动了矩阵中的 suite 命令"
    assert not (project / "sdk-build.marker").exists()
    assert protected_output.read_text(encoding="utf-8") == "preserve"


def test_explicit_suite_runs_its_matrix_command(
    synthetic_project: tuple[Path, Path],
) -> None:
    project, sentinel = synthetic_project

    result = run_runner(project, [f"--suite={VALID_SUITE_ID}"], sentinel)

    assert result.returncode == 0, result.stderr
    assert sentinel.read_text(encoding="utf-8") == "spawned"
    assert (project / "sdk-build.marker").read_text() == "prepared"


def test_list_prints_matrix_without_starting_suite(
    synthetic_project: tuple[Path, Path],
) -> None:
    project, sentinel = synthetic_project

    result = run_runner(project, ["--list"], sentinel)

    assert result.returncode == 0, result.stderr
    assert f"{VALID_SUITE_ID}\tunit\tsystem\tenabled" in result.stdout
    assert not sentinel.exists()
    assert not (project / "sdk-build.marker").exists()


def test_repository_matrix_lists_full_and_focused_web_suites(tmp_path: Path) -> None:
    sentinel = tmp_path / "suite-started.marker"

    result = run_runner(Path.cwd(), ["--list"], sentinel)

    assert result.returncode == 0, result.stderr
    assert "e2e-web\te2e\tweb\tenabled" in result.stdout
    assert "integration-web-conversation-lifecycle\tintegration\tweb\tenabled" in result.stdout
    assert "integration-web-metadata\tintegration\tweb\tenabled" in result.stdout
    assert not sentinel.exists()


def test_web_matrix_suites_keep_full_and_focused_pytest_scopes() -> None:
    matrix_path = Path.cwd() / "tests" / "runner" / "matrix.jsonc"
    matrix = commentjson.loads(matrix_path.read_text(encoding="utf-8"))
    suites = matrix["suites"]
    full_suite = [suite for suite in suites if suite["id"] == "e2e-web"]
    focused_suite = [suite for suite in suites if suite["id"] == "integration-web-conversation-lifecycle"]

    assert len(full_suite) == 1
    assert full_suite[0]["command"] == ["uv", "run", "pytest", "tests/e2e/clients/web"]
    assert len(focused_suite) == 1
    assert focused_suite[0]["layer"] == "integration"
    assert focused_suite[0]["timeoutMs"] == 12600000
    assert focused_suite[0]["dataLimitKb"] == 4194304
    assert focused_suite[0]["command"] == [
        "uv",
        "run",
        "pytest",
        "tests/integration/clients/web/conversation_lifecycle/test_conversation_lifecycle.py::test_conversation_lifecycle_through_real_workbench",
    ]


def test_bun_discovers_product_tests_without_running_upstream_or_generated_tests(tmp_path: Path) -> None:
    project = tmp_path / "discovery"
    project.mkdir()
    (project / "bunfig.toml").write_bytes((Path.cwd() / "bunfig.toml").read_bytes())
    for name in (
        "tests/harness/js/workbench-locale.ts",
        "src/clients/shared/core/i18n/index.ts",
        "src/clients/shared/core/i18n/messages/zh-cn.json",
    ):
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path.cwd() / name, target)
    markers = tmp_path / "executed"
    markers.mkdir()
    fixtures = {
        "src/clients/web/src/product.test.ts": ("web", True),
        "src/clients/workbench/scripts/product.test.mjs": ("workbench", True),
        "src/clients/workbench/upstream/src/vs/sentinel.test.ts": ("upstream", False),
        "reference_repo/vscode/sentinel.test.ts": ("reference", False),
        "out/generated/sentinel.test.ts": ("generated", False),
    }
    for name, (marker, allowed) in fixtures.items():
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            'import { expect, test } from "bun:test";\n'
            'import { writeFileSync } from "node:fs";\n'
            f"test({json.dumps(marker)}, () => {{\n"
            f"  writeFileSync({json.dumps(str(markers / marker))}, 'executed');\n"
            f"  expect({str(allowed).lower()}).toBe(true);\n"
            "});\n", encoding="utf-8",
        )
    command = ["bun", "test"]
    result = subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=20, check=False)
    (tmp_path / "discovery.stdout.raw").write_text(result.stdout, encoding="utf-8")
    (tmp_path / "discovery.stderr.raw").write_text(result.stderr, encoding="utf-8")
    (tmp_path / "discovery-process.json").write_text(json.dumps({
        "command": command, "cwd": str(project), "returncode": result.returncode,
    }, indent=2) + "\n", encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(path.name for path in markers.iterdir()) == ["web", "workbench"]


def test_sdk_node_tests_are_covered_by_their_declared_runtime() -> None:
    root = Path.cwd()
    suites = commentjson.loads((root / "tests/runner/matrix.jsonc").read_text())["suites"]
    for layer in ("unit", "contracts", "integration"):
        for test in sorted((root / "tests" / layer / "sdk/node").glob("*.test.mjs")):
            source = test.read_text()
            engine = "bun" if 'from "bun:test"' in source else "node"
            assert f'from "{engine}:test"' in source, test
            owners = []
            for suite in suites:
                command = suite.get("command", [])
                if not suite["enabled"] or len(command) < 3 or command[1] not in {"test", "--test"}:
                    continue
                if any(test == root / target or (root / target).is_dir() and test.is_relative_to(root / target)
                       for target in command[2:] if not target.startswith("-")):
                    owners.append(suite)
            assert len(owners) == 1, (test, [suite["id"] for suite in owners])
            assert owners[0]["command"][:2] == [engine, "test" if engine == "bun" else "--test"], test
            assert owners[0]["layer"] == ("contract" if layer == "contracts" else layer), test


@pytest.fixture
def workspace_services_project(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "plugins/developer-tools/tests"
    source.mkdir(parents=True)
    for directory in ("sdk/node/tests", "src/clients/shared/web-ui/attach"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    marker = tmp_path / "runtimes.jsonl"
    builder = tmp_path / "sdk/node/build.mjs"
    builder.write_text("// 仅验证测试框架分派，真实 SDK 构建由 harness 集成测试覆盖。\n", encoding="utf-8")
    for framework, runtime in [("node:test", "node"), ("bun:test", "bun")]:
        (source / f"{runtime}.test.js").write_text(
            'import { test } from ' + json.dumps(framework) + ';\n'
            'import assert from "node:assert/strict";\n'
            'import { appendFileSync } from "node:fs";\n'
            f'test("{runtime}运行时", () => {{\n'
            '  appendFileSync(process.env.RUNTIME_MARKER, JSON.stringify({\n'
            f'    declared: "{runtime}", actual: process.versions.bun ? "bun" : "node"\n'
            '  }) + "\\n");\n'
            f'  assert.notEqual(process.env.FAIL_RUNTIME, "{runtime}");\n'
            + ('  assert.equal(Buffer.byteLength("\\ud800", "utf8"), 3);\n' if runtime == "node" else '')
            + '});\n',
            encoding="utf-8",
        )
    return tmp_path, marker


def run_workspace_services(project: Path, marker: Path, *, fail_runtime: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bun", str(WORKSPACE_SERVICES_RUNNER)], cwd=project,
        env={**os.environ, "BACKYARD_PROJECT_ROOT": str(project), "RUNTIME_MARKER": str(marker), "FAIL_RUNTIME": fail_runtime},
        capture_output=True, text=True, timeout=10, check=False,
    )


@pytest.mark.parametrize("fail_runtime", ["", "node", "bun"])
def test_workspace_services_use_declared_runtimes_and_keep_all_failures(
    workspace_services_project: tuple[Path, Path], fail_runtime: str,
) -> None:
    project, marker = workspace_services_project

    result = run_workspace_services(project, marker, fail_runtime=fail_runtime)

    assert (result.returncode == 0) == (not fail_runtime), result.stdout + result.stderr
    assert [json.loads(line) for line in marker.read_text().splitlines()] == [
        {"declared": "node", "actual": "node"},
        {"declared": "bun", "actual": "bun"},
    ]


@pytest.mark.parametrize("imports", ["", 'import "node:test"; import "bun:test";'])
def test_workspace_services_reject_missing_or_mixed_framework_before_start(
    workspace_services_project: tuple[Path, Path], imports: str,
) -> None:
    project, marker = workspace_services_project
    (project / "plugins/developer-tools/tests/invalid.test.js").write_text(imports, encoding="utf-8")

    result = run_workspace_services(project, marker)

    assert result.returncode != 0
    assert "必须且只能导入" in result.stderr
    assert not marker.exists()
