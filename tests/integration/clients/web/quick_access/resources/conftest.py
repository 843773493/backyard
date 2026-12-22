"""资源 Quick Access 页面共用正式 Workbench 静态资产。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.harness.python.web_workbench import source_workbench_assets


@pytest.fixture
def resource_web_assets(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Path:
    prepared = os.getenv("BACKYARD_SOURCE_WEB_ASSETS")
    assets = source_workbench_assets(request, prepared)
    assert (assets / "version.json").is_file(), assets
    monkeypatch.setenv("BACKYARD_WEB_ASSETS", str(assets))
    return assets
