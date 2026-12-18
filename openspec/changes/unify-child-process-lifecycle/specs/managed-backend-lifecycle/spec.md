## MODIFIED Requirements

### Requirement: 托管进程组清理

Gateway SHALL（必须）管理服务进程组，并 SHALL（必须）在优雅关闭超时后终止完整进程组。受管服务 MUST 使用 `child-process-lifecycle` 的进程管理和真实退出核实，并沿既有 Backend 接管合同指定其生命周期 owner。共享 Backend 的清理 MUST 按唯一 owner 执行一次；移除最后成员时 MUST 关闭该 Backend 并释放 owner，成员辅助服务继续按其所属工作区清理。所有失败 MUST 可观察，MUST NOT 以其它成员仍持有的重复句柄伪报关闭成功。

#### Scenario: Backend 接受正常关闭

- **WHEN** 受管 Backend 接受针对原进程和运行代际的关闭请求
- **THEN** Backend MUST 在回执中返回实际 HTTP 排空期限与应用收尾期限之和。Gateway MUST 在该期限和进程退出余量内等待原进程组实际退出，且 MUST NOT 仅凭关闭回执或 HTTP runner 的完成日志认定进程组已退出

#### Scenario: 子工具忽略关闭请求

- **WHEN** 托管子进程在优雅关闭期限后仍存活
- **THEN** Gateway 终止服务进程组，并报告所有清理失败

#### Scenario: 删除最后一个共享成员

- **WHEN** 全部成员经受控排空与清理退出
- **THEN** 唯一 owner MUST 关闭 Backend handle 一次并释放控制面登记，不留下可被其它 target 再次接管的陈旧句柄

## ADDED Requirements

### Requirement: Gateway 退出释放其 SSH 端口转发

由 Gateway 端口转发规则创建的 SSH 进程 MUST 绑定实际持有转发的 Gateway 实例，并使用统一生命周期管理入口。正常停止、崩溃或强制终止后，原规则所拥有的监听、SSH 进程和日志归属 MUST 释放。新 Gateway 恢复启用的规则时 MUST 按原规则身份启动，禁用规则 MUST 保持停止。受控换代期间同一监听必须由唯一实例持有，候选失败时原实例保持服务。被无关进程占用的端口 MUST 报告占用并保留原进程。

#### Scenario: 强杀 Gateway 后立即恢复同端口

- **WHEN** Gateway 持有已启用的真实 SSH 转发，随后被强制终止并由新实例恢复同一组规则
- **THEN** 原 SSH 进程和日志写入者退出，新实例能以同一规则身份绑定原端口并完成目标探测，无须删除日志归属文件或改端口

#### Scenario: Gateway 候选和原实例短暂并行

- **WHEN** 候选 Gateway 启动且原实例仍拥有同一规则的监听
- **THEN** 候选 MUST 保留原转发，等待交接确认和原监听释放后按规则恢复。候选失败时原转发继续运行

#### Scenario: 无关进程占用了配置端口

- **WHEN** 恢复规则时监听端口被未归属该规则的进程占用
- **THEN** Gateway MUST 报告端口冲突，无关进程保持运行
