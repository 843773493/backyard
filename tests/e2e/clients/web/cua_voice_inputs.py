"""只在本次测试的 Backend 内核对 Cua 观察。原模型请求、画面与封存内容保持不变。"""

import json
import os
import re
import subprocess
from pathlib import Path

from app.testing.model_stream.assets import StreamFrame
from app.testing.model_stream.context import ModelCallIdentity
from app.testing.model_stream.errors import ModelStreamMatchError
from app.testing.model_stream.references import ToolReference
from tests.support.voice_exchange import VoiceCall


def desktop_response(identity: ModelCallIdentity, frames: tuple[StreamFrame, ...], *, call: VoiceCall) -> None:
    """仅接受当次串行工具流的唯一末条公开回复，不改写帧或替模型补全正文。"""
    choices = [choice for frame in frames if frame.kind == "data" for choice in frame.payload["choices"]]
    finishes = [choice["finish_reason"] for choice in choices if choice.get("finish_reason")]
    if (call.model_reply or any(choice["index"] != 0 or choice["delta"].get("refusal") for choice in choices)
            or not choices or not choices[-1].get("finish_reason")):
        raise ModelStreamMatchError("桌面回复缺少唯一的终止结果")
    text = "".join(choice["delta"].get("content") or "" for choice in choices)
    tools = any(choice["delta"].get("tool_calls") for choice in choices)
    if tools and finishes == ["tool_calls"] and not text:
        return
    marker = call.answer
    if (tools or finishes != ["stop"] or text not in (marker, f'The two new words are "{marker}".')
            or not re.fullmatch(r"[a-z]+ [a-z]+", marker)):
        raise ModelStreamMatchError("桌面公开结果不符合本次合成短语和已核实的说明格式")
    call.model_reply = (identity, text)


def _desktop_state(window: int, foreground: int) -> str:
    focus = subprocess.check_output(["xdotool", "getactivewindow"], text=True, timeout=3)
    return focus + subprocess.check_output([
        "xdotool", "getwindowpid", str(foreground),
        "getwindowname", str(foreground), "getwindowpid", str(window), "getwindowname", str(window),
        "getwindowgeometry", "--shell", str(window),
    ], text=True, timeout=3)


def desktop_target(title: str, window: dict) -> dict:
    foreground = int(subprocess.check_output(["xdotool", "getactivewindow"], text=True, timeout=3))
    state = _desktop_state(window["window_id"], foreground)
    focus, pid, name, target_pid, target_name, *_ = state.splitlines()
    if (int(focus) != foreground or not name.startswith("Foreground-")
            or int(target_pid) != window["pid"] or target_name != title):
        raise ModelStreamMatchError("隔离窗口与测试应用不符")
    return {"title": title, "window": window, "foreground": foreground, "pid": int(pid), "name": name,
            "state": state, "display": os.environ["DISPLAY"], "auth": os.environ["XAUTHORITY"]}


