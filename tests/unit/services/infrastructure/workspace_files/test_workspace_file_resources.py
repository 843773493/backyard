from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.services.infrastructure.resource_platform.sources.workspace_file_resources import (
    WorkspaceFileResourceRegistry,
    WorkspaceFileResourceSnapshot,
)
from app.services.infrastructure.workspace_file_watch_service import (
    WorkspaceFileChange,
    WorkspaceFileWatchService,
)


def _register_file(
    registry: WorkspaceFileResourceRegistry,
    *,
    uri: str,
    path: Path,
    owner_id: str,
    optional: bool = False,
) -> WorkspaceFileResourceSnapshot:
    return registry.register_file(
        uri=uri,
        path=path,
        source_id=f"test-file-source:{owner_id}",
        entry_identity=f"test-file-entry:{owner_id}",
        optional=optional,
    )


def test_file_identity_comes_from_owner_and_survives_locator_change_and_rebuild(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "GUIDE.md"
    path.write_text("稳定 identity\n", encoding="utf-8")
    first_uri = "backyard://workspace/test/resources/files/root/GUIDE.md"
    changed_uri = "backyard://workspace/test/resources/files/root/renamed-GUIDE.md"
    source_id = "guide-source:workspace:test"
    entry_identity = "guide-entry:workspace:test"
    first_registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    first_registry.register_file(
        uri=first_uri,
        path=path,
        source_id=source_id,
        entry_identity=entry_identity,
    )

    restarted_registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    restarted_registry.register_file(
        uri=changed_uri,
        path=path,
        source_id=source_id,
        entry_identity=entry_identity,
    )
    first_descriptor = first_registry.source_descriptor_for_uri(first_uri)
    restarted_descriptor = restarted_registry.source_descriptor_for_uri(changed_uri)
    assert first_descriptor.source_id == restarted_descriptor.source_id == source_id
    assert first_descriptor.entry_identity == restarted_descriptor.entry_identity == entry_identity
    assert first_descriptor.display_uri == first_uri
    assert restarted_descriptor.display_uri == changed_uri
    assert source_id not in {first_uri, changed_uri}
    assert entry_identity not in {first_uri, changed_uri, source_id}

    with pytest.raises(ValueError, match="source_id"):
        first_registry.register_file(
            uri=changed_uri,
            path=path,
            source_id=source_id,
            entry_identity="guide-entry:workspace:another",
        )
    with pytest.raises(ValueError, match="entry_identity"):
        first_registry.register_file(
            uri="backyard://workspace/test/resources/files/root/another.md",
            path=path,
            source_id="guide-source:workspace:another",
            entry_identity=entry_identity,
        )
    with pytest.raises(ValueError, match="URI identity"):
        first_registry.register_file(
            uri=first_uri,
            path=path,
            source_id="guide-source:workspace:changed",
            entry_identity="guide-entry:workspace:changed",
        )


@pytest.mark.asyncio
async def test_registered_file_is_refreshed_by_shared_watcher(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    agents_path = workspace / "AGENTS.md"
    agents_path.write_text("v1\n", encoding="utf-8")
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=watcher,
    )
    initial = _register_file(
        registry,
        uri="backyard://workspace/test/resources/agent-spec/root/AGENTS.md",
        path=agents_path,
        owner_id="watched-agents",
    )
    assert initial.content == "v1\n"

    await registry.start()
    try:
        agents_path.write_text("v2\n", encoding="utf-8")
        for _ in range(100):
            if registry.snapshot("backyard://workspace/test/resources/agent-spec/root/AGENTS.md").content == "v2\n":
                break
            await asyncio.sleep(0.02)
        assert registry.snapshot("backyard://workspace/test/resources/agent-spec/root/AGENTS.md").content == "v2\n"
    finally:
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_workspace_mount_watches_only_registered_source_parents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    for index in range(128):
        (workspace / "out" / str(index) / "nested").mkdir(parents=True)
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, watch_service=watcher)
    registered: set[tuple[Path, bool]] = set()
    original = watcher._runtime.watch

    def record(root, **options):
        registered.add((root, options["recursive"]))
        return original(root, **options)

    monkeypatch.setattr(watcher._runtime, "watch", record)
    await registry.start()
    try:
        assert registered == set()
        folder = workspace / ".bkyd" / "instructions"
        source = folder / "AGENTS.md"
        uri = "backyard://workspace/test/resources/files/root/AGENTS.md"
        await asyncio.to_thread(_register_file, registry, uri=uri, path=source, owner_id="late-agents", optional=True)
        async with asyncio.timeout(5):
            await watcher.wait_until_ready((workspace,), change_filter=registry._watch_filter)
            folder.mkdir(parents=True)
            temporary = folder / "new.md"
            temporary.write_text("原子替换\n", encoding="utf-8")
            temporary.replace(source)
            await watcher.wait_until_ready((folder,), change_filter=registry._watch_filter)
            while registry.snapshot(uri).content != "原子替换\n":
                await asyncio.sleep(0.02)
        assert registered == {(workspace, False), (folder.parent, False), (folder, False)}
    finally:
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_starting", [False, True])
async def test_late_skill_directory_rechecks_only_changed_body_after_watch_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_starting: bool,
) -> None:
    workspace = tmp_path / "workspace"
    root = workspace / ".bkyd" / "skills"
    for name in ("first", "second", "third"):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text("登记时的正文", encoding="utf-8")
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, watch_service=watcher)
    batches = []
    reads = []
    notify = registry._watch_paths_changed
    reader = registry._reconciler._reader
    read = reader._read_all
    wait = watcher.wait_until_ready
    parent_ready = asyncio.Event()
    registered = asyncio.Event()
    children_ready = asyncio.Event()

    async def ready(roots, **kwargs):
        await wait(roots, **kwargs)
        if parent_starting and roots == (workspace,):
            parent_ready.set()
            await registered.wait()
        elif root in roots:
            children_ready.set()

    def record_batch():
        batches.append(len(reads))
        notify()

    def record_read(fd, size):
        body = read(fd, size)
        reads.append(body.decode())
        return body

    monkeypatch.setattr(registry, "_watch_paths_changed", record_batch)
    monkeypatch.setattr(reader, "_read_all", record_read)
    monkeypatch.setattr(watcher, "wait_until_ready", ready)
    await registry.start()
    try:
        if parent_starting:
            _register_file(
                registry, uri="backyard://workspace/test/resources/files/root/AGENTS.md",
                path=workspace / "AGENTS.md", owner_id="agents", optional=True,
            )
            await asyncio.wait_for(parent_ready.wait(), 5)
            reads.clear()
            batches.clear()
        directory = registry.register_skill_directory(root=root, scope="workspace", scope_id="test")
        uris = [entry.uri for entry in directory.entries]
        assert len(uris) == 3
        # 初次登记后、让出事件循环建立监听前发生的变更必须由 ready 后的对账捕获。
        directory.entries[0].path.write_text("监听建立前的正文", encoding="utf-8")
        # 大小和时间都保留的原子替换也必须按真实文件身份识别。
        replaced = directory.entries[1].path
        old = replaced.stat()
        temp = replaced.with_name("incoming.md")
        temp.write_bytes("登记后的正文".encode())
        assert temp.stat().st_size == old.st_size
        os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
        temp.replace(replaced)
        registered.set()
        async with asyncio.timeout(5):
            await children_ready.wait()
            while registry.snapshot(uris[0]).content != "监听建立前的正文":
                registry.check_running()
                await asyncio.sleep(0.01)
        assert batches == [6]
        assert registry.snapshot(uris[1]).content == "登记后的正文"
        assert reads == ["登记时的正文"] * 6 + ["监听建立前的正文"] * 2 + ["登记后的正文"] * 2
    finally:
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_thousand_skills_share_shallow_watch_and_change_only_one_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / ".bkyd" / "skills"
    for index in range(1000):
        folder = root / f"item-{index:04}"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_bytes(b"x" * 10240)
    watcher = WorkspaceFileWatchService(workspace_root=tmp_path)
    registry = WorkspaceFileResourceRegistry(workspace_root=tmp_path, watch_service=watcher)
    reader = registry._reconciler._reader
    read = reader._read_all
    sizes: list[int] = []

    def count_bytes(fd: int, size: int) -> bytes:
        content = read(fd, size)
        sizes.append(len(content))
        return content

    monkeypatch.setattr(reader, "_read_all", count_bytes)
    directory = registry.register_skill_directory(root=root, scope="workspace", scope_id="test")
    try:
        await registry.start()
        assert len(directory.entries) == 1000
        assert sizes == [10240] * 2000
        assert len(watcher._watchers) == 4
        assert len(watcher._runtime._queues) == 4
        sizes.clear()
        entry = directory.entries[500]
        entry.path.write_bytes(b"y" * 10240)
        async with asyncio.timeout(10):
            while registry.snapshot(entry.uri).content != "y" * 10240:
                registry.check_running()
                await asyncio.sleep(0.02)
        assert sizes == [10240, 10240]
        sizes.clear()
        extra = root / "extra"
        extra.mkdir()
        (extra / "SKILL.md").write_bytes(b"extra")
        async with asyncio.timeout(10):
            while len(registry.skill_directory_snapshot(directory.directory_id).entries) != 1001:
                registry.check_running()
                await asyncio.sleep(0.02)
        assert sizes == [5, 5]
        (extra / "SKILL.md").unlink()
        extra.rmdir()
        async with asyncio.timeout(10):
            while len(registry.skill_directory_snapshot(directory.directory_id).entries) != 1000:
                registry.check_running()
                await asyncio.sleep(0.02)
        assert sizes == [5, 5]
    finally:
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_fixed_skill_directory_discovers_only_direct_entries_and_publishes_deletion(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, watch_service=watcher)
    root = workspace / ".bkyd" / "skills"
    initial = registry.register_skill_directory(root=root, scope="workspace", scope_id="test")
    assert initial.available and initial.entries == ()
    subscription = registry.subscribe_observation(label="目录发现验收")
    await registry.start()
    try:
        nested = root / "container" / "nested"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("不能递归发现\n", encoding="utf-8")
        direct = root / "direct"
        direct.mkdir()
        skill = direct / "SKILL.md"
        skill.write_text("已接受正文\n", encoding="utf-8")
        async with asyncio.timeout(5):
            while not registry.skill_directory_snapshot(initial.directory_id).entries:
                await asyncio.sleep(0.02)
        accepted = registry.skill_directory_snapshot(initial.directory_id)
        assert [entry.name for entry in accepted.entries] == ["direct"]
        entry = accepted.entries[0]
        assert registry.snapshot(entry.uri).content == "已接受正文\n"
        assert entry.source_id == "skill-source:workspace:direct"
        assert entry.entry_identity == "skill-entry:workspace:direct"
        descriptor = registry.source_descriptor_for_uri(entry.uri)
        assert (descriptor.source_id, descriptor.entry_identity) == (
            entry.source_id, entry.entry_identity,
        )
        notifications = subscription.pending()
        assert any(item.directory_id == initial.directory_id and item.uri is None for item in notifications)
        skill.unlink()
        async with asyncio.timeout(5):
            while registry.skill_directory_snapshot(initial.directory_id).entries:
                await asyncio.sleep(0.02)
        assert not registry.snapshot(entry.uri).available
        assert registry.snapshot(entry.uri).exists is False
        assert registry.skill_directory_snapshot(initial.directory_id).revision == initial.revision
    finally:
        registry.unsubscribe_observation(subscription)
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_skill_directory_rename_burst_publishes_only_final_entries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    root = workspace / ".bkyd" / "skills"
    original = root / "original"
    original.mkdir(parents=True)
    (original / "SKILL.md").write_text("原始正文\n", encoding="utf-8")
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, watch_service=watcher)
    initial = registry.register_skill_directory(root=root, scope="workspace", scope_id="test")
    old_entry = initial.entries[0]
    await registry.start()
    try:
        original.rename(root / "intermediate")
        (root / "intermediate").rename(root / "final")
        transient = root / "transient"
        transient.mkdir()
        (transient / "SKILL.md").write_text("不应登记\n", encoding="utf-8")
        (transient / "SKILL.md").unlink()
        transient.rmdir()
        nested = root / "container" / "nested"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("不应递归发现\n", encoding="utf-8")

        async with asyncio.timeout(5):
            while [entry.name for entry in registry.skill_directory_snapshot(initial.directory_id).entries] != ["final"]:
                await asyncio.sleep(0.02)
        entry = registry.skill_directory_snapshot(initial.directory_id).entries[0]
        assert (entry.source_id, entry.entry_identity) == (
            "skill-source:workspace:final", "skill-entry:workspace:final",
        )
        assert registry.snapshot(entry.uri).content == "原始正文\n"
        assert not registry.snapshot(old_entry.uri).available
        assert not registry.snapshot(old_entry.uri).exists
        assert {
            registry.source_descriptor_for_uri(uri).source_id
            for uri in registry._file_handles_by_uri
        } == {
            "skill-source:workspace:original", "skill-source:workspace:final",
        }

        (root / "final" / "SKILL.md").write_text("重命名后更新\n", encoding="utf-8")
        async with asyncio.timeout(5):
            while registry.snapshot(entry.uri).content != "重命名后更新\n":
                await asyncio.sleep(0.02)
    finally:
        await registry.stop()
        await watcher.shutdown()


