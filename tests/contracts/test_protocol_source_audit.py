import os
from collections.abc import Iterator
from pathlib import Path

PROJECT_ROOT = Path.cwd()
MAINTAINED_SOURCE_ROOTS = (
    PROJECT_ROOT / "app",
    PROJECT_ROOT / "scripts",
    PROJECT_ROOT / "src" / "clients" / "web" / "src",
    PROJECT_ROOT / "plugins" / "developer-tools",
    PROJECT_ROOT / "src" / "clients" / "shared" / "web-ui" / "attach",
    PROJECT_ROOT / "tests",
)
# fixtures 是二进制测试数据，不参与源码标记审计。
IGNORED_DIRECTORY_NAMES = {"__pycache__", "node_modules", "fixtures"}


def _raise_source_walk_error(error: OSError) -> None:
    raise error


def _source_files() -> Iterator[Path]:
    audit_file = Path(os.path.abspath(__file__))
    for root in MAINTAINED_SOURCE_ROOTS:
        for directory, subdirectories, filenames in os.walk(
            root,
            onerror=_raise_source_walk_error,
        ):
            subdirectories[:] = [
                name for name in subdirectories if name not in IGNORED_DIRECTORY_NAMES
            ]
            for filename in filenames:
                path = Path(directory) / filename
                if path != audit_file:
                    yield path


def test_proto_is_the_only_public_protocol_source() -> None:
    assert (PROJECT_ROOT / "proto" / "backyard" / "common" / "v1").is_dir()
    assert (PROJECT_ROOT / "proto" / "backyard" / "gateway" / "v2").is_dir()
    assert (PROJECT_ROOT / "proto" / "backyard" / "workspace" / "v2").is_dir()
    assert (PROJECT_ROOT / "proto" / "backyard" / "terminal" / "v1").is_dir()
    assert (PROJECT_ROOT / "proto" / "backyard" / "browser" / "v1").is_dir()
    assert (
        PROJECT_ROOT / "proto" / "backyard" / "workspace" / "v2" / "public.proto"
    ).is_file()
    assert (
        PROJECT_ROOT / "proto" / "backyard" / "gateway" / "v2" / "public.proto"
    ).is_file()
    assert (PROJECT_ROOT / "scripts" / "generate_protocol.mjs").is_file()
    assert not (PROJECT_ROOT / "scripts" / "generate_public_types.mjs").exists()


def test_internal_pydantic_models_are_not_named_or_exported_as_public_protocol() -> (
    None
):
    assert (PROJECT_ROOT / "app" / "schemas" / "internal_v2").is_dir()
    assert not (PROJECT_ROOT / "app" / "schemas" / "public_v2").exists()

    forbidden_markers = (
        "public_v2",
        "pydantic2ts",
        "pydantic-to-typescript",
        "generate_public_types",
        "gen:public-types",
    )
    findings = []
    for path in _source_files():
        source_text = path.read_text(encoding="utf-8")
        findings.extend(
            f"{path.relative_to(PROJECT_ROOT)}: {marker}"
            for marker in forbidden_markers
            if marker in source_text
        )
    assert not findings, "维护中的源码仍包含废弃协议来源标记:\n" + "\n".join(findings)


def test_web_types_do_not_retain_the_old_generated_dto_tree() -> None:
    generated_dto_root = (
        PROJECT_ROOT / "src" / "clients" / "web" / "src" / "types" / "gen"
    )
    assert not generated_dto_root.exists()
    assert (
        PROJECT_ROOT
        / "src"
        / "clients"
        / "web"
        / "src"
        / "types"
        / "openapi"
        / "index.json"
    ).is_file()

    backend_types = (
        PROJECT_ROOT / "src" / "clients" / "web" / "src" / "types" / "backend.ts"
    ).read_text(encoding="utf-8")
    protocol_types = (
        PROJECT_ROOT / "src" / "clients" / "web" / "src" / "types" / "protocol.ts"
    ).read_text(encoding="utf-8")
    assert 'from "./protocol"' in backend_types
    assert "@backyard/protocol/json/" in protocol_types
