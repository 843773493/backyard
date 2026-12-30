from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.gateway.plugin_installation import (
    PluginInventoryResultDTO,
    PluginShareSelection,
)
from app.services.infrastructure.config.assisted_plugins import (
    PluginAction,
    verify_plugin_install_source,
)

GATEWAY_ID = "gateway_" + "a" * 32
IDENTITY = "proof/1.0.0/probe"


def _manifest(package_id: str = "proof", version: str = "1.0.0", plugin_id: str = "probe") -> dict:
    return {
        "manifest_version": 1,
        "package_id": package_id,
        "version": version,
        "name": "Proof",
        "plugins": [{
            "id": plugin_id,
            "name": "Probe",
            "instance_scope": "workspace",
            "requires": [{"extension_point": "skills", "version": 1}],
            "contributes": {"skills": [{"id": "probe-docs", "path": "docs/probe"}]},
        }],
    }


def _zip(path: Path, manifest: dict | None = None) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("plugin.jsonc", json.dumps(manifest or _manifest()))
        archive.writestr("docs/probe/SKILL.md", "---\nname: probe-docs\ndescription: Probe guide\n---\n")


def _inventory(gateway_id: str = GATEWAY_ID, runtime_catalog: object | None = None) -> SimpleNamespace:
    return PluginInventoryResultDTO.model_construct(
        gateway_id=gateway_id, runtime_catalog=runtime_catalog or SimpleNamespace(items=[]), packages=[], sources=None,
    )


@pytest.mark.asyncio
async def test_local_zip_source_is_validated_and_digest_is_frozen(tmp_path: Path) -> None:
    archive = tmp_path / "plugin.zip"
    _zip(archive)
    action = PluginAction(action="install", identity=IDENTITY, path=str(archive))

    result = await verify_plugin_install_source(action, GATEWAY_ID, _inventory())

    assert result.expected_digest is not None
    assert result.expected_digest.startswith("sha256:")
    assert result.path == str(archive)


@pytest.mark.asyncio
async def test_local_source_must_match_selected_plugin_identity(tmp_path: Path) -> None:
    archive = tmp_path / "plugin.zip"
    _zip(archive, _manifest(package_id="other"))
    action = PluginAction(action="install", identity=IDENTITY, path=str(archive))

    with pytest.raises(ValueError, match="identity 不匹配"):
        await verify_plugin_install_source(action, GATEWAY_ID, _inventory())


@pytest.mark.asyncio
async def test_remote_target_cannot_use_this_gateway_local_path(tmp_path: Path) -> None:
    archive = tmp_path / "plugin.zip"
    _zip(archive)
    action = PluginAction(action="install", identity=IDENTITY, gateway_id="remote-gateway", path=str(archive))

    with pytest.raises(ValueError, match="远端插件安装"):
        await verify_plugin_install_source(action, GATEWAY_ID, _inventory("remote-gateway"))


@pytest.mark.asyncio
async def test_runtime_artifact_must_match_inventory_and_identity() -> None:
    artifact = SimpleNamespace(digest="sha256:" + "b" * 64, manifest=SimpleNamespace(
        package_id="proof", version="1.0.0", plugins=[SimpleNamespace(id="probe")],
    ))
    inventory = _inventory(runtime_catalog=SimpleNamespace(items=[artifact]))
    action = PluginAction(action="install", identity=IDENTITY, runtime_digest=artifact.digest)

    result = await verify_plugin_install_source(action, GATEWAY_ID, inventory)

    assert result is action


@pytest.mark.asyncio
async def test_shared_source_must_match_identity_and_use_another_gateway() -> None:
    selection = PluginShareSelection(gateway_id="source-gateway", gateway_connection_id="source-connection",
        item={"package_id": "proof", "package_version": "1.0.0", "digest": "sha256:" + "c" * 64,
              })
    action = PluginAction(action="install", identity=IDENTITY, shared=selection)

    assert await verify_plugin_install_source(action, GATEWAY_ID, _inventory()) is action

    mismatch = action.model_copy(update={"shared": selection.model_copy(update={
        "item": selection.item.model_copy(update={"plugin_id": "other", "template_id": "other-template"}),
    })})
    with pytest.raises(ValueError, match="identity 不匹配"):
        await verify_plugin_install_source(mismatch, GATEWAY_ID, _inventory())


@pytest.mark.asyncio
async def test_remote_runtime_artifact_is_checked_against_target_inventory() -> None:
    target_gateway = "remote-gateway"
    digest = "sha256:" + "d" * 64
    artifact = SimpleNamespace(digest=digest, manifest=SimpleNamespace(
        package_id="proof", version="1.0.0", plugins=[SimpleNamespace(id="probe")],
    ))
    inventory = _inventory(target_gateway, SimpleNamespace(items=[artifact]))
    action = PluginAction(action="install", identity=IDENTITY, gateway_id=target_gateway,
        gateway_connection_id="connection", runtime_digest=digest)

    assert await verify_plugin_install_source(action, GATEWAY_ID, inventory) is action