@pytest.mark.asyncio
async def test_gateway_skills_root_creation_update_delete_and_rebuild_use_shallow_watches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    gateway_home = tmp_path / "gateway-home"
    gateway_home.mkdir()
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(
        workspace_root=None, gateway_skills_root=gateway_home / "skills", watch_service=watcher,
    )
    root = gateway_home / "skills"
    initial = registry.register_skill_directory(root=root, scope="gateway", scope_id="gateway-test")
    assert initial.available and initial.entries == ()

    await registry.start()
    try:
        home_key = watcher._watcher_key(gateway_home, registry._watch_filter)
        assert home_key in watcher._watchers

        skill = root / "demo" / "SKILL.md"
        entry_key = watcher._watcher_key(skill.parent, registry._watch_filter)
        reconciled_directories: list[str] = []
        entry_ready_reconciliations: list[str] = []
        post_ready_reconcile = asyncio.Event()
        gap_update_applied = False
        reconcile = registry._reconcile_skill_directory

        def record_reconcile(directory_id: str, handle, **options):
            nonlocal gap_update_applied
            reconciled_directories.append(directory_id)
            snapshot = reconcile(directory_id, handle, **options)
            entry_watcher = watcher._watchers.get(entry_key)
            if entry_watcher is not None and entry_watcher.ready.is_set():
                entry_ready_reconciliations.append(directory_id)
                post_ready_reconcile.set()
            if snapshot.entries and not gap_update_applied:
                skill.write_text("gateway after root scan\n", encoding="utf-8")
                gap_update_applied = True
            return snapshot

        monkeypatch.setattr(registry, "_reconcile_skill_directory", record_reconcile)
        unrelated = gateway_home / "unrelated.json"
        unrelated.write_text("noise", encoding="utf-8")
        await asyncio.sleep(0.4)
        assert reconciled_directories == []

        skill.parent.mkdir(parents=True)
        skill.write_text("gateway v1\n", encoding="utf-8")
        async with asyncio.timeout(5):
            while not registry.skill_directory_snapshot(initial.directory_id).entries:
                await asyncio.sleep(0.02)
        entry = registry.skill_directory_snapshot(initial.directory_id).entries[0]
        async with asyncio.timeout(5):
            await watcher.wait_until_ready(
                (gateway_home, root, skill.parent),
                change_filter=registry._watch_filter,
            )
            await post_ready_reconcile.wait()
        assert gap_update_applied
        assert entry_ready_reconciliations == [initial.directory_id]
        assert watcher._watcher_key(root, registry._watch_filter) in watcher._watchers
        assert entry_key in watcher._watchers
        assert registry.snapshot(entry.uri).content == "gateway after root scan\n"

        skill.write_text("gateway v2\n", encoding="utf-8")
        async with asyncio.timeout(5):
            while registry.snapshot(entry.uri).content != "gateway v2\n":
                await asyncio.sleep(0.02)

        skill.unlink()
        skill.parent.rmdir()
        root.rmdir()
        async with asyncio.timeout(5):
            while registry.skill_directory_snapshot(initial.directory_id).entries:
                await asyncio.sleep(0.02)
        assert not registry.snapshot(entry.uri).available

        skill.parent.mkdir(parents=True)
        skill.write_text("gateway v3\n", encoding="utf-8")
        async with asyncio.timeout(5):
            while registry.skill_directory_snapshot(initial.directory_id).entries == ():
                await asyncio.sleep(0.02)
            while registry.snapshot(entry.uri).content != "gateway v3\n":
                await asyncio.sleep(0.02)
        assert registry.snapshot(entry.uri).available
    finally:
        await registry.stop()
        await watcher.shutdown()


