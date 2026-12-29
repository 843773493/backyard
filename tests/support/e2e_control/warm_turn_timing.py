"""普通新 Turn 的实际请求核对和计时。"""

import json
import math

LIMITS = {"ackMs": {95: (150, 100)}, "receivedMs": {50: (300, 200), 95: (500, 300), 100: (1000, 600)}}


def summarize(samples, *, count=40):
    assert len(samples) == count
    result = {}
    for key, thresholds in LIMITS.items():
        values = sorted(row[key] for row in samples)
        assert all(math.isfinite(v) and v > 0 for v in values)
        result[key] = {f"p{rank}": values[math.ceil(rank * count / 100) - 1] for rank in (50, 95, 100)}
        for rank, limits in thresholds.items():
            for label, limit in zip(("first", "long"), limits, strict=True):
                result[key][f"{label}ExcessP{rank}"] = max(0, result[key][f"p{rank}"] - limit)
                result[key][f"{label}Over{limit}"] = sum(v > limit for v in values)
    return result


def verify_samples(replay, evidence, history, catalog, offset, *, seed_prompt, count=40):
    samples = evidence["samples"]
    rows = ([evidence["first"]] if "first" in evidence else []) + samples
    calls = [call for entry in evidence["cases"] for call in entry["calls"]] + [row["call"] for row in rows]
    received = [e for e in replay.control.events if e["phase"] == "model.request_received"]
    assert [e["operation_id"] for e in received] == calls
    for field in ("requestId", "operation", "job", "turn", "call", "execution"):
        assert len({row[field] for row in rows}) == len(rows)
    target = {key: evidence["target"][key] for key in ("session_id", "thread_id")}
    evidence["arrivals"] = [[event["operation_id"], event["at"], event["details"]["requestBytes"]] for event in received]
    for row, event in zip(rows, received[-len(rows):], strict=True):
        record = json.loads((replay.artifacts / (row["call"] + ".json")).read_text())
        assert record["identity"] == {**target, "model_call_id": row["call"]}
        body = record["request"]
        assert body["model"] == "browser-chat-tool-loop-stub" and body["stream"]
        if not catalog:
            catalog.extend(body["tools"])
        assert body["tools"] == catalog and catalog
        messages = body["messages"]
        history.append({"role": "user", "content": row["prompt"]})
        selected = [m for m in messages if m["role"] in ("tool", "assistant") or
                    (m["role"] == "user" and (m["content"] == seed_prompt or str(m["content"]).startswith("本轮序号")))]
        assert selected == history and messages[-1] == history[-1]
        history.append({"role": "assistant", "content": [{"type": "text", "text": row["reply"]}]})
        row.update(received=event["at"], requestBytes=event["details"]["requestBytes"], messageCount=len(messages),
                   ackMs=row["ack"] - row["click"], receivedMs=(event["at"] + offset) * 1000 - row["click"])
        assert row["requestBytes"] > 0
    return summarize(samples, count=count)
