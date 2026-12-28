"""在续跑的写入事务前、中、后或 HTTP 发出前暂停，保留真实登记与提交。"""

import asyncio

# isort: off
from tests.support.e2e_control.communication_backend_app import app

from app.agents.model_call_execution import ModelCallExecution
from app.agents.sealed_assembly_dispatch import read_sealed_assembly_dispatch
from app.core.phase_observer import observe_phase, observe_phase_sync
from app.domain.itemized.assembly_snapshot import ContextAssemblySnapshot
from app.domain.itemized.hashing import sha256_jcs
from app.services.infrastructure.rollout_context.assembly.manifest import ContextAssemblyManifestMixin
from app.services.infrastructure.rollout_context.checkpoint.write_queue import ExecutionWrites
from tests.support.model_stream.live_requests import provider_inputs
# isort: on

__all__ = ["app"]
_submit = ExecutionWrites.submit
_dispatch = ModelCallExecution._dispatch_scope
_wait = ExecutionWrites.wait_provider_dispatch
_validate = ContextAssemblyManifestMixin._validate_context_assembly_manifest
_queued = set()


def _observe_manifest(self, connection, snapshot, **kwargs):
    _validate(self, connection, snapshot, **kwargs)
    if kwargs.get("frozen") is not None and snapshot.assembly_id in _queued:
        assert connection.in_transaction
        observe_phase_sync(snapshot.session_id, "test.seal.before_commit", details={
            "call": snapshot.model_call_id, "assembly": snapshot.assembly_id,
        })


async def _observe_wait(self):
    if self._committed < self._dispatch_floor:
        # 等原等待协程交回事件循环再通知测试，不能用测试屏障替代派发门。
        def waiting():
            dispatch = read_sealed_assembly_dispatch(invocation_purpose="agent")
            assert dispatch is not None
            observe_phase_sync(dispatch.callback_model_call_id, "test.dispatch.waiting", details={
                "committed": self._committed, "floor": self._dispatch_floor,
                "last": self._last_group_end, "position": self.position,
            })

        asyncio.get_running_loop().call_soon(waiting)
    await _wait(self)
    dispatch = read_sealed_assembly_dispatch(invocation_purpose="agent")
    if dispatch is not None and dispatch.reference.assembly_id in _queued:
        await observe_phase(self.owner[0], "test.dispatch.before_send", details={
            "call": dispatch.callback_model_call_id, "assembly": dispatch.reference.assembly_id,
        })


async def _observe_submit(self, operation, *, retained, **kwargs):
    if isinstance(retained, tuple) and retained and isinstance(retained[0], ContextAssemblySnapshot):
        snapshot = retained[0]
        _queued.add(snapshot.assembly_id)
        details = {"call": snapshot.model_call_id, "assembly": snapshot.assembly_id}

        def delayed(**write_options):
            observe_phase_sync(snapshot.session_id, "test.seal.before_transaction", details=details)
            result = operation(**write_options)
            observe_phase_sync(snapshot.session_id, "test.seal.after_commit", details=details)
            return result

        return await _submit(self, delayed, retained=retained, **kwargs)
    position = await _submit(self, operation, retained=retained, **kwargs)
    if isinstance(retained, dict) and retained.get("dispatch_state") == "dispatched":
        await observe_phase(retained["model_call_id"], "test.registration.accepted", details={
            "assembly": retained["assembly_id"], "position": position,
        })
    return position


def _observe_dispatch(self, prepared):
    observe_phase_sync(prepared["callback_model_call_id"], "test.frozen.inputs", details={
        "assembly": prepared["snapshot"].assembly_id,
        "digest": sha256_jcs(provider_inputs(prepared["wire_request"])),
    })
    return _dispatch(self, prepared)


ExecutionWrites.submit = _observe_submit
ContextAssemblyManifestMixin._validate_context_assembly_manifest = _observe_manifest
ExecutionWrites.wait_provider_dispatch = _observe_wait
ModelCallExecution._dispatch_scope = _observe_dispatch