def test_inline_directory_reads_only_manifest_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = tmp_path / "distribution"
    root = project / "resources" / "skills"
    declared = root / "declared"
    declared.mkdir(parents=True)
    (declared / "SKILL.md").write_text("manifest 正文\n", encoding="utf-8")
    (root / "undeclared").symlink_to(tmp_path / "outside", target_is_directory=True)
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, project_root=project, watch_service=watcher)
    original_iterdir = Path.iterdir

    def guarded_iterdir(path: Path):
        if path == root:
            raise AssertionError("inline 只能访问 manifest 声明的 entry，不能枚举目录")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)
    accepted = registry.register_skill_directory(
        root=root, scope="inline", scope_id="test-distribution", declared_entries=("declared",),
    )
    assert accepted.available and [entry.name for entry in accepted.entries] == ["declared"]
    assert registry.snapshot(accepted.entries[0].uri).content == "manifest 正文\n"


def test_skill_directory_rejects_intermediate_escape_before_enumeration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "outside"
    (external / "skills" / "secret").mkdir(parents=True)
    (workspace / ".bkyd").symlink_to(external, target_is_directory=True)
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace, watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    enumerated = []
    original_iterdir = Path.iterdir

    def record_enumeration(path):
        enumerated.append(path)
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", record_enumeration)
    snapshot = registry.register_skill_directory(
        root=workspace / ".bkyd" / "skills", scope="workspace", scope_id="test",
    )
    assert not snapshot.available and "允许根" in snapshot.error
    assert snapshot.entries == () and enumerated == []


