from __future__ import annotations

import os
from io import BytesIO, TextIOWrapper
from pathlib import Path

from app.core.env import load_backyard_env


def test_load_backyard_env_keeps_cp1252_console_streams_writable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("BACKYARD_HOME", str(tmp_path / "backyard-home"))
    stdout_bytes = BytesIO()
    stderr_bytes = BytesIO()
    stdout = TextIOWrapper(stdout_bytes, encoding="cp1252")
    stderr = TextIOWrapper(stderr_bytes, encoding="cp1252")
    monkeypatch.setattr("app.core.env.sys.stdout", stdout)
    monkeypatch.setattr("app.core.env.sys.stderr", stderr)

    assert load_backyard_env() is None
    print("中文输出", file=stdout)
    print("中文日志", file=stderr)
    stdout.flush()
    stderr.flush()

    assert b"\\u" in stdout_bytes.getvalue()
    assert b"\\u" in stderr_bytes.getvalue()


def test_load_backyard_env_reads_only_backyard_home(
    tmp_path: Path,
    monkeypatch,
) -> None:
    backyard_home = tmp_path / "backyard-home"
    config_root = backyard_home / "config"
    config_root.mkdir(parents=True)
    env_path = config_root / ".env"
    env_path.write_text("BACKYARD_ENV_TEST=installed\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "BACKYARD_ENV_TEST=source\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    monkeypatch.delenv("BACKYARD_ENV_TEST", raising=False)
    monkeypatch.chdir(tmp_path)

    loaded_path = load_backyard_env()

    assert loaded_path == env_path
    assert os.environ["BACKYARD_ENV_TEST"] == "installed"


def test_load_backyard_env_merges_proxy_exclusions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    backyard_home = tmp_path / "backyard-home"
    config_root = backyard_home / "config"
    config_root.mkdir(parents=True)
    env_path = config_root / ".env"
    env_path.write_text(
        "NO_PROXY=localhost,100.64.0.129,10.31.5.12\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BACKYARD_HOME", str(backyard_home))
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")

    load_backyard_env()

    assert set(os.environ["NO_PROXY"].split(",")) == {
        "localhost",
        "127.0.0.1",
        "100.64.0.129",
        "10.31.5.12",
    }
    assert os.environ["no_proxy"] == os.environ["NO_PROXY"]
