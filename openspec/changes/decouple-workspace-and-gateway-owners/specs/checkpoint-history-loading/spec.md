## ADDED Requirements

### Requirement: 历史读取复用所属 Workspace 的固定窗口

系统 SHALL 复用 `session-turn-history` 的 Workspace 策略。无已保存锚点时，启动快照返回最新一个 Turn。有锚点时，`around` 使用所属 Workspace 解析的窗口及投影。后续 `before`／`after` 沿原游标绑定的窗口续读，复合游标的推进阶段和滚动次数不改变窗口。

#### Scenario: 首次进入会话

- **WHEN** Web 首次打开会话且没有保存锚点
- **THEN** 返回最新一个完整 Turn，工具活动沿原详情入口展开

#### Scenario: 恢复锚点并继续双向读取

- **WHEN** Web 恢复保存的 Turn 锚点，随后向上或向下加载
- **THEN** 先按 `around` 取得前后固定窗口，再沿 `before`／`after` 继续，不重复锚点，不重复触发在途请求

#### Scenario: 当前 Turn 立即加载工具详情

- **WHEN** 用户明确展开某个 Turn 的工具详情
- **THEN** 只补载该 Turn 的受限详情，其他 Turn 和有效历史策略保持

#### Scenario: 通过 Gateway 读取远端 Workspace 历史

- **WHEN** 入口 Gateway 把历史请求转发给来源 Gateway
- **THEN** 会话所属 Workspace 的有效策略决定窗口和投影，由 Gateway 交付原结果与游标

## REMOVED Requirements

### Requirement: Gateway 默认历史加载使用固定窗口

**Reason**: 固定窗口由实际持有历史的 Workspace 解析，并继续使用原游标。

**Migration**: 使用「历史读取复用所属 Workspace 的固定窗口」。