@pytest.mark.asyncio
async def test_symlink_replacement_publishes_unavailable_without_reading_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "AGENTS.md"
    source.write_text("原始已发布正文\n", encoding="utf-8")
    target = tmp_path / "external-target.md"
    target.write_text("不得读取的外部正文\n", encoding="utf-8")
    uri = "backyard://workspace/test/resources/agent-spec/root/AGENTS.md"
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=watcher,
    )
    initial = _register_file(registry, uri=uri, path=source, owner_id="symlink-agents")
    reader = registry._reconciler._reader
    read_all = reader._read_all
    read_contents: list[bytes] = []

    def record_read(fd: int, size: int) -> bytes:
        content = read_all(fd, size)
        read_contents.append(content)
        return content

    await registry.start()
    try:
        # 启动对账会合法读取原文件；这里只观察替换后的读取，禁止跟随 symlink。
        monkeypatch.setattr(reader, "_read_all", record_read)
        source.unlink()
        source.symlink_to(target)
        for _ in range(100):
            snapshot = registry.snapshot(uri)
            if not snapshot.available:
                break
            await asyncio.sleep(0.02)

        assert not snapshot.available
        assert snapshot.revision == initial.revision
        assert snapshot.content == initial.content == "原始已发布正文\n"
        assert snapshot.error is not None and "符号链接" in snapshot.error
        assert read_contents == []
    finally:
        await registry.stop()
        await watcher.shutdown()


