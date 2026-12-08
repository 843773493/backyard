## MODIFIED Requirements

### Requirement: 本次接入保持原周期与清理资格

系统 SHALL 将活动事件、配置事件、HTML 快照、未发送附件和上下文详情五项小时级清理独立调度，首次周期执行保持在启动周期任务一小时后；Browser 孤儿检查 SHALL 保持首次立即及随后每秒检查。原启动清理 SHALL 保持原依赖位置且不因接入再执行一遍。本次 MUST NOT 改变保留期限、已接受附件保护、配置事件连续后缀及上下文引用规则，也不新增 terminal completion notification 内孤儿检查的第二调用方。

#### Scenario: 正常启动后的首次调度

- **WHEN** 工作区完成原启动流程并装配周期维护
- **THEN** Browser 按原时机开始检查，小时级任务不批量抢先运行；业务就绪不等待周期回调完成

#### Scenario: 清理候选中包含已发送附件和被引用详情

- **WHEN** 原 owner 扫描到到期草稿、已接受消息附件和仍被 sealed／lineage 引用的详情
- **THEN** 仅回收符合原条件的草稿，消息附件及被引用详情保持可读

#### Scenario: 原配置状态仍引用历史事件

- **WHEN** 配置事件按期限清理但 pending candidate 的诊断仍引用某事件
- **THEN** 原 owner 保留必要的连续事件后缀，维护不制造游标窗口中的缺口
