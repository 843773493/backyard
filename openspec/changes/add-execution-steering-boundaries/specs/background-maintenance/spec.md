## MODIFIED Requirements

### Requirement: 本次接入保持原周期与清理资格

系统 SHALL 独立调度活动事件、配置事件、HTML 快照与未发送附件的小时级清理，首次在周期维护启动一小时后执行。Rollout 历史存储回收每五分钟执行，首次在周期维护启动五分钟后执行，并沿 rollout owner 的保留规则结算。Browser 孤儿检查 SHALL 保持首次立即及随后每秒检查。原启动清理沿既有依赖顺序执行一次。已接受附件保护与配置事件连续后缀仍由各原 owner 维护。Terminal completion notification 内的孤儿检查沿同一调用方执行。

#### Scenario: 正常启动后的首次调度

- **WHEN** 工作区完成原启动流程并装配周期维护
- **THEN** Browser 按原时机开始检查，小时级任务不批量抢先运行；业务就绪不等待周期回调完成

#### Scenario: 清理候选中包含已发送附件和被引用详情

- **WHEN** 原 owner 扫描到到期草稿、已接受消息附件和仍被 sealed／lineage 引用的详情
- **THEN** 仅回收符合原条件的草稿，消息附件及被引用详情保持可读

#### Scenario: 原配置状态仍引用历史事件

- **WHEN** 配置事件按期限清理但 pending candidate 的诊断仍引用某事件
- **THEN** 原 owner 保留必要的连续事件后缀，维护不制造游标窗口中的缺口