def test_duplicate_registration_reuses_latest_snapshot_without_source_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "AGENTS.md"
    source.write_text("v1\n", encoding="utf-8")
    uri = "backyard://workspace/test/resources/agent-spec/root/AGENTS.md"
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    subscription = registry.subscribe_observation(label="duplicate-registration")
    read_count = 0
    read = registry._reconciler._reader.read

    def counted_read(handle):
        nonlocal read_count
        read_count += 1
        return read(handle)

    monkeypatch.setattr(registry._reconciler._reader, "read", counted_read)
    initial = _register_file(registry, uri=uri, path=source, owner_id="duplicate-agents")
    assert initial.content == "v1\n"
    assert read_count == 1
    first_observations = subscription.pending()
    assert len(first_observations) == 1
    assert first_observations[0].revision == initial.revision

    def forbid(*_args, **_kwargs):
        raise AssertionError("已发布快照的重复注册不得访问文件或重新发布")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", forbid)
        patch.setattr(Path, "absolute", forbid)
        patch.setattr(Path, "is_file", forbid)
        patch.setattr(Path, "exists", forbid)
        patch.setattr(registry._reconciler, "reconcile", forbid)
        patch.setattr(registry._reconciler._reader, "read", forbid)
        patch.setattr(registry, "_publish_observation", forbid)
        duplicate = _register_file(registry, uri=uri, path=source, owner_id="duplicate-agents")
    assert duplicate is initial
    assert read_count == 1
    assert subscription.pending() == ()

    source.write_text("v2\n", encoding="utf-8")
    refreshed = registry.refresh(uri)
    assert refreshed.content == "v2\n"
    assert refreshed is not initial
    assert read_count == 2
    refresh_observations = subscription.pending()
    assert len(refresh_observations) == 1
    assert refresh_observations[0].revision == refreshed.revision

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", forbid)
        patch.setattr(Path, "absolute", forbid)
        patch.setattr(Path, "is_file", forbid)
        patch.setattr(Path, "exists", forbid)
        patch.setattr(registry._reconciler, "reconcile", forbid)
        patch.setattr(registry._reconciler._reader, "read", forbid)
        patch.setattr(registry, "_publish_observation", forbid)
        latest_duplicate = _register_file(registry, uri=uri, path=source, owner_id="duplicate-agents")
    assert latest_duplicate is refreshed
    assert read_count == 2
    assert subscription.pending() == ()
    registry.unsubscribe_observation(subscription)


