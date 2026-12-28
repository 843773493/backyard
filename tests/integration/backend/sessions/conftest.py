"""Session 集成测试共享的会话与离线附件输入 fixture。"""

from weakref import ref

import pytest

from app.services.infrastructure.rollout_context.provider.target_projection import (
    TargetProjections,
)
from tests.integration.backend.sessions.attachment_migration.legacy_inputs import (
    backup_case as backup_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.attachment_migration.legacy_inputs import (
    legacy_case_factory as legacy_case_factory,  # noqa: PLC0414
)
from tests.integration.backend.sessions.attachment_migration.legacy_inputs import (
    legacy_schema3_inputs as legacy_schema3_inputs,  # noqa: PLC0414
)
from tests.integration.backend.sessions.attachment_migration.legacy_inputs import (
    shared_blob_case as shared_blob_case,  # noqa: PLC0414
)
from tests.integration.backend.sessions.test_catalog_startup_identity import (
    startup_container as attachment_migration_container,  # noqa: F401
)
from tests.support.model_stream.compaction_model import (
    compaction_summary_model as compaction_summary_model,  # noqa: PLC0414 - 本地模型流候选摘要 fixture
)


@pytest.fixture
def execution_projections(monkeypatch: pytest.MonkeyPatch):
    """压缩采用会替换活动选集。只弱引用其缓存，避免观察器延长旧投影的寿命。"""
    publications: dict[ref[TargetProjections], list[bool]] = {}
    positions = {}
    publish = TargetProjections.publish
    detach = TargetProjections.detach

    def observe(cache, prefix):
        key = ref(cache)
        if prefix.predecessor is not None:
            # 首次采用只有在同一目标从上次执行独占移交后才能引用原位置。
            assert prefix.predecessor is positions[key][prefix.target]
        publish(cache, prefix)
        positions.setdefault(key, {})[prefix.target] = prefix.position
        publications.setdefault(key, []).append(prefix.predecessor is not None)

    def handover(cache):
        inherited = detach(cache)
        assert len(cache) == cache.retained_bytes == cache.encoded_bytes == 0
        positions[ref(inherited)] = positions.pop(ref(cache), {})
        return inherited

    monkeypatch.setattr(TargetProjections, "publish", observe)
    monkeypatch.setattr(TargetProjections, "detach", handover)
    yield publications
    for owner in publications:
        if (cache := owner()) is not None:
            assert len(cache) == cache.retained_bytes == cache.encoded_bytes == 0
