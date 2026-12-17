"""只供历史迁移使用的 v57/v58 封存 JSON 编码。"""

import json
import zlib
from base64 import b64decode, b64encode

from app.domain.itemized.hashing import canonical_json_bytes

_FORMAT = "assembly_content_v3"
_LIST_FIELDS = ("selection", "refs", "contributions", "_definition_frames")


def pack_snapshot_manifest(manifest: dict[str, object]) -> str:
    packed = {key: value for key, value in manifest.items() if key not in _LIST_FIELDS}
    lists = canonical_json_bytes({key: manifest[key] for key in _LIST_FIELDS})
    packed["_storage_format"] = _FORMAT
    packed["_manifest"] = b64encode(zlib.compress(lists, level=1)).decode("ascii")
    return canonical_json_bytes(packed).decode("utf-8")


def read_snapshot_manifest(raw: str) -> dict[str, object]:
    manifest = json.loads(raw)
    if canonical_json_bytes(manifest).decode("utf-8") != raw:
        raise ValueError("source-mismatch: assembly content manifest 非canonical JSON")
    if manifest.pop("_storage_format", None) != _FORMAT:
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    try:
        lists = json.loads(zlib.decompress(b64decode(manifest.pop("_manifest"), validate=True)))
    except (TypeError, ValueError, KeyError, zlib.error) as error:
        raise ValueError("source-mismatch: assembly content manifest 压缩清单损坏") from error
    if (not isinstance(lists, dict) or set(lists) != set(_LIST_FIELDS)
            or any(key in manifest or not isinstance(lists[key], list) for key in _LIST_FIELDS)):
        raise ValueError("source-mismatch: assembly content manifest 清单字段不一致")
    return {**manifest, **lists}