@pytest.mark.asyncio
async def test_registered_internal_skill_is_refreshed_by_resource_subscription(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_path = workspace / ".bkyd" / "skills" / "demo" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("v1\n", encoding="utf-8")
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=watcher,
    )
    _register_file(
        registry,
        uri="backyard://workspace/test/resources/skills/demo/SKILL.md",
        path=skill_path,
        owner_id="workspace-skill-demo",
    )

    await registry.start()
    try:
        skill_path.write_text("v2\n", encoding="utf-8")
        for _ in range(100):
            if registry.snapshot("backyard://workspace/test/resources/skills/demo/SKILL.md").content == "v2\n":
                break
            await asyncio.sleep(0.02)
        assert registry.snapshot("backyard://workspace/test/resources/skills/demo/SKILL.md").content == "v2\n"
    finally:
        await registry.stop()
        await watcher.shutdown()


def test_unavailable_refresh_retains_previous_valid_content(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "AGENTS.md"
    source.write_text("valid\n", encoding="utf-8")
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    _register_file(
        registry,
        uri="backyard://workspace/test/resources/agent-spec/root/AGENTS.md",
        path=source,
        owner_id="invalid-agents-utf8",
    )

    source.write_bytes(b"\xff\xfe")
    snapshot = registry.refresh("backyard://workspace/test/resources/agent-spec/root/AGENTS.md")

    assert snapshot.available is False
    assert snapshot.content == "valid\n"
    assert snapshot.revision is not None


def test_optional_agents_absence_empty_body_and_deletion_have_distinct_revisions(tmp_path: Path) -> None:
    uri = "backyard://workspace/test/resources/agent-spec/root/AGENTS.md"
    watcher = WorkspaceFileWatchService(workspace_root=tmp_path)
    registry = WorkspaceFileResourceRegistry(workspace_root=tmp_path, watch_service=watcher)
    path = tmp_path / "AGENTS.md"
    absent = _register_file(registry, uri=uri, path=path, owner_id="optional-agents", optional=True)
    assert absent.available and not absent.exists and absent.revision and absent.content == ""
    path.write_text("")
    empty = registry.refresh(uri)
    assert empty.available and empty.exists and empty.content == ""
    path.write_text("实际正文\n")
    body = registry.refresh(uri)
    assert body.available and body.exists and body.content == "实际正文\n"
    path.unlink()
    deleted = registry.refresh(uri)
    assert deleted == absent
    assert len({absent.revision, empty.revision, body.revision}) == 3


def test_duplicate_optional_absence_reuses_snapshot_and_keeps_handle_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uri = "backyard://workspace/test/resources/agent-spec/root/AGENTS.md"
    path = tmp_path / "AGENTS.md"
    registry = WorkspaceFileResourceRegistry(
        workspace_root=tmp_path,
        watch_service=WorkspaceFileWatchService(workspace_root=tmp_path),
    )
    absent = _register_file(registry, uri=uri, path=path, owner_id="optional-duplicate-agents", optional=True)
    assert absent.available and not absent.exists and absent.revision

    def forbid(*_args, **_kwargs):
        raise AssertionError("已发布 optional absence 不得重新读取")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", forbid)
        patch.setattr(Path, "absolute", forbid)
        patch.setattr(Path, "is_file", forbid)
        patch.setattr(Path, "exists", forbid)
        patch.setattr(registry._reconciler, "reconcile", forbid)
        patch.setattr(registry._reconciler._reader, "read", forbid)
        duplicate = _register_file(
            registry, uri=uri, path=path, owner_id="optional-duplicate-agents", optional=True,
        )
        assert duplicate is absent
        with pytest.raises(ValueError, match="来源 handle 绑定冲突"):
            _register_file(registry, uri=uri, path=path, owner_id="optional-duplicate-agents")

    path.write_text("actual\n", encoding="utf-8")
    refreshed = registry.refresh(uri)
    assert refreshed.available and refreshed.exists and refreshed.content == "actual\n"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", forbid)
        patch.setattr(Path, "absolute", forbid)
        patch.setattr(Path, "is_file", forbid)
        patch.setattr(Path, "exists", forbid)
        patch.setattr(registry._reconciler, "reconcile", forbid)
        patch.setattr(registry._reconciler._reader, "read", forbid)
        duplicate_after_refresh = _register_file(
            registry, uri=uri, path=path, owner_id="optional-duplicate-agents", optional=True,
        )
    assert duplicate_after_refresh is refreshed


def test_required_missing_source_does_not_publish_optional_absence(tmp_path: Path) -> None:
    uri = "backyard://workspace/test/resources/skills/demo/SKILL.md"
    registry = WorkspaceFileResourceRegistry(
        workspace_root=tmp_path, watch_service=WorkspaceFileWatchService(workspace_root=tmp_path),
    )
    snapshot = _register_file(registry, uri=uri, path=tmp_path / "SKILL.md", owner_id="required-skill")
    assert not snapshot.available and not snapshot.exists and snapshot.revision is None
    assert "不存在" in snapshot.error

    source = tmp_path / "SKILL.md"
    source.write_text("available after retry\n", encoding="utf-8")
    retried = _register_file(registry, uri=uri, path=source, owner_id="required-skill")
    assert retried.available and retried.exists
    assert retried.content == "available after retry\n"


def test_register_file_rejects_uri_bound_to_a_different_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first_path = workspace / "first.md"
    second_path = workspace / "second.md"
    first_path.write_text("first\n", encoding="utf-8")
    second_path.write_text("second\n", encoding="utf-8")
    uri = "backyard://workspace/test/resources/skills/demo/SKILL.md"
    registry = WorkspaceFileResourceRegistry(
        workspace_root=workspace,
        watch_service=WorkspaceFileWatchService(workspace_root=workspace),
    )
    first = _register_file(registry, uri=uri, path=first_path, owner_id="path-binding-skill")

    with pytest.raises(ValueError, match="资源 URI 绑定冲突"):
        _register_file(registry, uri=uri, path=second_path, owner_id="path-binding-skill")

    assert registry.snapshot(uri) is first


def test_watch_filter_keeps_registered_target_during_new_file_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    watcher = WorkspaceFileWatchService(workspace_root=workspace)
    registry = WorkspaceFileResourceRegistry(workspace_root=workspace, watch_service=watcher)
    paths = [workspace / name for name in ("first.md", "target.md", "new.md")]
    for index, path in enumerate(paths):
        path.write_text(f"正文 {index}\n", encoding="utf-8")
    for index in range(2):
        _register_file(registry, uri=f"backyard://workspace/test/resources/files/root/{paths[index].name}",
                       path=paths[index], owner_id=f"watch-race-{index}")
    original = registry._handle_path
    registered = False

    def register_during_path_read(handle):
        nonlocal registered
        if not registered:
            registered = True
            _register_file(registry, uri="backyard://workspace/test/resources/files/root/new.md",
                           path=paths[2], owner_id="watch-race-2")
        return original(handle)

    # 精确模拟编译线程在过滤器读取路径期间登记来源；不靠概率重跑竞争。
    monkeypatch.setattr(registry, "_handle_path", register_during_path_read)
    assert registry._is_relevant_change(WorkspaceFileChange(kind="edit", path=str(paths[1])))
    assert registry._is_relevant_change(WorkspaceFileChange(kind="edit", path=str(paths[2])))
    assert registry.snapshot("backyard://workspace/test/resources/files/root/new.md").content == "正文 2\n"
