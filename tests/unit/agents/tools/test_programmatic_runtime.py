from __future__ import annotations

import asyncio

import pytest

from app.agents.tools.programmatic_runtime import (
    ProgramError,
    ProgramLimitError,
    execute_program,
)


@pytest.mark.asyncio
async def test_execute_program_interprets_control_flow_and_dispatches_call_and_parallel() -> None:
    batches: list[list[tuple[str, dict]]] = []

    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        batches.append(requests)
        return [{"value": arguments.get("value", name)} for name, arguments in requests]

    result = await execute_program(
        'first = call("lookup", {"value": 3})\n'
        'items = [first["value"], 4, 5]\n'
        'selected = []\n'
        'for item in items:\n'
        '    if item > 3:\n'
        '        selected = selected + [item]\n'
        'results = parallel([("read", {"value": selected[0]}), '
        '("read", {"value": selected[1]})])\n'
        'return {"first": first, "results": results}',
        dispatch=dispatch,
    )

    assert result == {
        "first": {"value": 3},
        "results": [{"value": 4}, {"value": 5}],
    }
    assert batches == [
        [("lookup", {"value": 3})],
        [("read", {"value": 4}), ("read", {"value": 5})],
    ]


@pytest.mark.asyncio
async def test_program_dispatch_error_is_not_hidden() -> None:
    async def dispatch(_: list[tuple[str, dict]]) -> list[dict]:
        raise RuntimeError("target revoked")

    with pytest.raises(RuntimeError, match="target revoked"):
        await execute_program('call("read", {})', dispatch=dispatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    "result = obj.attribute", "result = {**other}", "items[0] = 1", "for obj[0] in []: pass", "data = b'raw'",
])
async def test_preflight_rejects_later_forbidden_syntax_before_any_dispatch(invalid: str) -> None:
    seen: list[list[tuple[str, dict]]] = []

    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        seen.append(requests)
        return [{} for _ in requests]

    code = 'call("write", {"value": 1})\n' + invalid
    with pytest.raises(ProgramError):
        await execute_program(code, dispatch=dispatch)
    assert seen == []


@pytest.mark.asyncio
async def test_program_evaluates_each_dict_entry_in_order_and_slices_results() -> None:
    seen: list[str] = []

    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        name, _ = requests[0]
        seen.append(name)
        return [{"value": name}]

    result = await execute_program(
        'data = {call("k1", {})["value"]: call("v1", {})["value"], '
        'call("k2", {})["value"]: call("v2", {})["value"]}\n'
        'return [data["k1"][::-1], [1, 2, 3][1:], data["k2"]]',
        dispatch=dispatch,
    )
    assert seen == ["k1", "v1", "k2", "v2"]
    assert result == ["1v", [2, 3], "v2"]


@pytest.mark.asyncio
async def test_return_without_value_stops_nested_control_flow() -> None:
    async def dispatch(_: list[tuple[str, dict]]) -> list[dict]:
        return []

    result = await execute_program(
        "for item in [1, 2]:\n    return\nreturn {\"after\": True}",
        dispatch=dispatch,
    )
    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        'import os',
        'x = ().__class__',
        'call("run_code", {"code": "call(\\"run_code\\", {})"})',
        'x = [1][4]',
        'x = [1][::0]',
        'x = {"a": 1}[:]',
        'x = 2 ** 4096',
        'x = "%s" % "value"',
    ],
)
async def test_program_rejects_unsafe_or_invalid_operations(code: str) -> None:
    seen: list[tuple[str, dict]] = []

    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        seen.extend(requests)
        return [{} for _ in requests]

    with pytest.raises(ProgramError):
        await execute_program(code, dispatch=dispatch)
    assert seen == []


@pytest.mark.asyncio
async def test_program_bounds_steps_calls_parallel_and_intermediate_values() -> None:
    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        return [{} for _ in requests]

    for code in (
        "while True:\n    pass",
        'parallel([' + ','.join('(\"read\", {})' for _ in range(101)) + '])',
        'x = "a" * 300000',
        'call("read", {})\n' * 101,
    ):
        with pytest.raises(ProgramLimitError):
            await execute_program(code, dispatch=dispatch)


@pytest.mark.asyncio
async def test_parallel_batch_over_ten_is_forwarded_once_to_owner() -> None:
    batches: list[list[tuple[str, dict]]] = []

    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        batches.append(requests)
        return [{"index": arguments["index"]} for _, arguments in requests]

    batch = ",".join(f'("read", {{"index": {index}}})' for index in range(12))
    result = await execute_program(f"return parallel([{batch}])", dispatch=dispatch)

    assert [item["index"] for item in result] == list(range(12))
    assert len(batches) == 1
    assert len(batches[0]) == 12


@pytest.mark.asyncio
async def test_program_rejects_deep_data_and_repeated_reference_expansion() -> None:
    async def dispatch(_: list[tuple[str, dict]]) -> list[dict]:
        return []

    deeply_nested = "return " + "[" * 70 + "0" + "]" * 70
    repeated_reference = 'x = "a" * 30000\ny = [x] * 10000\nreturn y'
    for code in (deeply_nested, repeated_reference):
        with pytest.raises(ProgramLimitError):
            await execute_program(code, dispatch=dispatch)


@pytest.mark.asyncio
async def test_program_limits_aggregate_live_variables_and_dispatch_results() -> None:
    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        return [{"payload": "x" * 30_000} for _ in requests]

    with pytest.raises(ProgramLimitError):
        await execute_program(
            'left = "a" * 30000\nright = "b" * 30000',
            dispatch=dispatch,
        )
    with pytest.raises(ProgramLimitError):
        await execute_program(
            'result = parallel([("read", {}), ("read", {}), ("read", {}), '
            '("read", {}), ("read", {}), ("read", {}), ("read", {}), '
            '("read", {}), ("read", {})])',
            dispatch=dispatch,
        )


@pytest.mark.asyncio
async def test_program_keeps_hand_sse_style_data_flow_supported() -> None:
    async def dispatch(requests: list[tuple[str, dict]]) -> list[dict]:
        name, arguments = requests[0]
        return [{"id": f"{name}-id", "revision": arguments.get("revision", 1)}]

    result = await execute_program(
        'target = call("settings_targets", {})\n'
        'draft = call("settings_stage", {"target_id": target["id"], "revision": target["revision"]})\n'
        'preview = call("settings_preview", {"draft_id": draft["id"]})\n'
        'if preview["revision"] == target["revision"]:\n'
        '    receipt = call("settings_commit", {"preview_id": preview["id"]})\n'
        'return {"receipt": receipt, "target": target}',
        dispatch=dispatch,
    )
    assert result["receipt"]["id"] == "settings_commit-id"


@pytest.mark.asyncio
async def test_long_cpu_loop_yields_for_cancellation() -> None:
    async def dispatch(_: list[tuple[str, dict]]) -> list[dict]:
        return []

    task = asyncio.create_task(execute_program("while True:\n    pass", dispatch=dispatch))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_program_cancellation_propagates_from_dispatch() -> None:
    async def dispatch(_: list[tuple[str, dict]]) -> list[dict]:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await execute_program('call("read", {})', dispatch=dispatch)
