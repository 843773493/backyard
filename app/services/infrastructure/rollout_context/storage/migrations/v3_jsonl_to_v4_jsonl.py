"""保留旧正文和定位，只转换已确认兼容的 Item envelope 版本。"""

import json
import os
from pathlib import Path

from app.domain.itemized.hashing import canonical_json_bytes
from app.services.infrastructure.rollout_context.storage.migrations.v4_jsonl_to_v5_jsonl import (
    convert_v4_envelope,
)


def convert_canonical_v3(source: Path, destination: Path) -> None:
    with source.open("rb") as original, destination.open("xb") as candidate:
        for line_number, line in enumerate(original, start=1):
            item = json.loads(line)
            if not isinstance(item, dict) or item.get("format_version") != 3 or line != canonical_json_bytes(item) + b"\n":
                raise ValueError(f"rollout 不符合原 v3 canonical 编码: {source}, line={line_number}")
            item["format_version"] = 4
            convert_v4_envelope(item.copy())
            encoded = canonical_json_bytes(item) + b"\n"
            if len(encoded) != len(line):
                raise ValueError(f"转换改变了已提交 Item 的定位: {source}")
            candidate.write(encoded)
        candidate.flush()
        os.fsync(candidate.fileno())
