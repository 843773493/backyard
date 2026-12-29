"""只允许复用同一负载的完整停机快照，每次运行独占可写副本。"""

from zipfile import ZipFile

import pytest

from tests.support.e2e_control import warm_turn_seed as seed


@pytest.fixture
def snapshot(tmp_path):
    source = tmp_path / "source"
    (source / "sessions").mkdir(parents=True)
    (source / "sessions/rollout.sqlite").write_bytes(b"settled")
    (source / "workspace.jsonc").write_text("old")
    archive = tmp_path / "history.zip"
    seed.save_seed(archive, source, key="key", history=["record"] * (4 * seed.SEED_TURNS),
                   catalog=["read_file"], previous={"lastTurn": "127"})
    return archive


def test_seed_private_copies_keep_current_config(snapshot, tmp_path):
    for name in ("first", "second"):
        data = tmp_path / name
        data.mkdir()
        (data / "workspace.jsonc").write_text(name)
        status, restored = seed.restore_seed(snapshot, data, key="key")
        assert status == "hit" and restored["previous"] == {"lastTurn": "127"}
        assert restored["catalog"] == ["read_file"] and len(restored["history"]) == 508
        assert (data / "workspace.jsonc").read_text() == name
        database = data / "sessions/rollout.sqlite"
        assert database.read_bytes() == b"settled"
        database.write_bytes(b"mutated")


def test_seed_invalidation(snapshot, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    assert seed.restore_seed(snapshot, target, key="changed") == ("changed", None)
    with ZipFile(snapshot) as archive:
        manifest = archive.read("seed.json")
    with ZipFile(snapshot, "w") as archive:
        archive.writestr("seed.json", manifest)
    assert seed.restore_seed(snapshot, target, key="key") == ("incomplete", None)
    snapshot.write_bytes(b"truncated")
    assert seed.restore_seed(snapshot, target, key="key") == ("damaged", None)
    snapshot.unlink()
    assert seed.restore_seed(snapshot, target, key="key") == ("missing", None)
    assert not list(target.iterdir())


def test_seed_key_tracks_config_and_storage_format(tmp_path, monkeypatch):
    config = tmp_path / "workspace.jsonc"
    config.write_text("A")
    original = seed.seed_key(config)
    config.write_text("B")
    assert seed.seed_key(config) != original
    config.write_text("A")
    assert seed.seed_key(config) == original
    monkeypatch.setattr(seed, "ROLLOUT_SCHEMA_VERSION", seed.ROLLOUT_SCHEMA_VERSION + 1)
    assert seed.seed_key(config) != original
