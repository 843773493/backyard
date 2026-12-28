"""验证用户指令唯一资源、原生文件通知及来源失效。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.gateway.runtime.user_instructions import GatewayInstructionFile
from app.services.infrastructure.resource_platform.sources.user_data_observation import (
    InstructionView,
)
from app.services.infrastructure.resource_platform.virtual_resources import (
    gateway_agent_spec_display_uri,
)

GATEWAY_ID = "gateway_00000000000040008000000000000001"


@pytest.mark.asyncio
async def test_instruction_file_publishes_changes_and_withdraws_invalid_content(tmp_path: Path) -> None:
    owner = GatewayInstructionFile(tmp_path, GATEWAY_ID)
    path = tmp_path / "AGENTS.md"
    await owner.start()
    try:
        missing = InstructionView(content=None)
        assert owner.published_view == missing and owner.error is None
        notifications: asyncio.Queue[InstructionView | None] = asyncio.Queue()
        owner.subscribe(lambda: notifications.put_nowait(owner.published_view))
        removed = asyncio.Event()
        unsubscribe = owner.subscribe(removed.set)
        unsubscribe()
        async with asyncio.timeout(8):
            (tmp_path / "private.md").write_text("未登记", encoding="utf-8")
            path.write_bytes(b"")
            assert await notifications.get() == InstructionView(content="")
            path.write_bytes("个人约定\r\n".encode())
            assert await notifications.get() == InstructionView(content="个人约定\r\n")
            path.write_bytes(b"\xff")
            assert await notifications.get() is None
            assert owner.error and "invalid_utf8" in owner.error
            assert str(tmp_path) not in owner.error
            replacement = tmp_path / "new.md"
            replacement.write_bytes(b"corrected")
            replacement.replace(path)
            assert await notifications.get() == InstructionView(content="corrected")
            assert owner.error is None
            path.unlink()
            assert await notifications.get() == missing
            assert not removed.is_set()
    finally:
        await owner.close()
    assert owner.published_view is None
    await owner.close()


@pytest.mark.asyncio
async def test_initial_link_to_another_home_file_is_never_bound(tmp_path: Path) -> None:
    target = tmp_path / "credentials"
    target.write_bytes(b"private")
    path = tmp_path / "AGENTS.md"
    path.symlink_to(target)
    owner = GatewayInstructionFile(tmp_path, GATEWAY_ID)
    await owner.start()
    try:
        assert owner.published_view is None
        assert owner.error and "symlink_rejected" in owner.error
        uri = gateway_agent_spec_display_uri(GATEWAY_ID)
        assert uri == f"backyard://gateway/{GATEWAY_ID}/resources/agent-spec/root/AGENTS.md"
        assert uri in owner.error and str(tmp_path) not in owner.error
        repaired = asyncio.Event()
        owner.subscribe(repaired.set)
        fresh = tmp_path / "new.md"
        fresh.write_bytes(b"safe")
        fresh.replace(path)
        await asyncio.wait_for(repaired.wait(), 5)
        assert owner.published_view == InstructionView(content="safe")
        assert owner.error is None
    finally:
        await owner.close()


@pytest.mark.asyncio
async def test_home_replaced_after_registration_cannot_redirect_instruction_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    path = home / "AGENTS.md"
    path.write_bytes(b"original")
    (outside / "AGENTS.md").write_bytes(b"private")
    owner = GatewayInstructionFile(home, GATEWAY_ID)
    home.rename(tmp_path / "previous")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(home))
    else:
        home.symlink_to(outside, target_is_directory=True)
    original_open = os.open

    def guard_open(file, *args, **kwargs):
        assert file not in (path, outside / "AGENTS.md")
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", guard_open)
    await owner.start()
    try:
        assert owner.published_view is None
        assert owner.error and "outside_allowed_root" in owner.error
    finally:
        await owner.close()
