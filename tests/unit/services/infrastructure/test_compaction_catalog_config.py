from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.infrastructure.config.policy import workspace_config_policy
from app.services.infrastructure.config_service import ConfigService
from configs.installer import install_user_configuration


def _config_service(tmp_path: Path, sources: list[dict[str, object]] | None) -> ConfigService:
    install_user_configuration(config_root=tmp_path, profile="default")
    runtime = (
        {}
        if sources is None
        else {"compaction": {"catalog": {"trusted_sources": sources}}}
    )
    config_path = tmp_path / "workspace.jsonc"
    config_path.write_text(
        json.dumps(
            {
                "config_version": 6,
                "extends": "builtin:workspace",
                "settings": {"workspace": {"runtime": runtime}},
            }
        ),
        encoding="utf-8",
    )
    return ConfigService(
        config_dir=Path.cwd() / "configs",
        config_path=config_path,
    )


def test_compaction_catalog_sources_default_off_and_parse_trusted_https(
    tmp_path: Path,
) -> None:
    assert _config_service(
        tmp_path / "default", None
    ).get_compaction_trusted_catalog_sources() == ()

    service = _config_service(
        tmp_path / "configured",
        [
            {
                "source_id": "release-catalog",
                "url": "https://catalog.example.test/compaction/v1.json",
                "timeout_seconds": 7.5,
                "max_bytes": 4096,
            }
        ],
    )
    (source,) = service.get_compaction_trusted_catalog_sources()
    assert source.model_dump() == {
        "source_id": "release-catalog",
        "url": "https://catalog.example.test/compaction/v1.json",
        "timeout_seconds": 7.5,
        "max_bytes": 4096,
    }


@pytest.mark.parametrize(
    ("sources", "message"),
    [
        (
            [
                {
                    "source_id": " duplicate ",
                    "url": "https://one.example.test/catalog.json",
                },
                {
                    "source_id": "duplicate",
                    "url": "https://two.example.test/catalog.json",
                },
            ],
            "source_id 必须唯一",
        ),
        (
            [
                {
                    "source_id": "insecure",
                    "url": "http://catalog.example.test/catalog.json",
                }
            ],
            "绝对 HTTPS URL",
        ),
        (
            [
                {
                    "source_id": "query",
                    "url": "https://catalog.example.test/catalog.json?workspace=local",
                }
            ],
            "query 和 fragment",
        ),
    ],
)
def test_compaction_catalog_sources_reject_untrusted_configuration(
    tmp_path: Path,
    sources: list[dict[str, object]],
    message: str,
) -> None:
    service = _config_service(tmp_path, sources)
    with pytest.raises(ValueError, match=message):
        service.get_compaction_trusted_catalog_sources()


@pytest.mark.parametrize(
    "path",
    [
        "/runtime/compaction/catalog/trusted_sources",
        "/runtime/compaction/catalog/trusted_sources/release-catalog/url",
    ],
)
def test_compaction_catalog_source_changes_require_workspace_restart(path: str) -> None:
    (decision,) = workspace_config_policy().classify((path,))
    assert decision.policy == "restart_workspace"
    assert decision.activation_scope == "restart_workspace"
    assert not decision.policy_missing
