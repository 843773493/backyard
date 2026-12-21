from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import sleep

import portalocker

from tests.support.processes.gateway_ssh import GatewaySshTarget, wait_for_ssh_ready

TARGET_ID = "docker-debian"
TARGET_REPOSITORY = "/opt/backyard-dev/repository"
TARGET_CONFIG = "tools/cross-platform-development-targets/targets.example.jsonc"


def docker_daemon_error() -> str | None:
    result = subprocess.run(
        [*docker_command_prefix(), "version", "--format", "{{.Server.Version}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return None
    return result.stderr.strip()


def ensure_gateway_ssh_container(*, known_hosts_path: Path) -> GatewaySshTarget:
    project_root = Path.cwd().resolve()
    lock_path = (
        project_root
        / "out"
        / "cross-platform-dev-targets"
        / TARGET_ID
        / ".e2e-provision.lock"
    )
    with _docker_target_provision_lock(lock_path):
        _run_target_command(project_root, "provision")
        _run_target_command(project_root, "sync", "--activate")
        _run_target_command(project_root, "bootstrap")

    configured_known_hosts = (
        project_root
        / "out"
        / "cross-platform-dev-targets"
        / TARGET_ID
        / "ssh"
        / "known_hosts"
    )
    known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(configured_known_hosts, known_hosts_path)
    private_key = (
        project_root / "asset" / "gateway_ssh" / "backyard_gateway_e2e_ed25519"
    )
    target = GatewaySshTarget(
        target_id=TARGET_ID,
        platform="linux",
        host="127.0.0.1",
        ssh_port=22222,
        username="backyard",
        private_key=private_key,
        known_hosts_path=known_hosts_path.resolve(),
        repository_path=TARGET_REPOSITORY,
        python_environment=f"{TARGET_REPOSITORY}/.venv",
    )
    wait_for_ssh_ready(target)
    return target


@contextmanager
def _docker_target_provision_lock(lock_path: Path) -> Iterator[None]:
    """串行准备共享 Docker 目标，并在所有宿主系统释放文件锁。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock_file:
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        lock_file.seek(0)
        while True:
            try:
                portalocker.lock(
                    lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB
                )
            except portalocker.AlreadyLocked:
                sleep(0.05)
            else:
                break
        try:
            yield
        finally:
            portalocker.unlock(lock_file)


def docker_command_prefix() -> list[str]:
    prefix = shlex.split(os.environ.get("BACKYARD_DOCKER_COMMAND", "docker").strip())
    if not prefix or not prefix[0]:
        raise ValueError("BACKYARD_DOCKER_COMMAND 不能为空")
    return prefix


def _run_target_command(project_root: Path, command: str, *arguments: str) -> None:
    result = subprocess.run(
        [
            "bun",
            "run",
            "scripts/launch/cross-platform-development-target.mjs",
            command,
            TARGET_ID,
            "--config",
            TARGET_CONFIG,
            *arguments,
        ],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"准备跨端开发目标失败: command={command}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
