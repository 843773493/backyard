"""显式预检只读真实登记，身份冲突不能变成猜测映射或可应用状态。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from app.gateway.control.gateway_registry.snapshot import read_workspace_registry
from app.gateway.control.gateway_state import GatewayStateStore
from configs.cli import main
from configs.maintenance import workspace_identity_migration as migration
from configs.maintenance.workspace_identity_migration import (
    preview_workspace_identity_migration,
)
from tests.unit.configs.conftest import LegacyGateway

LOCAL_ALIAS = "gw_local_0"


def _workspace_id(case: LegacyGateway, alias: str = LOCAL_ALIAS) -> str:
    return case.metadata["workspaces"][alias]["workspace_id"]


def _registry(case: LegacyGateway) -> dict[str, object]:
    with closing(sqlite3.connect(case.database)) as connection:
        payload = read_workspace_registry(connection)
    assert payload is not None
    return payload


def _alter_target(case: LegacyGateway, alias: str, **changes: object) -> None:
    # 只离线改变冻结输入副本，不调用新 runtime 重新生成旧登记。
    with closing(sqlite3.connect(case.database)) as connection:
        payload = json.loads(connection.execute(
            "SELECT payload_json FROM gateway_workspace_registry WHERE workspace_id=?", (alias,),
        ).fetchone()[0])
        connection.execute("UPDATE gateway_workspace_registry SET payload_json=? WHERE workspace_id=?",
                           (json.dumps({**payload, **changes}), alias))
        connection.commit()


def _alter_metadata(case: LegacyGateway, **changes: object) -> None:
    with closing(sqlite3.connect(case.database)) as connection:
        payload = json.loads(connection.execute(
            "SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'",
        ).fetchone()[0])
        connection.execute("UPDATE gateway_config SET payload_json=? WHERE config_key='workspace_registry_meta'",
                           (json.dumps({**payload, **changes}),))
        connection.commit()


@pytest.fixture
def registered(legacy_gateway: LegacyGateway) -> LegacyGateway:
    with closing(sqlite3.connect(legacy_gateway.database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    return legacy_gateway


@pytest.fixture
def current_state(registered: LegacyGateway) -> Iterator[GatewayStateStore]:
    # 当前 owner 生成业务状态，旧库只接收离线复制的旧格式输入。
    with GatewayStateStore(path=registered.directory / "current-owner/gateway.sqlite") as state:
        yield state


def _dump(path: Path) -> str:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        return "\n".join(connection.iterdump())


def _view_rows(path: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT * FROM user_view_state ORDER BY user_id,workspace_id,session_id"
        )]


@pytest.fixture
def write_view_state(registered: LegacyGateway, current_state: GatewayStateStore) -> Callable[[str, str, str], sqlite3.Row]:
    ordinal = 0
    with closing(sqlite3.connect(registered.database)) as connection:
        connection.execute("DELETE FROM user_view_state")
        connection.commit()

    def write(user_id: str, workspace_id: str, session_id: str) -> sqlite3.Row:
        nonlocal ordinal
        ordinal += 1
        with closing(sqlite3.connect(registered.database)) as destination:
            destination.execute("INSERT OR IGNORE INTO user_account VALUES(?,?,?,?)",
                (user_id, "保留用户显示名", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
            destination.execute("INSERT INTO user_view_state VALUES(?,?,?,?,?,?,?,?,?)",
                (user_id, workspace_id, session_id, f"保留正文:{LOCAL_ALIAS}", 128.5 + ordinal,
                 bool(ordinal % 2), ordinal, not bool(ordinal % 2), "2026-01-01T00:00:00Z"))
            destination.commit()
            destination.row_factory = sqlite3.Row
            return destination.execute("SELECT * FROM user_view_state WHERE user_id=? AND workspace_id=? AND session_id=?",
                                       (user_id, workspace_id, session_id)).fetchone()

    return write


def _cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr("sys.argv", ["backyard", "preview-workspace-identity", *args])
    main()


def test_empty_home_preview_never_installs_or_creates_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "missing"
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)

    def reject_write(*_args: object, **_kwargs: object) -> None:
        pytest.fail("只读预检不得创建 store 或安装配置")

    monkeypatch.setattr(GatewayStateStore, "__init__", reject_write)
    monkeypatch.setattr("configs.cli.migrate_gateway_storage_layout", reject_write)
    _cli(monkeypatch)
    report = json.loads(capsys.readouterr().out)
    assert report["read_only"] is True
    assert report["registry_source"] is report["gateway_id"] is None
    assert report["mappings"] == report["blockers"] == []
    assert report["apply_available"] is False
    assert not home.exists()


def test_existing_registration_is_verified_without_writes(registered: LegacyGateway) -> None:
    before = _dump(registered.database)
    identity = (registered.directory / "workspace-0") / ".bkyd/workspace-identity.json"
    original = identity.read_bytes()
    result = registered.preview()
    assert result.blockers == ()
    assert result.report()["mapping_complete"] is result.report()["apply_available"] is True
    assert len(result.mappings) == 3
    mapping = result.mappings[0]
    assert (mapping.registered_gateway_id, mapping.legacy_workspace_id) == (registered.gateway_id, LOCAL_ALIAS)
    assert (mapping.gateway_id, mapping.workspace_id) == (registered.gateway_id, _workspace_id(registered))
    assert mapping.verified is True
    assert result.registry_revision == _registry(registered)["registry_revision"]
    assert result.registry_source == str(registered.database)
    assert registered.preview() == result
    assert _dump(registered.database) == before
    assert identity.read_bytes() == original
    assert not ((registered.directory / "workspace-0") / ".bkyd/state").exists()
    assert not (registered.root / "workspaces.json").exists()


def test_same_uuid_in_different_native_roots_blocks_publication(registered: LegacyGateway) -> None:
    clone = registered.directory / "workspace-1"
    identity = (registered.directory / "workspace-0") / ".bkyd/workspace-identity.json"
    clone_identity = clone / ".bkyd/workspace-identity.json"
    shutil.copyfile(identity, clone_identity)
    _alter_target(registered, "gw_local_1", backend_workspace_id=_workspace_id(registered))
    backends = _registry(registered)["managed_backends"]
    assert isinstance(backends, list)
    for backend in backends:
        for member in backend["members"]:
            if member["workspace_id"] == "gw_local_1":
                member["backend_workspace_id"] = _workspace_id(registered)
    _alter_metadata(registered, managed_backends=backends)
    before = _dump(registered.database)
    navigation = registered.root / "navigation/workspace-tree.json"
    original_navigation = navigation.read_bytes()
    original_identity = identity.read_bytes()
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["duplicate_native_workspace", "invalid_navigation_reference"]
    assert len(result.mappings) == 3
    assert [item.workspace_id for item in result.mappings[:2]] == [_workspace_id(registered)] * 2
    assert result.report()["mapping_complete"] is False
    assert _dump(registered.database) == before
    assert navigation.read_bytes() == original_navigation
    assert identity.read_bytes() == clone_identity.read_bytes() == original_identity


def test_target_uuid_mismatch_is_reported_and_never_rebound(registered: LegacyGateway) -> None:
    actual = _workspace_id(registered)
    _alter_target(registered, LOCAL_ALIAS, backend_workspace_id=str(uuid4()))
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["workspace_identity_mismatch"]
    assert actual in result.blockers[0].detail
    assert result.mappings[0].verified is False
    assert json.loads(((registered.directory / "workspace-0") / ".bkyd/workspace-identity.json").read_bytes())["workspace_id"] == actual


def test_missing_workspace_identity_is_not_initialized(registered: LegacyGateway) -> None:
    identity = (registered.directory / "workspace-0") / ".bkyd/workspace-identity.json"
    identity.unlink()
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["local_identity_probe_failed"]
    assert result.mappings[0].verified is False
    assert not identity.exists()


def test_missing_cached_uuid_can_only_come_from_existing_native_identity(registered: LegacyGateway) -> None:
    actual = _workspace_id(registered)
    _alter_target(registered, LOCAL_ALIAS, backend_workspace_id=None)
    before = _dump(registered.database)
    result = registered.preview()
    assert result.blockers == ()
    mapping = result.mappings[0]
    assert mapping.workspace_id == actual and mapping.verified
    assert _dump(registered.database) == before


def test_missing_gateway_identity_is_not_initialized(
    registered: LegacyGateway, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    identity = registered.root / "identity.json"
    identity.unlink()
    with pytest.raises(SystemExit) as error:
        _cli(monkeypatch)
    assert error.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["read_only"] is True
    assert "gateway_identity" in report["error"]
    assert "registry_identity_preflight" in report["diagnostic"]
    assert "FileNotFoundError" in report["diagnostic"]
    assert not identity.exists()


def test_legacy_file_conflicting_with_authoritative_sqlite_is_not_chosen(registered: LegacyGateway) -> None:
    payload = _registry(registered)
    payload["active_workspace_id"] = None
    legacy = registered.root / "workspaces.json"
    legacy.write_text(json.dumps(payload))
    original = legacy.read_bytes()
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["registry_sources_conflict"]
    assert result.registry_source == str(registered.database)
    assert legacy.read_bytes() == original


def test_legacy_file_alone_uses_same_mapping_without_creating_sqlite(registered: LegacyGateway) -> None:
    payload = _registry(registered)
    other = registered.root / "file-only"
    other.mkdir()
    (other / "workspaces.json").write_text(json.dumps(payload))
    (other / "identity.json").write_text(json.dumps({"gateway_id": registered.gateway_id}))
    result = preview_workspace_identity_migration(gateway_root=other, project_root=Path.cwd())
    assert result.blockers == ()
    assert result.mappings == registered.preview().mappings
    assert not (other / "gateway.sqlite").exists()


@pytest.mark.parametrize("owner_ids", [
    ("gateway_" + "a" * 32, "gateway_" + "b" * 32),
    ("gateway_" + "a" * 32, "gateway_" + "a" * 32),
])
@pytest.mark.parametrize("legacy_gateway", [True], indirect=True)
def test_remote_uuid_keeps_gateway_and_connection_identity_and_requires_confirmation(
    registered: LegacyGateway, owner_ids: tuple[str, str],
    write_view_state: Callable[[str, str, str], sqlite3.Row],
) -> None:
    connections = _registry(registered)["remote_gateway_connections"]
    assert isinstance(connections, list)
    for index, owner in enumerate(owner_ids):
        connections[index].update(remote_gateway_id=owner, name="名称里不能泄露 secret-sentinel", host="host-sentinel",
                                  username="username-sentinel", private_key_path="/credentials/private-sentinel")
        _alter_target(registered, f"gw_remote_{index}", backend_workspace_id=_workspace_id(registered))
    _alter_metadata(registered, remote_gateway_connections=connections)
    navigation_path = registered.root / "navigation/workspace-tree.json"
    navigation = json.loads(navigation_path.read_bytes())
    distinct_owners = list(dict.fromkeys(owner_ids))
    navigation["nodes"].extend({**navigation["nodes"][0], "node_id": f"gwn_remote_{index}",
                                "workspace_id": f"gw_remote_{owner_ids.index(owner)}", "position": 4 + index}
                               for index, owner in enumerate(distinct_owners))
    navigation_path.write_text(json.dumps(navigation))
    aliases = ["gw_local_0", "gw_local_1", "gw_local_2", "gw_remote_0", "gw_remote_1"]
    for alias in aliases:
        write_view_state("remote-user", alias, "same-session")
    original_navigation = navigation_path.read_bytes()
    original_database = _dump(registered.database)
    original_views = _view_rows(registered.database)
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["remote_identity_unverified", "remote_identity_unverified"]
    remote = result.mappings[3:]
    assert [item.gateway_id for item in remote] == list(owner_ids)
    assert {item.workspace_id for item in remote} == {_workspace_id(registered)}
    assert [item.connection_id for item in remote] == ["rgw_fixture_0", "rgw_fixture_1"]
    assert all(not item.verified for item in remote)
    navigation_refs = [item for item in result.references if item.source == "navigation/workspace-tree.json"]
    view_refs = [item for item in result.references if item.source == "user_view_state.workspace_id"]
    assert [item.gateway_id for item in navigation_refs] == [registered.gateway_id] * 3 + distinct_owners
    assert len({item.record_id for item in navigation_refs}) == 3 + len(distinct_owners)
    assert [(json.loads(item.record_id), item.gateway_id) for item in view_refs] == [
        (["remote-user", identity, "same-session"], owner)
        for identity, owner in zip(aliases, [registered.gateway_id] * 3 + list(owner_ids), strict=True)
    ]
    assert {item.workspace_id for item in result.references} == {value["workspace_id"] for value in registered.metadata["workspaces"].values()}
    assert navigation_path.read_bytes() == original_navigation
    assert _view_rows(registered.database) == original_views
    assert _dump(registered.database) == original_database
    assert "sentinel" not in json.dumps(result.report())


@pytest.mark.parametrize("legacy_gateway", [True], indirect=True)
def test_navigation_aliases_converging_on_one_native_owner_block_without_repair(registered: LegacyGateway) -> None:
    path = registered.root / "navigation/workspace-tree.json"
    navigation = json.loads(path.read_bytes())
    navigation["nodes"].extend({**navigation["nodes"][0], "node_id": f"gwn_remote_{index}",
                                "workspace_id": f"gw_remote_{index}", "position": 4 + index} for index in range(2))
    path.write_text(json.dumps(navigation))
    before, original = _dump(registered.database), path.read_bytes()
    result = registered.preview()
    assert [item.code for item in result.blockers] == [
        "remote_identity_unverified", "remote_identity_unverified", "invalid_navigation_reference",
    ]
    assert result.blockers[-1].source == str(path)
    assert "重复规范引用" in result.blockers[-1].detail
    assert result.report()["mapping_complete"] is result.report()["apply_available"] is False
    assert not [item for item in result.references if item.source == "navigation/workspace-tree.json"]
    assert path.read_bytes() == original and _dump(registered.database) == before


def test_live_generation_blocks_preview_and_cli_reports_failure_without_settling(
    registered: LegacyGateway, current_state: GatewayStateStore,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    current_state.record_gateway_runtime_generation(
        generation_id="gateway-live", process_id=123, loaded_source="active", candidate_id=None,
        active_revision=1, pending_revision=None, candidate_digest=None, effective_digest="digest",
        secret_binding_digest=None, fencing_token=None, listener_state="serving", state="active",
    )
    with closing(current_state.connection()) as source, closing(sqlite3.connect(registered.database)) as destination:
        row = source.execute("SELECT * FROM gateway_runtime_generation WHERE generation_id='gateway-live'").fetchone()
        destination.execute(f"INSERT INTO gateway_runtime_generation VALUES({','.join('?' for _ in row)})", tuple(row))
        destination.commit()
    before = _dump(registered.database)
    with pytest.raises(SystemExit) as error:
        _cli(monkeypatch)
    assert error.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["blockers"] == [{"code": "unsettled_control_state", "source": "gateway_runtime_generation:gateway-live", "detail": "状态尚未结算: active"}]
    assert report["apply_available"] is False
    assert _dump(registered.database) == before


@pytest.mark.parametrize("version", [12, 14])
def test_unknown_registry_version_is_not_guessed(registered: LegacyGateway, version: int) -> None:
    _alter_metadata(registered, schema_version=version)
    with pytest.raises(ValueError, match="registry 合同 13"):
        registered.preview()


def test_cli_reports_actionable_contract_rejection(
    registered: LegacyGateway, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _alter_metadata(registered, schema_version=12)
    with pytest.raises(SystemExit) as error:
        _cli(monkeypatch)
    assert error.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["error"] == "工作区身份预检只支持 registry 合同 13；先完成既有版本升级"
    assert report["read_only"] is True


@pytest.mark.parametrize("database_bytes", [b"", b"not a sqlite database"])
def test_cli_reports_unreadable_database_without_changing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], database_bytes: bytes,
) -> None:
    home = tmp_path / "home"
    database = home / "state/gateway/gateway.sqlite"
    database.parent.mkdir(parents=True)
    database.write_bytes(database_bytes)
    monkeypatch.setenv("BACKYARD_HOME", str(home))
    monkeypatch.delenv("BACKYARD_GATEWAY_ROOT", raising=False)
    with pytest.raises(SystemExit) as error:
        _cli(monkeypatch)
    assert error.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["read_only"] is True
    assert report["action"] == "preview-workspace-identity"
    assert "registry_identity_preflight" in report["diagnostic"]
    assert report["error"] == (
        "no such table: schema_migrations" if not database_bytes else "file is not a database"
    )
    assert database.read_bytes() == database_bytes
    assert set(database.parent.iterdir()) == {database}


def test_parent_cycle_is_reported_without_recursion_or_repair(registered: LegacyGateway) -> None:
    _alter_target(registered, LOCAL_ALIAS, parent_workspace_id=LOCAL_ALIAS)
    before = _dump(registered.database)
    result = registered.preview()
    assert [item.code for item in result.blockers] == ["workspace_parent_cycle"]
    assert _dump(registered.database) == before


def test_registry_metadata_and_rows_share_one_read_snapshot(
    registered: LegacyGateway, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = registered.preview()
    assert original.registry_revision is not None
    factory = sqlite3.connect
    published = False

    def connection(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro")
        read = factory(database, uri=uri)

        def during_read(sql: str) -> None:
            nonlocal published
            if "SELECT payload_json FROM gateway_workspace_registry" not in sql or published:
                return
            published = True
            with closing(factory(registered.database)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                target = json.loads(writer.execute("SELECT payload_json FROM gateway_workspace_registry WHERE workspace_id=?", (LOCAL_ALIAS,)).fetchone()[0])
                target["name"] = "读取中发布的新版本"
                writer.execute("UPDATE gateway_workspace_registry SET payload_json=? WHERE workspace_id=?", (json.dumps(target), LOCAL_ALIAS))
                meta = json.loads(writer.execute("SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'").fetchone()[0])
                meta["registry_revision"] += 1
                writer.execute("UPDATE gateway_config SET payload_json=? WHERE config_key='workspace_registry_meta'", (json.dumps(meta),))
                writer.execute("UPDATE registry_meta SET revision=revision+1 WHERE registry_key='workspace'")
                writer.commit()

        read.set_trace_callback(during_read)
        return read

    with monkeypatch.context() as patch:
        patch.setattr(migration.sqlite3, "connect", connection)
        assert registered.preview() == original
        updated = registered.preview()
    assert published and updated.blockers == ()
    assert updated.registry_revision == original.registry_revision + 1
    assert updated.registry_digest != original.registry_digest
    targets = _registry(registered)["targets"]
    assert isinstance(targets, list) and isinstance(targets[0], dict)
    assert targets[0]["name"] == "读取中发布的新版本"


def test_navigation_preview_maps_only_workspace_references_without_synchronizing(
    registered: LegacyGateway,
) -> None:
    path = registered.root / "navigation/workspace-tree.json"
    tree = json.loads(path.read_bytes())
    folder, = [node for node in tree["nodes"] if node["kind"] == "workspace_folder"]
    folder["name"] = LOCAL_ALIAS
    path.write_text(json.dumps(tree))
    original = path.read_bytes()
    result = registered.preview()
    assert result.blockers == ()
    references = result.report()["references"]
    assert isinstance(references, list)
    assert [item for item in references if item["source"] == "navigation/workspace-tree.json"] == [{
        "source": "navigation/workspace-tree.json", "record_id": node["node_id"],
        "legacy_workspace_id": node["workspace_id"],
        "gateway_id": registered.gateway_id, "workspace_id": _workspace_id(registered, node["workspace_id"]),
    } for node in tree["nodes"] if node["kind"] == "workspace_ref"]
    assert path.read_bytes() == original
    assert folder["kind"] == "workspace_folder" and folder["name"] == LOCAL_ALIAS


@pytest.mark.parametrize("corruption", ["unknown_workspace", "duplicate_node", "parent_cycle", "schema_version"])
def test_navigation_corruption_blocks_preview_without_repair(
    registered: LegacyGateway, corruption: str,
) -> None:
    path = registered.root / "navigation/workspace-tree.json"
    payload = json.loads(path.read_bytes())
    if corruption == "unknown_workspace":
        node = next(node for node in payload["nodes"] if node["kind"] == "workspace_ref")
        node["workspace_id"] = "gw_unmapped"
    elif corruption == "duplicate_node":
        payload["nodes"].append(payload["nodes"][0])
    elif corruption == "parent_cycle":
        node, = [node for node in payload["nodes"] if node["kind"] == "workspace_folder"]
        node["parent_node_id"] = node["node_id"]
    else:
        payload["schema_version"] = 2
    path.write_text(json.dumps(payload))
    original = path.read_bytes()
    result = registered.preview()
    blocker, = result.blockers
    assert blocker.code == "invalid_navigation_reference"
    assert blocker.source == str(path)
    assert result.report()["mapping_complete"] is False
    assert not [item for item in result.references if item.source == "navigation/workspace-tree.json"]
    assert path.read_bytes() == original


def test_navigation_without_registry_is_not_discarded_or_given_new_identity(registered: LegacyGateway) -> None:
    path = registered.root / "navigation/workspace-tree.json"
    payload = json.loads(path.read_bytes())
    payload["nodes"][0]["workspace_id"] = "gw_orphan"
    path.write_text(json.dumps(payload))
    registered.database.unlink()
    (registered.root / "identity.json").unlink()
    original = path.read_bytes()
    result = registered.preview()
    blocker, = result.blockers
    assert blocker.code == "invalid_navigation_reference"
    assert result.mappings == ()
    assert result.report()["mapping_complete"] is False
    assert path.read_bytes() == original
    assert not (registered.root / "identity.json").exists()
    assert not registered.database.exists()


def test_user_view_preview_maps_complete_original_keys_and_keeps_every_view_field(
    registered: LegacyGateway, write_view_state: Callable[[str, str, str], sqlite3.Row],
) -> None:
    other_alias = "gw_local_1"
    _alter_target(registered, other_alias, name=LOCAL_ALIAS)
    _alter_metadata(registered, active_workspace_id=other_alias)
    with closing(sqlite3.connect(registered.database)) as connection:
        connection.execute("UPDATE gateway_workspace_registry SET active=(workspace_id=?)", (other_alias,))
        connection.commit()
    records = [
        write_view_state("user-a", LOCAL_ALIAS, "same-session"),
        write_view_state("user-a", LOCAL_ALIAS, "session:with:separators"),
        write_view_state("user-b", LOCAL_ALIAS, "same-session"),
        write_view_state("user-b", other_alias, "same-session"),
    ]
    records.sort(key=lambda row: (row["user_id"], row["workspace_id"], row["session_id"]))
    before = _dump(registered.database)
    original_views = _view_rows(registered.database)
    assert original_views == [tuple(record) for record in records]
    result = registered.preview()
    assert result.blockers == () and result.report()["mapping_complete"] is True
    references = result.report()["references"]
    assert isinstance(references, list)
    assert [item for item in references if item["source"] == "user_view_state.workspace_id"] == [{
        "source": "user_view_state.workspace_id",
        "record_id": json.dumps((record["user_id"], record["workspace_id"], record["session_id"]), separators=(",", ":")),
        "legacy_workspace_id": record["workspace_id"], "gateway_id": registered.gateway_id,
        "workspace_id": _workspace_id(registered, record["workspace_id"]),
    } for record in records]
    assert _view_rows(registered.database) == original_views
    assert _dump(registered.database) == before
    assert registered.preview() == result


@pytest.mark.parametrize("reference_kind", ["unknown_key", "display_name", "backend_uuid"])
def test_user_view_unknown_reference_blocks_without_inferring_owner_or_changing_rows(
    registered: LegacyGateway, write_view_state: Callable[[str, str, str], sqlite3.Row],
    reference_kind: str,
) -> None:
    assert _workspace_id(registered) is not None
    workspace_id = {
        "unknown_key": "gw_unregistered", "display_name": "工作区 0",
        "backend_uuid": _workspace_id(registered),
    }[reference_kind]
    write_view_state("user-a", LOCAL_ALIAS, "known-session")
    unknown = write_view_state("user-a", workspace_id, LOCAL_ALIAS)
    before, original_views = _dump(registered.database), _view_rows(registered.database)
    result = registered.preview()
    blocker, = result.blockers
    record_id = json.dumps((unknown["user_id"], unknown["workspace_id"], unknown["session_id"]),
                           ensure_ascii=False, separators=(",", ":"))
    assert blocker.code == "unknown_user_view_workspace_reference"
    assert blocker.source == f"user_view_state:{record_id}" and workspace_id in blocker.detail
    assert result.report()["mapping_complete"] is False and result.report()["apply_available"] is False
    reference, = [item for item in result.references if item.source == "user_view_state.workspace_id"]
    assert reference.legacy_workspace_id == LOCAL_ALIAS
    assert _view_rows(registered.database) == original_views
    assert _dump(registered.database) == before


def test_user_view_without_registry_preserves_orphan_and_does_not_create_identity(
    registered: LegacyGateway, write_view_state: Callable[[str, str, str], sqlite3.Row],
) -> None:
    write_view_state("user-a", LOCAL_ALIAS, "orphan-session")
    with closing(sqlite3.connect(registered.database)) as connection:
        connection.execute("DELETE FROM gateway_workspace_registry")
        connection.execute("DELETE FROM gateway_config WHERE config_key='workspace_registry_meta'")
        connection.execute("DELETE FROM registry_meta WHERE registry_key='workspace'")
        connection.commit()
    # 本用例只检查视图孤项，导航孤项由独立用例保留并验证。
    (registered.root / "navigation/workspace-tree.json").unlink()
    identity = registered.root / "identity.json"
    identity.unlink()
    before, original_views = _dump(registered.database), _view_rows(registered.database)
    result = registered.preview()
    blocker, = result.blockers
    assert blocker.code == "unknown_user_view_workspace_reference"
    assert result.mappings == result.references == () and result.gateway_id is None
    assert result.report()["mapping_complete"] is False
    assert _view_rows(registered.database) == original_views and _dump(registered.database) == before
    assert not identity.exists()


def test_user_view_ambiguous_registered_key_is_rejected_without_changing_original_rows(
    registered: LegacyGateway, write_view_state: Callable[[str, str, str], sqlite3.Row],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    write_view_state("user-a", LOCAL_ALIAS, "retained-session")
    with closing(sqlite3.connect(registered.database)) as connection:
        row = connection.execute("SELECT payload_json,updated_at FROM gateway_workspace_registry").fetchone()
        payload = json.loads(row[0])
        payload["backend_workspace_id"] = str(uuid4())
        connection.execute(
            "INSERT INTO gateway_workspace_registry(workspace_id,position,active,payload_json,updated_at) VALUES(?,?,?,?,?)",
            ("gw_duplicate_row", 1, 0, json.dumps(payload), row[1]),
        )
        connection.commit()
    before, original_views = _dump(registered.database), _view_rows(registered.database)
    with pytest.raises(SystemExit) as error:
        _cli(monkeypatch)
    assert error.value.code == 1
    report = json.loads(capsys.readouterr().out)
    assert report["read_only"] is True and report["error"] == "Gateway registry 工作区别名重复"
    assert _view_rows(registered.database) == original_views and _dump(registered.database) == before


def test_user_view_and_registry_are_read_from_one_snapshot(
    registered: LegacyGateway, write_view_state: Callable[[str, str, str], sqlite3.Row],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_key = LOCAL_ALIAS
    original = write_view_state("user-a", original_key, "snapshot-session")
    factory = sqlite3.connect
    read_connections: list[str] = []
    published_dump: str | None = None
    replacement_key = "gw_after_snapshot"

    def during_read(sql: str) -> None:
        nonlocal published_dump
        if "FROM user_view_state" not in sql or published_dump is not None:
            return
        with closing(factory(registered.database)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            target = json.loads(writer.execute("SELECT payload_json FROM gateway_workspace_registry WHERE workspace_id=?", (original_key,)).fetchone()[0])
            target["workspace_id"] = replacement_key
            writer.execute("UPDATE gateway_workspace_registry SET workspace_id=?,payload_json=? WHERE workspace_id=?",
                           (replacement_key, json.dumps(target), original_key))
            metadata = json.loads(writer.execute(
                "SELECT payload_json FROM gateway_config WHERE config_key='workspace_registry_meta'"
            ).fetchone()[0])
            metadata["registry_revision"] += 1
            metadata["active_workspace_id"] = replacement_key
            writer.execute("UPDATE gateway_config SET payload_json=? WHERE config_key='workspace_registry_meta'",
                           (json.dumps(metadata),))
            writer.execute("UPDATE registry_meta SET revision=revision+1 WHERE registry_key='workspace'")
            writer.execute("UPDATE user_view_state SET workspace_id=?,turn_anchor=?",
                           (replacement_key, "并发 writer 提交的新正文"))
            writer.commit()
            published_dump = "\n".join(writer.iterdump())

    def connect(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro")
        read_connections.append(database)
        connection = factory(database, uri=uri)
        connection.set_trace_callback(during_read)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(migration.sqlite3, "connect", connect)
        result = registered.preview()
    assert len(read_connections) == 1 and published_dump is not None
    assert result.blockers == ()
    mapping = result.mappings[0]
    reference, = [item for item in result.references if item.source == "user_view_state.workspace_id"]
    assert mapping.legacy_workspace_id == reference.legacy_workspace_id == original_key
    assert json.loads(reference.record_id) == [original["user_id"], original["workspace_id"], original["session_id"]]
    assert _dump(registered.database) == published_dump
    assert _view_rows(registered.database)[0][1:4] == (
        replacement_key, original["session_id"], "并发 writer 提交的新正文",
    )
