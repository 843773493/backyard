## ADDED Requirements

### Requirement: Workspace 配置只应用领域 owner 确认的插件与 MCP 运行影响

Workspace SHALL 自行监听和核验其实际读取的配置来源，由原配置 owner 提交候选并报告 active／pending 及失败状态。插件与 MCP 的准备、就绪及结束结果 SHALL 按实际绑定、候选和实例由对应 owner 确认。普通无关配置改变时 MUST 跳过插件准备、重启和连接重建。会产生外部副作用的准备 MUST 在调用前沿原应用权登记本次意图，完成后按同一身份记录实际回执。配置与 MCP publication 保持原共同发布边界。关闭、候选被替换或提交结果未知时 SHALL 按原候选、应用尝试及实例身份核验，只由仍持有该动作结算权的 owner 执行取消或清理。仍无法核实的结果 SHALL 保持待核实状态，不自动重放或撤销可能已生效的实例。私有参数仍由所属目标负责，诊断与回执不得包含秘密正文。

插件候选的配置基线与本次准备资格 SHALL 由原 Workspace 配置 owner 按现有 CAS 和应用权确认。Gateway SHALL 在产生新的插件运行副作用前消费绑定本次候选、应用尝试和精确绑定的确认，并核对自己持有的目标代际、包与进程。Gateway MUST NOT 通过回读 Workspace 插件快照推断配置应用权。拒绝新准备与已受理结果未知 SHALL 沿原回执合同区分。

#### Scenario: 无关配置与 MCP 插件参数分别改变

- **WHEN** Workspace 先收到普通配置文件变化，再收到实际影响某个 MCP 插件绑定的配置候选
- **THEN** 第一次由 Workspace 自行校验应用且无插件运行请求。第二次只有领域 owner 判定的目标参与，候选失败或已取消时按原回执报告并核实对应副作用，未受影响实例继续运行

#### Scenario: 配置应用权已失效但 active 版本未变

- **WHEN** 插件准备迟到，原 Workspace 应用权已过期或被接管，而已提交版本和原绑定仍相同
- **THEN** 该尝试不得启动或替换插件实例。若原尝试已经受理，则只沿原回执核实结果，当前尝试及未受影响实例按各自原规则继续

#### Scenario: 插件已接收准备请求但 Workspace 丢失响应

- **WHEN** 原候选已登记插件启动意图，Gateway 接收请求后工作区后端断开，且未记录最终准备回执
- **THEN** 恢复使用原意图、绑定与候选身份核实实际结果。能够确认时只结算对应实例，无法确认时保留待核实结果，不重启或关闭可能已经生效的实例

### Requirement: 发行包默认 Skill 组归 Workspace 配置

发行包默认启用的内置 Skill 组 SHALL 由 Workspace 内置配置声明。Workspace 后端 SHALL 从其有效配置读取组名，并通过现有 Skill 目录发布与激活合同使用对应资源。组的默认选择与配置更新 SHALL 独立于 Gateway 进程和 Gateway 配置发布。Gateway 用户 Skill 与插件贡献 Skill 继续由实际来源发布。

#### Scenario: 独立启动与受管启动采用同一套默认 Skill

- **WHEN** 使用同一发行包和等价 Workspace 配置分别独立启动 Backend、由 Gateway 启动 Backend
- **THEN** 两个 Backend 发布相同的默认内置 Skill 组，更改其中一个工作区的组列表按该 Workspace 的配置与激活规则生效，无需改写或重启 Gateway

### Requirement: Workspace 按原候选结算受管配置重启

受管重启的准备结果 SHALL 由 Workspace 配置 owner 确认是否涉及配置候选、候选身份及重试资格。Gateway SHALL 消费该结果，继续负责入口授权、进程排空、换代和路由发布。Gateway MUST NOT 从展示用 reload 状态推导候选操作。候选准备查询 MUST 无配置写入。需轮换配置候选代次或 fencing token 时，Workspace MUST 在原配置写授权有效、排空获准且候选身份仍匹配后执行。候选启动通过完整组健康核验后，Gateway SHALL 将同次核验取得的配置证明交原配置 owner 提升，普通成功路径无需再读取健康状态。只有原 owner 确认配置提交且原路由发布条件满足时，候选才可发布。已有候选版本条件、配置证明校验和结果未知恢复继续适用。

#### Scenario: 待恢复的配置重启被活动工作阻塞

- **WHEN** 原配置候选具备重试资格，但受管 Backend 的安全排空报告阻塞
- **THEN** Gateway 返回原阻塞结果，旧 Backend 继续工作，Workspace 候选的状态、代次和 fencing token 保持原值

#### Scenario: 已核验候选成功提交，迟到证明或候选变更被拒绝

- **WHEN** 新 Backend 通过完整组健康核验，或待提交候选在过程中已被替换
- **THEN** 正常路径用已核验证明提交且无第二次健康读回。候选替换或证明归属不符时，原配置 owner 拒绝提升，Gateway 按原失败结算处理该候选进程
