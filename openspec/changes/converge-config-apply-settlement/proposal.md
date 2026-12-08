## Why

Gateway 和 Workspace 已有候选校验、应用权和持久回执，但申请、续租、失败记账和释放仍在两条 reload 链里分别编排。提交结果未知或旧资源清理失败时，两条链都需要从原权威记录区分是否已经应用。

## What Changes

- 把两域共有的应用权生命周期和事务结算收敛到现有配置基础设施。按原候选及 attempt 核验归属，续租和释放使用同一身份。
- 明确提交前失败、结果待核验、已提交后收尾失败的处理。保留原成功回执和实际退役状态。
- Gateway 接管和 Workspace 候选发布继续由各自 owner 执行。原 CAS、校验、生效策略和恢复入口继续适用。

## Capabilities

### New Capabilities

### Modified Capabilities

- `configuration-evolution` 明确两域共用的应用权、提交未知结果和收尾结算合同。

## Impact

- Gateway 与 Workspace 的配置 reload、受控重启和恢复调用方，以及已有配置应用权和回执基础设施。
- 与 `converge-process-local-shutdown` 共用既有进程内释放约定。配置事务依然负责候选身份、提交和应用回执。
