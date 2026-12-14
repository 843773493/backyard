## ADDED Requirements

### Requirement: 会话历史默认读取策略归 Workspace

会话所属 Workspace 后端 SHALL 从其已生效配置解析历史窗口、批次和默认内容投影。发行包默认值由 Workspace 内置配置提供。普通启动快照继续返回最新一个 Turn，无锚点的历史分页与锚点窗口沿各自的 Workspace 默认值读取。客户端显式请求的方向、窗口和投影继续经现有字段及读取预算执行。后续向上使用 `before_cursor`、向下使用 `after_cursor`，沿该页面已确定的窗口和投影续读。

#### Scenario: 首次进入会话

- **WHEN** Workbench 首次打开会话且没有已保存锚点
- **THEN** 启动快照返回最新一个 Turn，工具摘要保持默认折叠。普通历史分页另按 Workspace 的默认页大小读取

#### Scenario: 恢复已保存锚点

- **WHEN** 用户重开一个保存了历史位置的会话
- **THEN** 客户端以 `around(anchor)` 恢复锚点，Workspace 按有效窗口返回结果及游标，客户端保持该 Turn 的视觉位置

#### Scenario: 同一工作区的历史策略与连接无关

- **WHEN** 同一个历史请求分别直达 Workspace、经原生 Gateway 和经另一 Gateway 转发，其中一个请求携带历史策略头
- **THEN** 相同配置与已提交历史快照产生相同窗口和投影，历史策略头不会改变结果。位于同一 Gateway 下的不同 Workspace 按各自有效配置读取

## MODIFIED Requirements

### Requirement: 历史支持方向和游标

系统 SHALL 支持从头、从尾、游标之前、游标之后和游标中心加载完整 Turn。游标 MUST 是不透明值，并绑定 rollout、branch、projection epoch 和锚点。

#### Scenario: 游标前加载

- **WHEN** 客户端请求游标之前的 5 个 Turn
- **THEN** 返回最多 5 个不重复且完整的 Turn，并提供继续向前的游标

#### Scenario: 游标中心加载

- **WHEN** 客户端请求 `around(anchor)` 且未指定窗口大小
- **THEN** 会话所属 Workspace 按其有效配置读取锚点前后的完整 Turn，并提供 `before_cursor` 和 `after_cursor`

#### Scenario: 双向游标继续加载

- **WHEN** 用户向上滚动提交 `before_cursor` 或向下滚动提交 `after_cursor`
- **THEN** 服务只读取对应一侧的下一个固定窗口，不重复锚点 Turn，并返回更新后的同方向 cursor

## REMOVED Requirements

### Requirement: Gateway 应用默认渐进加载

**Reason**: Workspace 持有历史数据、读取预算及游标。默认策略随实际会话归属解析。

**Migration**: 使用「会话历史默认读取策略归 Workspace」。受支持的来源配置按既有迁移范围处理。
