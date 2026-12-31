"""只读诊断投影。请求目标仅说明模型意图，资源动作只由真实执行产生。"""

from collections.abc import Iterable, Mapping
from itertools import chain

from app.agents.tool_identity import EXTENSION_TOOL_INVOKER_NAME, SKILL_LOAD_NAME
from app.core.tool_activity import json_record, result_record
from app.schemas.internal_v2.tool import ExtensionRequest, ToolDiagnostics


def loaded_skill(name: object, content: object) -> str | None:
    if name != SKILL_LOAD_NAME:
        return None
    if isinstance(content, list):
        content = "".join(
            part if isinstance(part, str) else part["text"]
            for part in content if isinstance(part, str) or isinstance(part, dict)
            and part.get("type") in ("text", "output_text") and isinstance(part.get("text"), str)
        )
    receipt = result_record(content)
    skill = receipt.get("name")
    if (isinstance(skill, str) and skill.strip() and receipt.get("mode") in ("tracked", "snapshot")
            and receipt.get("status") in ("loaded", "already_active", "rebound")
            and receipt.get("append_status") in ("appended", "already_active") and "error" in receipt
            and receipt["error"] is None):
        return skill
    return None


def _records(value: object) -> Iterable[dict]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _function(call: dict) -> dict:
    return call["function"] if isinstance(call.get("function"), dict) else call


def tool_diagnostics(messages: Iterable[Mapping], *, tools: object = None) -> ToolDiagnostics | None:
    entry = EXTENSION_TOOL_INVOKER_NAME
    seen = any(_function(tool).get("name") == entry for tool in _records(tools))
    requests: dict[tuple[str | None, str | None], ExtensionRequest] = {}
    skills: dict[str, None] = {}
    for message in messages:
        if message.get("role") == "tool" or message.get("type") == "tool":
            name = message.get("name")
            seen |= name == entry
            if message.get("status") != "error" and (skill := loaded_skill(name, message.get("content"))):
                skills[skill] = None
            continue
        extra = message.get("additional_kwargs")
        for call in chain(_records(message.get("tool_calls")),
                          _records(extra.get("tool_calls") if isinstance(extra, dict) else None)):
            function = _function(call)
            if function.get("name") != entry:
                continue
            seen = True
            call_id = call.get("tool_call_id") or call.get("id")
            call_id = call_id if isinstance(call_id, str) else None
            args = function.get("args", function.get("arguments"))
            target = json_record(args).get("tool_name")
            target = target.strip() or None if isinstance(target, str) else None
            requests[call_id, target] = ExtensionRequest(call_id=call_id, target=target)
    return ToolDiagnostics(extension_entry=entry if seen else None, requested_targets=list(requests.values()),
                           loaded_skills=list(skills)) if seen or skills else None


def log_tool_diagnostics(request: dict, response: dict) -> ToolDiagnostics | None:
    return tool_diagnostics(chain(_records(request.get("messages")), _records(response.get("result"))),
                            tools=request.get("tools"))
