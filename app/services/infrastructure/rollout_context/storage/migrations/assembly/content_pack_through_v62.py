"""封存清单 v4 的冻结编解码，仅供旧 SQLite 迁移。"""

import json
import lzma
from base64 import b64decode, b64encode

from app.domain.itemized.hashing import canonical_json_bytes

_FORMAT = "assembly_content_v4"
_SQL_FIELDS = ("selection_policy", "active_view_id")
_LIST_FIELDS = ("selection", "refs", "contributions", "_definition_frames")


def pack_snapshot_manifest(manifest: dict[str, object]) -> str:
    packed = {key: manifest[key] for key in _SQL_FIELDS}
    if "_replay" in manifest:
        packed["_replay"] = manifest["_replay"]
    compact = {key: value for key, value in manifest.items() if key not in packed}
    packed["_storage_format"] = _FORMAT
    packed["_manifest"] = b64encode(lzma.compress(canonical_json_bytes(compact), preset=1)).decode("ascii")
    return canonical_json_bytes(packed).decode("utf-8")


def read_snapshot_manifest(raw: str) -> dict[str, object]:
    packed = json.loads(raw)
    if canonical_json_bytes(packed).decode("utf-8") != raw:
        raise ValueError("source-mismatch: assembly content manifest 非canonical JSON")
    if packed.pop("_storage_format", None) != _FORMAT:
        raise ValueError("source-mismatch: assembly content manifest 格式不受支持")
    try:
        compact = json.loads(lzma.decompress(b64decode(packed.pop("_manifest"), validate=True)))
    except (TypeError, ValueError, KeyError, lzma.LZMAError) as error:
        raise ValueError("source-mismatch: assembly content manifest 压缩清单损坏") from error
    if (not isinstance(compact, dict) or set(packed) - {"_replay"} != set(_SQL_FIELDS)
            or {"_replay", *_SQL_FIELDS} & compact.keys()
            or any(not isinstance(compact.get(key), list) for key in _LIST_FIELDS)):
        raise ValueError("source-mismatch: assembly content manifest 清单字段不一致")
    return {**compact, **packed}


def encode_replay(manifest: dict[str, object]) -> dict[str, object]:
    if "_replay" in manifest:
        return {**manifest, "_replay": b64encode(manifest["_replay"]).decode("ascii")}
    return manifest


def decode_replay(manifest: dict[str, object]) -> dict[str, object]:
    if "_replay" in manifest:
        return {**manifest, "_replay": b64decode(manifest["_replay"], validate=True)}
    return manifest
