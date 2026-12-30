## Why

> 后续变更见[工具活动摘要](../summarize-tool-activity-in-transcript/design.md)。运行文案与计时仍随真实活动退出，后续提案另行定义无活动时的工作摘要，以及调用级安全展示字段的保留范围。

当前 transcript 已有“过程 → 思考／工具活动组 → 单项详情”三层展示，但第二层只显示“思考 N · 工具 M”，用户收起详情后无法判断正在进行什么、当前 Item 已执行多久。顶层现有过程总耗时、历史 Item 间隔与工具 attempt 执行时长语义不同，不能直接复用同一个数字。

## What Changes

- 顶层过程展开时在活动组标题展示组内数量、当前 Item 的本地化运行摘要和自身耗时；顶层收起时将当前 Item 摘要及自身耗时显示在顶层摘要行，箭头保持最右；不改变分组、计数、折叠默认值、阅读锚点或 final 归属。
- 当前 Item 优先选同组已开始且尚未结束的最早工具；按原执行 owner 的真实开始事实排序，事件发布序号不冒充真实开始顺序。后启动工具不抢占，当前结束后才切换；无未结束工具时选活动思考。切换后只显示该 Item 自身可得的耗时，缺样本则省略数字，不从切换时刻归零；选择不依赖正文是否位于当前分页窗口。
- 工具声明增加可选 `ui.activity.running` 语言映射；插件在原 `contributes.services[].ui.tools` 按工具 ID 提供，由原服务适配器投影到具体工具，不新增 tools 扩展点或 Backend 文案副本。无当前语言文案时显示“正在使用工具”，思考统一显示“正在思考”；不把模型工具说明或参数正文当作 UI 文案。
- 后端沿原 block／tool attempt 生命周期提供真实计时样本，前端从样本用单调时钟插值。复用现有 snapshot、业务事件及 `/api/gateway/realtime`，不新增轮询、常驻连接、每秒后端任务或计时持久库。
- 计时按辅助展示处理，只为当前显示项保留临时基线，结束、隐藏、卸载或原订阅异常时停表；顶层折叠切换只交接当前 Item 的临时基线，当前可见标题继续走表；切换、重挂载和恢复后允许暂缺数字。复用业务流原有去重及恢复，不新增计时样本去重、同序号校准、未获选成员基线或恢复请求。驻留调用可沿用绑定时的文案，恢复后缺值使用通用文案，不要求额外冻结或持久化展示信息。
- 保留原快照／局部正文的业务语义、思考重试退出及组坐标交接，不为计时重复实现。等待／暂停沿真实状态显示，耗时为含等待区间的 attempt 经过时间，不新增暂停账本或恢复状态机。
- 明确插件声明、Gateway、Backend 原目录／生命周期 owner、前端投影与标题的职责：静态 UI 仅通过原 DTO／摘要透传和投影，不进入策略元数据、执行冻结正文或其 revision，不新增展示版本；活动候选从原实体派生，不新增 active Item 注册表。展示缺省不阻断工具执行或会话打开，也不提前启动插件；延迟取得的目标文案只随原正常更新携带。无 Turn 执行复用已有展示入口，不扩展 TurnStream 传输合同。
- 通过少量真实入口及生命周期场景验证并发选取、服务端校准、扩展工具元数据、窄布局与双客户端；沿用原交互延迟预算，避免对每秒变化的文案和 CSS 写重复快照测试。

## Capabilities

### New Capabilities

无；复用现有能力，不新增平行的计时、目录或执行管理系统。

### Modified Capabilities

- `conversation-process-presentation`: 活动组当前 Item 选取、摘要与耗时布局、计时器释放和展示状态隔离。
- `tool-capability-controls`: 原工具声明及管理目录交付可选本地化运行文案，保持工具身份和模型说明职责分离。
- `turn-message-stream`: 原实时生命周期提供同一 Item／attempt 的轻量计时样本、目标工具展示元数据与有序更新。
- `session-turn-history`: 现有历史／恢复入口保留计时语义、真实工具执行区间及有界查询，恢复不依赖客户端驻留或全历史扫描。

## Impact

- 前端：`state/messageStream`、`state/timeline`、`components/chat/turn/TurnActivitySummary.tsx`、原工具目录镜像、主题样式与 `shared/core/i18n`；Web 和 Electron 共用该展示链。
- Backend：原 message stream block／tool owner、工具目录投影、自定义声明解析与 terminal／browser／debug 服务适配器；从已有实体投影正文分页之外的轻量状态，不另建活动镜像或注册表。扩展调用可用已解析目标的展示元数据，不改变执行准入或调用协议。
- 合同：现有服务贡献、原工作区插件 refresh 绑定交接回执、typed stream／snapshot／response Item 与工具 DTO 的可选展示字段、对应 protobuf／JSON／SDK 生成产物及配置 schema；文案由原交接交付，不另开查询入口，复用原快照，不新增业务 API、进程、依赖或独立数据库。
- 继承已归档 `unify-conversation-process-navigation` 和 `normalize-semantic-items` 同步到主规范的要求；不改写归档，不恢复 Part 坐标，不混合 Turn、Execution、Job 和 attempt 身份。
