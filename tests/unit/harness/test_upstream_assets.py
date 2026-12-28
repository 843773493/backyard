"""同一测试文件的本地清单、并发发布和容量回归。"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.harness.python.run_context import TestRunContext
from tests.harness.python.upstream_assets import ScenarioCache


@pytest.fixture
def cache(tmp_path: Path):
    context = TestRunContext.from_test_file(Path("tests/test_scenario.py"), project_root=tmp_path)

    def begin(node="scene", instruction="prompt", limit=8192):
        return ScenarioCache(context, nodes=(node,), dependencies=frozenset({"model"}),
                             inputs={"instruction": instruction}, max_bytes=limit)

    return begin


def test_cas_and_private_snapshot_while_recording_another_version(cache):
    old = cache()
    newer = cache()
    with pytest.raises(FileNotFoundError):
        old.read()
    digest = newer.publish({"model": b"first", "tool": b"first"}, seed=47)
    reader = cache()
    data, seed = reader.read()
    assert reader.digest == digest and seed == 47
    assert len(list((reader.root / "objects").iterdir())) == 1
    with pytest.raises(RuntimeError, match="过期"):
        old.publish({"model": b"late"})
    with pytest.raises(ValueError, match="不匹配"):
        cache(instruction="changed").read()
    cache().publish({"model": b"second"})
    assert data == {"model": b"first", "tool": b"first"}
    assert cache().read()[0] == {"model": b"second"}
    assert len(list((reader.root / "objects").iterdir())) == 1


def test_capacity_eviction_and_failed_publication_keep_previous_selection(cache, monkeypatch):
    import tests.harness.python.upstream_assets as owner

    cache().publish({"model": b"a" * 2500})
    cache(node="cold").publish({"model": b"b" * 2500})
    assert cache().read()[0]["model"] == b"a" * 2500
    cache(node="fresh").publish({"model": b"c" * 2500})
    with pytest.raises(FileNotFoundError):
        cache(node="cold").read()
    with pytest.raises(ValueError, match="容量"):
        cache().publish({"model": b"d" * 8192})
    pending = cache()
    write = owner.atomic_write

    def interrupted(path, data):
        if path == pending.index:
            raise OSError("interrupted")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(owner, "atomic_write", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            pending.publish({"model": b"uncommitted"})
    current = cache()
    assert current.read()[0] == {"model": b"a" * 2500}
    assert cache(node="fresh").read()[0] == {"model": b"c" * 2500}
    for obj in (current.root / "objects").iterdir():
        obj.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="摘要"):
        current.read()
