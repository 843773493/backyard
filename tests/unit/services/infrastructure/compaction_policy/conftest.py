"""压缩策略 owner 的正式隔离工作区 fixture。"""

from __future__ import annotations

from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

import pytest

from app.services.infrastructure.compaction_policy import (
    CompactionPolicyOwner,
    EndpointIdentity,
)
from tests.harness.python.run_context import TestRunContext


@pytest.fixture
def policy_workspace(request: pytest.FixtureRequest) -> Path:
    context = TestRunContext.from_test_file(Path(request.node.path)).prepare()
    identity = sha256(request.node.nodeid.encode("utf-8")).hexdigest()[:16]
    workspace = context.workspace_root / context.run_root.name / identity
    workspace.mkdir(parents=True, exist_ok=False)
    return workspace


@pytest.fixture
def endpoint() -> EndpointIdentity:
    return EndpointIdentity.from_api_base(
        provider_id="provider-a",
        model_id="model-a",
        protocol="responses",
        api_base="https://api.example.test/v1",
        capability_generation="profile-v1",
        prompt_contract_version="summary-v1",
        deployment_id="deployment-a",
    )


@pytest.fixture
def policy_owner(policy_workspace: Path) -> Iterator[CompactionPolicyOwner]:
    with CompactionPolicyOwner(policy_workspace) as owner:
        yield owner
