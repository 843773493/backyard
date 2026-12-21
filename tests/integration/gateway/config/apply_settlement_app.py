"""只注入配置事务故障；Gateway、消费者与 SQLite 仍走产品入口。"""

from __future__ import annotations

import os
import time
from dataclasses import asdict

from fastapi import Depends

import app.gateway.lifespan as gateway_lifespan
from app.gateway.auth import verify_gateway_access
from app.gateway.control.gateway_state import GatewayStateStore
from app.gateway.runtime_proof import GatewayRuntimeConfigConsumers
from app.services.infrastructure.config.apply_settlement import ConfigApplySettlement
from app.services.infrastructure.config.state import new_config_id
from tests.support.e2e_control.gateway_app import app

_scenario = os.environ["BACKYARD_SETTLEMENT_TEST_SCENARIO"]
if _scenario not in {"precommit", "confirmation_loss", "postcommit_cleanup", "turnover"}:
    raise ValueError(f"未知配置结算故障: {_scenario}")


class FaultPromotionStore(GatewayStateStore):
    _awaiting_reconciliation = False
    _replaced = False

    def promote_active_config_snapshot(self, **kwargs):
        if kwargs["config_domain"] != "gateway":
            return super().promote_active_config_snapshot(**kwargs)
        if _scenario == "precommit":
            # 真实 CAS 拒绝触发原消费者的回退，不伪造 active 或回执。
            kwargs["expected_active_revision"] += 1
        if _scenario == "turnover":
            self._awaiting_reconciliation = True
            raise ConnectionError("Gateway promotion 确认前连接中断")
        active = super().promote_active_config_snapshot(**kwargs)
        if _scenario == "confirmation_loss":
            raise ConnectionError("Gateway promotion 已提交但确认丢失")
        return active

    def get_config_apply_journal(self, *, apply_id: str):
        journal = super().get_config_apply_journal(apply_id=apply_id)
        if not self._awaiting_reconciliation or self._replaced:
            return journal
        self._replaced = True
        assert journal is not None and journal.pending_revision is not None
        claim = self.get_config_apply_claim(config_domain="gateway")
        assert claim is not None and claim.apply_id == apply_id
        self.renew_config_apply_claim(
            config_domain="gateway", apply_id=apply_id,
            fencing_token=claim.fencing_token, lease_seconds=0.001,
        )
        # 只使原租约到期，再由原恢复 owner 取得新 claim，不直接改表。
        time.sleep(0.01)
        assert self.recover_expired_config_applies(config_domain="gateway") == (
            journal.candidate_id,
        )
        ConfigApplySettlement.begin(
            self, config_domain="gateway", candidate_id=journal.candidate_id,
            attempt_id=new_config_id("attempt"), apply_id=new_config_id("apply"),
            owner="gateway-config-recovery-test",
            base_active_revision=journal.base_active_revision,
            target_generation=claim.target_generation,
            pending_revision=journal.pending_revision,
            source_baseline=journal.source_baseline,
            active_baseline=journal.active_baseline,
            expected_candidate_state="recovery_required",
            registry_revision=journal.registry_revision,
        )
        raise OSError("Gateway 对账期间应用权已换代")


_original_apply = GatewayRuntimeConfigConsumers.apply


async def _apply_with_cleanup_failure(*args, **kwargs):
    result = await _original_apply(*args, **kwargs)
    if _scenario == "postcommit_cleanup":
        from dataclasses import replace

        stage = result.stages[0]
        original_finalize = stage.finalize

        async def finalize() -> None:
            if original_finalize is not None:
                await original_finalize()
            raise OSError("Gateway 已提交后消费者退役失败")

        result.stages = (replace(stage, finalize=finalize), *result.stages[1:])
    return result


gateway_lifespan.GatewayStateStore = FaultPromotionStore
GatewayRuntimeConfigConsumers.apply = _apply_with_cleanup_failure


@app.get("/__test__/config-runtime", dependencies=[Depends(verify_gateway_access)])
async def config_runtime():
    """只读观察实际消费者及配置快照，不替换产品状态。"""
    service = app.state.gateway_config_reload
    return {
        "pid": os.getpid(),
        "owner_revision": service.config.revision,
        "runtime_revision": app.state.gateway_config.revision,
        "health": asdict(app.state.session_catalog_search_service.runtime_health_proof(
            generation=service.config.revision,
        )),
    }
