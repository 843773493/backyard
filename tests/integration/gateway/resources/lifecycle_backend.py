"""SSH 验收的测试组合：只控制原 Thread tracker 的时钟和闲置检查。"""

from dataclasses import replace
from typing import Annotated, Literal

from fastapi import Depends

from app.api.deps import get_workspace_container, verify_local_token
from app.container import AppContainer
from app.domain.itemized.execution_admission import ExecutionAdmission
from app.domain.itemized.mutation_intents import MutationIntentOwner
from app.main import app

clock = 0.
app.state.clock_ports = replace(app.state.clock_ports, residency=lambda: clock)


@app.post("/api/v1/__tests/resource-residency/{action}", include_in_schema=False)
async def control_residency(
    action: Literal["arm", "before-expiry", "expire"], session_id: str, thread_id: str,
    _: Annotated[str, Depends(verify_local_token)],
    container: Annotated[AppContainer, Depends(get_workspace_container)],
) -> dict[str, object]:
    global clock
    tracker = container.thread_residency_tracker
    if action == "arm":
        # 只物化来源 Thread 的闲置代；外部实例仍由真实产品 API / 插件创建。
        lease = await tracker.acquire(
            MutationIntentOwner(session_id, thread_id),
            ExecutionAdmission(session_id, thread_id, "test-exec", "test-job", "test-admission", "internal", None),
            "ssh-lifecycle", lambda *_: object(),
        )
        lease.release()
        return {"unloaded": 0, "clock": clock}
    clock = 1799. if action == "before-expiry" else 1800.
    unloaded = await tracker.sweep()
    return {"unloaded": len(unloaded), "clock": clock, "residency": tracker.snapshot(session_id, thread_id).residency}
