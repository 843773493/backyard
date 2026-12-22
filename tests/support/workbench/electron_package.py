"""Linux 原生 Electron 打包、不可变产物复用和驱动进程装具。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.gateway.runtime.process_lifecycle import ManagedProcess
from tests.harness.python.run_context import TestRunContext
from tests.support.ports import TestFilePorts, integration_ports_for_file
from tests.support.processes.scope import capture_test_processes, register_test_process


def run_electron_process(
    command: list[str], *, cwd: Path, log: Path, timeout: int,
    environment: dict[str, str] | None = None,
) -> int:
    """打包和原生驱动使用同一进程组 owner，超时也回收子进程并留下回执。"""
    process: subprocess.Popen[str] | None = None
    try:
        with log.open("x", encoding="utf-8") as output, capture_test_processes():
            process = subprocess.Popen(command, cwd=cwd, env=environment, stdout=output,
                stderr=subprocess.STDOUT, text=True, start_new_session=True)
            managed = ManagedProcess(process=process, log_file=output)
            register_test_process(managed, managed.close)
            return process.wait(timeout=timeout)
    finally:
        log.with_name(f"{log.stem}-process.json").write_text(json.dumps({
            "command": command, "cwd": str(cwd), "timeout_seconds": timeout,
            "pid": process.pid if process is not None else None,
            "exit_code": process.returncode if process is not None else None,
        }) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def electron_service_ports(request: pytest.FixtureRequest) -> Iterator[TestFilePorts]:
    ports = integration_ports_for_file(Path(request.node.path))
    # 打包前保留整组绑定，避免客户端临时源端口抢占尚未启动的 Gateway 或代理。
    for offset in (0, 20, 21):
        ports.port(offset)
    yield ports


@pytest.fixture(scope="module")
def packaged_electron(request: pytest.FixtureRequest) -> Path:
    if sys.platform != "linux":
        pytest.fail("便携 Electron 原生回归当前仅验收 Linux；Windows/macOS 尚待各自平台验收")
    if shutil.which("xvfb-run") is None:
        pytest.fail("便携 Electron 原生回归需要 xvfb-run")
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    artifacts = context.run_root / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    prepared = os.environ.get("BACKYARD_TEST_PACKAGED_ELECTRON")
    if prepared is not None:
        executable = Path(prepared)
        asar = executable.parent / "resources/app.asar"
        assert executable.is_file() and os.access(executable, os.X_OK), f"既有 Electron 产物无效：{executable}"
        assert asar.is_file(), f"缺少打包 ASAR：{asar}"
        with asar.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        (artifacts / "package-verification.json").write_text(json.dumps({
            "prepared_executable": str(executable), "asar_sha256": digest,
            "boundary": "仅复用显式指定的不可变包；不代表本轮重新构建或发行验收",
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return executable
    # 真实打包前保留后续服务端口；复用包不占用调用方根本不会使用的固定端口。
    request.getfixturevalue("electron_service_ports")
    runtime = context.runtime_root_for_node(request.node.nodeid)
    output = runtime / "package"
    temporary = runtime / "tmp"
    temporary.mkdir(parents=True)
    environment = os.environ | {name: str(temporary) for name in ("TMPDIR", "TMP", "TEMP")}
    download_cache = context.project_root / "out/packaging/electron/downloads"
    if download_cache.is_dir():
        # 只复用官方运行时下载缓存，不复用其它运行的应用或 renderer 产物。
        command = ["bun", "tests/support/workbench/seed_electron_cache.mjs",
                   str(download_cache), str(output / "downloads")]
        assert run_electron_process(command, cwd=context.project_root,
            log=artifacts / "seed-cache.log", timeout=30, environment=environment) == 0
    command = ["bun", "run", "package:desktop", "--development", "--output-root", str(output)]
    log_path = artifacts / "package.log"
    exit_code = run_electron_process(command, cwd=context.project_root, log=log_path, timeout=360,
                             environment=environment)
    receipt: dict[str, object] = {"command": command, "exit_code": exit_code,
                                  "log": str(log_path), "output": str(output)}
    assert exit_code == 0, f"Electron 打包失败：{log_path}"
    release = json.loads((output / "release.json").read_text(encoding="utf-8"))
    assert release["platform"] == "linux"
    assert len(release["archives"]) == 1
    archive = Path(release["archives"][0]["archive"])
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    assert digest == release["archives"][0]["sha256"]
    assert archive.with_name(archive.name + ".sha256").read_text().strip() == f"{digest}  {archive.name}"
    relocated = runtime / "relocated"
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(relocated, filter="data")
    applications = list(relocated.iterdir())
    assert len(applications) == 1, f"桌面归档应只有一个应用目录：{applications}"
    application = applications[0]
    assert (application / "resources/app.asar").is_file()
    executable = application / "backyard"
    assert os.access(executable, os.X_OK)
    receipt.update({"release": release, "sha256": digest, "executable": str(executable)})
    (artifacts / "package-verification.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8",
    )
    return executable
