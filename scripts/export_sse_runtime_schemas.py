from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.protocol.openapi import SSE_JSON_DESCRIPTORS, _runtime_service_projection
from app.protocol.schema import assert_public_schema, descriptor_pool_from_set
from app.schemas.internal_v2.sse import SSE_EVENT_MODELS


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 SSE 校验 schema，并由 proto 核对同形公开结构")
    parser.add_argument("--output-root", type=Path, default=Path.cwd())
    parser.add_argument("--descriptor-set", type=Path)
    args = parser.parse_args()
    project_root = Path.cwd()
    if not (project_root / "pyproject.toml").is_file():
        raise RuntimeError(f"必须从项目根目录运行: cwd={project_root}")
    pool = descriptor_pool_from_set(args.descriptor_set.read_bytes()) if args.descriptor_set else None
    schemas: dict[str, object] = {}
    checked: set[str] = set()
    for model in SSE_EVENT_MODELS.values():
        schema = model.model_json_schema(mode="serialization")
        definitions = schema.get("$defs", {})
        for name, shape in [(model.__name__, schema), *definitions.items()]:
            descriptor = SSE_JSON_DESCRIPTORS.get(name)
            if descriptor is None:
                continue
            if pool is not None:
                descriptor = pool.FindMessageTypeByName(descriptor.full_name)
            assert_public_schema({**shape, "$defs": definitions}, descriptor,
                                message_adapter=_runtime_service_projection)
            checked.add(name)
            if name == model.__name__:
                schema["x-protobuf-message"] = descriptor.full_name
        schema["$id"] = f"urn:backyard:sse:{model.__name__}"
        schemas[model.__name__] = schema
    missing = sorted(set(SSE_JSON_DESCRIPTORS) - checked)
    if missing:
        raise ValueError(f"公开 SSE 结构未被导出或校验: {missing}")
    payload = {"generated": True, "schemas": schemas}
    target = (
        args.output_root
        / "src"
        / "clients"
        / "web"
        / "src"
        / "types"
        / "protocol_generated"
        / "sse_runtime_schemas.json"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )


if __name__ == "__main__":
    main()
