## Context

Gateway 的 `reload_lifecycle.py` 调用 `GatewayRuntimeConsumerTransaction` 准备、应用和回退消费者。Workspace 的 `config_reload.py` 使用候选 shadow scope 发布。两条链均已有 `ConfigApplyClaimRecord`、应用 journal、候选和域内持久回执，应用权的续期、释放和若干失败分类仍由调用方手写。

## Goals / Non-Goals

统一两域共有的应用权生命周期与权威提交结算。Gateway 接管、Workspace 候选发布、领域校验、原数据库与生效策略仍由各自 owner 维护。现有配置 API、持久格式和事件合同继续适用。

## Decisions

### 将应用权交给同一配置事务入口

在现有配置基础设施中用原 store 操作组装 claim 生命周期，收敛申请、续租、校验当前 fencing token、停止续租和匹配释放。使用当前域、候选身份、attempt、apply ID 与版本基线。调用方提供实际候选准备、发布、补偿、退役及诊断操作。将热应用、原受控重启和恢复路径中适用的共有步骤迁入同一入口，保留各自 owner 对候选可接管性的判定。

续租失败或 fencing token 已失效时，旧持有者不能继续权威提交或发布。按既有规则向当前 owner 交接未结事项，旧持有者只能释放自己仍拥有的资源。重试既有提交前先按逻辑身份查原回执。只有原规则允许继续应用时才开启实际新 attempt。

### 按权威结果结算候选

| 时点 | 结算规则 |
| --- | --- |
| 已确认提交之前失败 | 沿原 owner 回收候选或补偿已做的外部动作。保留旧 active。保留原错误和补偿错误，需要核实时使用原 recovery journal。 |
| 提交结果未知 | 按原域与 candidate／attempt／apply ID 核对持久的 active 或 pending 回执和 journal。仍未知时沿原恢复路径保留待处理记录及归属引用。未知结果不触发重放、回退或误关可能已生效的资源。 |
| 已确认提交 | 按原生效策略完成通知和退役。通知或退役失败独立报告，已提交的 revision 和回执保持。后继调用或恢复沿原身份核对未完成项。 |

配置 owner 继续决定同步和跨进程切换时机。原 SQLite 事务仍是域内提交证据，候选运行态按原消费方验收。读回对账只在失去确认、恢复或重复调用时发生，普通成功链直接消费原回执。有关进程内排空使用已有 `LifetimeScope`。配置候选的权威提交和外部接管仍归各自 owner。

### 应用权检查的命名

- `assert_identity()` 核对原 claim 身份，失败结算仍可使用已过期但身份匹配的原 claim。用 `assert_claim_identity()` 表达这层检查。[原 claim 检查](../../../app/services/infrastructure/config/apply_settlement.py#L227)
- `assert_current()` 还核对续租和租期，权威提交、发布和副作用登记用 `assert_apply_authority()` 明示需要仍有效的应用权。两项检查继续归原应用结算模块。[应用权检查](../../../app/services/infrastructure/config/apply_settlement.py#L232)
- `commit()` 提交配置提升，确认丢失时沿原回执核对。用 `commit_promotion()` 标明提交对象，沿用已提交、未提交及结果未知的处理。[提升结算](../../../app/services/infrastructure/config/apply_settlement.py#L257)

## Risks / Trade-offs

- 两域具有不同依赖和受控重启路径。公共入口限定在同构的身份、权利与结算规则。业务步骤通过原 owner 调用，避免按 Gateway 或 Workspace 类型堆分支。
- 补偿与清理结果可能晚于回执。诊断保留主失败和收尾错误，避免 cleanup 的异常覆盖已知事务结果。
