# 目录用途

`src/clients/web/src/state/timeline/` 放浏览器前端聊天时间线族的纯派生逻辑：把权威会话数据（用户消息、Trace 事件、Turn response Items）投影成统一的 `TimelineItem` 展示序列，供 `components/chat/` 渲染。

与相邻子包的边界：

- `state/session/`：会话自身的树结构、作用域键与游标分页（`turnTimeline`/`turnVirtualization`），产出的是会话与 Turn 的组织信息，不产出聊天条目。
- `state/messageStream/`：Turn 事件的实时实体状态与快照 hydration。其 `responseProjection` 负责把实时流状态转成 `TurnResponseItem` 协议 Item，是"实时流到协议 Item"的一环。
- `state/trace/`：Trace 事件的配对、失败补全与聚合 helper，本包通过 `trace/traceAggregation` 消费其聚合结果。
- 本包 `responseItems` 是"响应 Item 展示投影"：它把已经是权威协议的 `TurnResponseItem`（无论来自实时流还是持久化历史）单向投影成 `TimelineItem`。它不产生也不修改协议 Item，与 `messageStream/responseProjection` 的分工是"消费协议 vs 生成协议"，两者不得互相合并或互设别名。

```text
timeline/
├── timelineTypes.ts        TimelineItem 共享展示合同
├── timelineMessages.ts     用户消息及附件的展示归一
├── timelineMessages.test.ts 用户消息附件预览归一合同
├── chatTimeline.ts         Trace 事件到会话时间线的编排入口
├── responseItems.ts        权威 Turn response Items 到时间线项的投影
├── chatResponseGroups.ts   历史边界状态、原 final Item 归属与连续工作项分组
├── responseItems.test.ts
└── skillDisplayFlow.test.ts
```

数据沿单向路径流动：权威消息、Trace 或 response Items → 归一/聚合 → `TimelineItem` → `components/chat/`。目录中的模块共享展示类型，但不互相回写上游协议状态。

## 可修改内容

- `TimelineItem` 联合类型及其时间线项结构定义。
- 用户消息归一、Trace 事件时间线聚合入口与 response Items 展示投影的纯函数。
- 本包内部的模块拆分与符号导出调整。

## 不可修改内容

- 不新增第二套手写 DTO 或复制既有协议派生类型；类型只能来自 `src/clients/web/src/types/`。
- 不放 React 组件，不发起 HTTP 请求、读取 DOM 或处理副作用。
- 不生成或回写权威协议数据（`TurnResponseItem`、Trace 事件、快照状态）。

## 规范

- 纯函数优先，输入输出显式，非法输入必须抛出明确错误或按既定边界收敛。
- 新增协议 Item 时在 `timelineTypes.responsePresentation` 声明展示角色和节点位置。主会话和内嵌会话用 `conversationGroups`，内部执行用 `executionGroups`，定位、分组计数与图片引用沿同一批成员派生。至少验证实时转历史、折叠再展开及搜索命中，涉及工具时再验跨页、逆序和同 ID 不同请求。用 `turnPresentation` 和 `liveActivitySummary` 判断标题及计时资格，模型单次失败不能代替整轮终态。
- `TimelineItem` 是跨展示组件的共享契约，新增字段必须同步 `components/chat/` 的消费点与测试。
- 展示投影与实时流投影保持单一分工，不得在两条链路内联复制对方的归一逻辑。
- `transcriptNodes.ts` 定义稳定来源、展示部位及原阅读记录。Item 键不存父链、行索引或运行阶段；偏移只在同一节点内解释。临时流键只能在当前视图保位；能否持久保存需由聊天行投影验证，不由键格式授予。
- 代码注释使用中文，专业术语除外。
- 保留“模板示例；在整理 `AGENTS.md` 时请保留此行。”
