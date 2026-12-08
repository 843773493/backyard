"""调试与 MCP 场景共享的模型工具调用回放。"""

from __future__ import annotations

import json
from collections.abc import Mapping


def _tool_call(
    *,
    call_index: int,
    name: str,
    arguments: Mapping[str, object],
) -> dict[str, object]:
    return {
        "id": f"debug-e2e-call-{call_index}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(arguments, ensure_ascii=False, separators=(",", ":")),
        },
    }