def normalize_search(message: dict, committed: str) -> None:
    """只映射同一工具提交的本轮激活身份。目录、策略、完整 schema 和调用目标仍参与摘要。"""
    if message["content"] != committed:
        raise ModelStreamMatchError("发现结果与本次原 Thread 提交不一致")
    catalog = json.loads(committed)
    for tool in catalog["results"]:
        if (tool.get("server_id") != "desktop" or tool.get("origin") != "mcp" or tool.get("status") != "available"
                or tool.get("readiness") != "ready" or tool.get("execution_ready") is not True
                or tool["catalog_revision"] != catalog["catalog_revision"]):
            raise ModelStreamMatchError("发现结果不是本次已就绪的桌面服务")
        provenance = tool["provenance"]
        if (not re.fullmatch(r"activation-[0-9a-f]{64}", provenance["activation_snapshot_id"])
                or not re.fullmatch(r"sha256:jcs:v1:[0-9a-f]{64}", provenance["revision"])):
            raise ModelStreamMatchError("工具发现缺少可验证的激活及资源身份")
        provenance.update(activation_snapshot_id="<activation>", revision="<definition>")
    message["content"] = json.dumps(catalog, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def desktop_inputs(body: dict, identity, *, target: dict, searches: dict) -> tuple[ToolReference, ...]:
    if body.get("parallel_tool_calls") is not False:
        raise ModelStreamMatchError("桌面测试必须在实际请求中关闭并行工具调用")
    window = target["window"]
    if (os.getenv("DISPLAY") != target["display"] or os.getenv("XAUTHORITY") != target["auth"]
            or not Path(target["auth"]).is_file()
            or _desktop_state(window["window_id"], target["foreground"]) != target["state"]):
        raise ModelStreamMatchError("隔离显示、焦点、目标窗口或位置已变化")
    for message in body["messages"]:
        if message.get("role") == "tool" and message.get("name") == "search_tools":
            key = (identity.session_id, identity.thread_id, message["tool_call_id"])
            if key not in searches:
                raise ModelStreamMatchError("缺少本次原 Thread 的发现回执")
            normalize_search(message, searches[key])
    return _observations(body["messages"], target)


def _token(tree: str, snapshot: str, role: str) -> str:
    indices = re.findall(r"\[(\d+)\] " + re.escape(role), tree)
    if len(indices) != 1:
        raise ModelStreamMatchError("当前控件不唯一")
    tokens = re.findall(r"\b" + snapshot + ":" + indices[0] + r"\b", tree)
    if len(tokens) != 1:
        raise ModelStreamMatchError("当前观察没有唯一的完整控件令牌")
    return tokens[0]


def _observations(messages: list[dict], target: dict) -> tuple[ToolReference, ...]:
    window, title = target["window"], target["title"]
    address = 'window_id={window_id} pid={pid}'.format(**window)
    other = f'window_id={target["foreground"]} pid={target["pid"]} "{target["name"]}"'
    source = None
    current = {}
    snapshots = {}
    pending_input = None
    for message in messages:
        for call in message.get("tool_calls", []):
            function = call["function"]
            if function["name"] != "invoke_extension_tool":
                continue
            arguments = json.loads(function["arguments"])
            # 实际模型可能把扩展参数直接放在外层。保留原错误调用及其回执，禁止替模型补齐结构。
            if (not isinstance(arguments, dict) or not isinstance(arguments.get("tool_name"), str)
                    or not isinstance(arguments.get("arguments"), dict)):
                continue
            args = arguments["arguments"]
            if (arguments["tool_name"] == "mcp__desktop__set_value" and args.get("value") == "lemon"
                    and "element_token" in current and args.keys() >= current.keys()):
                pending_input = call["id"]
            for key in ("pid", "window_id", "element_token", "ui_tree_revision"):
                if key in args:
                    if args[key] != current.get(key):
                        raise ModelStreamMatchError("历史动作未引用当时唯一有效的观察")
                    args[key] = {"observation": source, "key": key}
            function["arguments"] = arguments

        if message.get("role") != "tool" or message.get("name") != "invoke_extension_tool":
            continue
        content = message["content"]
        # 参数错误可能是纯文本。保留它参与请求摘要，不能把它当成一次观察。
        parts = [{"text": content}] if isinstance(content, str) else content
        first = parts[0]["text"]
        if first.startswith("Found "):
            if first.count(address + f' "{title}"') != 1 or first.count('"Cua-') != 1:
                raise ModelStreamMatchError("窗口清单未唯一命中本次应用")
            parts[0]["text"] = first.replace(address + f' "{title}"', "<target>").replace(other, "<foreground>")
            current = window
        elif first.startswith("window_id="):
            if not first.startswith(address + " ") or first.count(f'frame = "{title}"') != 1:
                raise ModelStreamMatchError("观察不属于本次应用")
            snapshot, = re.findall(r"snapshot_id=(s[0-9a-f]+)\b", first)
            revision, = re.findall(r"ui_tree_revision=(\d+)\b", first)
            if snapshot in snapshots:
                raise ModelStreamMatchError("重复的桌面快照")
            snapshots[snapshot] = f"<snapshot-{len(snapshots)}>"
            tree = "\n".join(part["text"] for part in parts)
            role = 'push button "Submit"' if 'text "Message" value="lemon"' in first else 'text "Message"'
            token = _token(tree, snapshot, role)
            parts[0]["text"] = re.sub(r"\bwalk_ms=\d+\b", "walk_ms=<time>", first, count=1).replace(
                address, "<target>", 1).replace(f'frame = "{title}"', "frame = <target>", 1).replace(
                f"ui_tree_revision={revision}", "ui_tree_revision=<revision>", 1)
            def bind_snapshot(match: re.Match[str]) -> str:
                if match[0] not in snapshots:
                    raise ModelStreamMatchError("窗口结果引用了本次执行未观察的快照")
                return snapshots[match[0]]

            for part in parts:
                part["text"] = re.sub(r"\bs[0-9a-f]{8,}\b", bind_snapshot, part["text"])
            current = {**window, "element_token": token, "ui_tree_revision": int(revision)}
        elif (pending_input is not None and message["tool_call_id"] == pending_input
              and any(part["text"] == "effect: confirmed" for part in parts)):
            # 后台设置值并核实回读不会创建新快照。按钮必须在同一份真实观察里唯一存在。
            current = {**current, "element_token": _token(tree, snapshot, 'push button "Submit"')}
        else:
            if first.startswith("Clicked element "):
                parts[0]["text"] = first.replace(f'(pid {window["pid"]})', "(pid <target>)")
            # 本次仍由 X11 独立核实同一窗口，允许继续读取。控件只能来自下一份真实快照。
            current = window if source else {}
        pending_input = None
        if isinstance(content, str):
            message["content"] = parts[0]["text"]
        if first.startswith(("Found ", "window_id=")):
            source = message["tool_call_id"]
    return tuple(ToolReference(source, key, "invoke_extension_tool", ("arguments", key), value, optional=True)
                 for key, value in current.items())
