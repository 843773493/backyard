## Why

Thread 编辑器右侧「线程」需要区分初始委派报告与当前活动，并在切回时复用列表。第一阶段已降低连续订阅时的读取成本，但 128 个空闲 Fork 首开仍访问含主线程在内的 129 个 Rollout 索引，退订或进程重启后还要重复读取。

## What Changes

- 主、子 Thread 共用当前活动与最近一轮结果的展示规则。当前选择、初始报告、未读、归档操作与运行时驻留各有独立含义。导航、编辑器标签和团队成员复用相同的活动事实。
- 团队面板按插件提供的成员身份关联 Workspace 活动摘要。同步 Node 和 Python SDK 的生成协议，团队插件不承担活动判定和前端缓存。
- **BREAKING** 替换子线程目录中以初始执行合成的展示状态，迁齐协议、生产调用方及测试。报告仍定位原委派，保留单条报告的独立查询范围。
- 线程和团队目录率先接入[面板快照与观察生命周期](../clarify-shared-infrastructure-entrypoints/design.md#71-可见观察与快照保留分别结束)。按完整目录、单条报告和团队查询隔离结果，保留有界快照，按目录水位校验切回后的变化。
- 每个 Session 在自己的 Thread 目录维护可重建的最新展示摘要。执行入口在相关业务提交时更新，崩溃后只核对未结清的 Thread。目录冷读无需打开各 Thread 的 Rollout，移除依赖连续订阅的后端静止状态缓存。
- **BREAKING** 普通子线程清单按最近本地任务顺序支持有界翻页，迁齐需要全部成员的消费者。通过已有活动流和目录订阅定点更新，保留原报告、归档与团队的独立查询范围。禁止逐行订阅、空闲轮询或复制执行历史。

## Capabilities

### New Capabilities

- `thread-directory-activity` 规定 Thread 状态展示、目录索引与分页、快照失效、精确同步及恢复验收。

### Modified Capabilities

无。沿用 `workspace-session-activity` 的活动游标和未读规则、`workbench-cache-lifecycle` 的缓存边界及现有交互预算。

## Impact

涉及 Workspace 的 Session 控制库结构与升级、执行控制和活动摘要，目录 API、实时事件及生成协议，Web 的目录与活动观察入口，以及 Workbench 各展示面。工作区会话导航库与每个 Thread 的 Rollout 仍各自独立。Gateway 继续透明路由。团队成员关系、归档删除、委派交付、正文观察和客户端阅读状态的归属不变。
