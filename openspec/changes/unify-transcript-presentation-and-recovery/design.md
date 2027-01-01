## Context

本提案覆盖主会话、子会话内嵌视图、后台执行报告和关联的 Composer 状态栏。遵循[消息流与历史交接](../relax-streaming-text-sync/design.md)、[实时订阅恢复](../converge-realtime-subscription-recovery/specs/cross-end-state-sync/spec.md)、[连接恢复](../unify-gateway-connection-recovery/design.md)、[状态栏](../unify-composer-status-bar/specs/composer-status-bar/spec.md)和[动作可用性](../unify-frontend-action-availability/design.md)。下表记录写提案时的静态排查，具体竞态由实施阶段复现。

| 现有接线 | 需要收敛的行为 |
| --- | --- |
| [主会话](../../../src/clients/web/src/components/chat/turn/ChatTurnResponseBody.tsx)、[子会话](../../../src/clients/web/src/components/panels/sessionPanels/ChildThreadConversation.tsx)、[阅读定位](../../../src/clients/web/src/components/chat/transcriptItems.ts)分别组装分组 | 内部执行渲染传入终态与取消信息，定位另从原始成员分组。使同一版本的正文和定位使用同一份逻辑节点与边界 |
| [实时统计](../../../src/clients/web/src/state/conversations/messageStreamProjection.ts)处理移交覆盖，[活动组件](../../../src/clients/web/src/components/chat/turn/TurnActivitySummary.tsx)补算分组数、子调用、媒体及末尾回答 | 保留整轮和组内两个口径，把组成员、可确认的增量与展示规则移出 JSX，防止按局部页推断整轮 |
| [正文观察](../../../src/clients/web/src/hooks/session/useSessionMessageStream.ts)对未终结流在最终 catch 写入 retry_exhausted，尚无 current 时只有失败回调 | 订阅永久拒绝、协议错误与实际耗尽分开。首帧前失败也有原范围的恢复入口，不能依赖已存在的 Turn |
| [执行快照](../../../src/clients/web/src/hooks/session/useSessionExecutionSnapshot.ts)和[会话事件](../../../src/clients/web/src/hooks/sessionEventStream/useSessionEventStream.ts)共写 sessionExecutionSyncError，收到队列快照会置空 | 错误按来源和观察范围结清。队列成功无权清除事件观察或正文错误 |
| [状态栏](../../../src/clients/web/src/components/composer/ThreadStatusBar.tsx)将综合诊断写入输出，重试入口读取另一字段。[Composer](../../../src/clients/web/src/components/composer/Composer.tsx)把 onRetrySync 绑定到 refreshTurnHistory | 历史刷新不能代替订阅重建。[Thread 运行时](../../../src/clients/web/src/hooks/session/useThreadSessionRuntime.ts)返回的 refreshStatus 同时刷新历史、确认队列和重开正文，未见该按钮使用它。按失败范围接回原操作，避免每次无差别触发三项 |
| [历史首读](../../../src/clients/web/src/hooks/sessionTurnHistory/page.ts)对网络错误及部分 404、409 另行等待，[正文快照引用](../../../src/clients/web/src/api/stream/sessionMessageStream.ts)对失效引用重新确认流 | 区分传输故障、短期尚未可见、游标失效和永久拒绝。不能由错误码或错误文案单独决定重新发起 |

## Goals / Non-Goals

**Goals**

使同一可见内容在实时、快照、分页和历史交接后保持顺序、计数及阅读位置。用户能区分正在恢复、需本人处理和执行已失败，点击恢复只操作原目标。新增一种消息类型或故障来源时能从原有类型、入口和合同测试发现漏接。

**Non-Goals**

不为 AgentLoopStep 添加持久 ID、前端步骤列表或单独订阅。一次推理允许多次模型请求，展示组仍按实际可见内容划分。不修改模型重试、路由回退、Thread 调度、派生执行、后端恢复资格或工具准入策略。不使用 Trace 重新生成正文。不开辟通用状态库、全局错误总线、第二套重试器或新的日志账本。

## Decisions

### 1. 展示结构与同步状态分别派生

```text
实时实体 / 快照 → responseProjection → 协议 Item ┐
历史分页 / 轮廓 → turnTimeline → 历史 Item        ├→ conversations 原交接与去重
                                                 ↓
                                       timeline 展示分组与节点
                                                 ↓
                         正文、活动标题、媒体、搜索定位、阅读锚点

连接目录 / 正文观察 / 历史 / 执行观察 → 原 Thread 状态派生 → 受影响的活动和状态栏
用户动作 → 原 Thread 运行时按目标和故障来源选择已有操作 → 原 owner 确认
```

- [responseProjection](../../../src/clients/web/src/state/messageStream/responseProjection.ts)继续生成协议给出的响应项，[responseItems](../../../src/clients/web/src/state/timeline/responseItems.ts)和[chatResponseGroups](../../../src/clients/web/src/state/timeline/chatResponseGroups.ts)负责协议到可见行和分组。主、子会话与独立执行只适配原输入及可用操作。各入口不得再分类协议、重算配对或分割末尾回答。
- 静态成员种类沿生成类型或原有窄化联合穷举，区分实际正文、推理正文与摘要、不可读推理、工具、压缩和上下文等。区分哪些可读、可计数、能展开和可作为阅读目标。动态工具 UI 仍沿现有渲染注册与安全摘要。新增种类须在类型检查或定向合同测试暴露遗漏，不靠默认正文分支吸收。
- 复用原交接覆盖信息，历史统计只与尚未覆盖的逻辑项合并。整轮总数、组内数、当前可见行数各有范围。组被补充输入切分时不重复套用整组统计。只在证据完整时显示确定数字，缺失或部分可见不补零。相同工具调用 ID 按原执行、模型调用和尝试区分。子调用和图片不膨胀顶层工具数。
- 纯投影只给稳定节点、标题事实、来源引用和读详情所需坐标。沿[阅读锚点](../converge-transcript-reading-anchors/design.md)复用同一节点映射。正文、二进制、React 状态和操作回调不复制进投影。按原不可变对象、视图版本及分段复用，变化只影响对应范围，不为定位或每秒计时重建全历史。折叠、前插、聚焦与滚动仍归各视图。仅在原本允许的展开、可见或定位需求下由原 reader 补读。
- [活动计时](../add-activity-group-live-item-summary/specs/turn-message-stream/spec.md)仅在原实体确认运行且样本有效时局部插值。暂停、回放、断连、缺口、隐藏和失效停止相应计时。缺少可用样本可省略数字，不能用断线时长外推或从零重启。无关队列错误不停止仍已确认的正文活动。

### 2. 同步失败按来源结清

扩展[现有 Thread 状态派生](../../../src/clients/web/src/state/threadStatus.ts)。保留连接可达性、各范围的确认程度、执行终态和当前模型尝试四类独立事实。各 owner 在原状态上提供故障来源、可用的结构化原因、当前范围、恢复阶段和原诊断。复用连接登记、Thread 归属、读视图版本、流世代、订阅生命周期和操作身份中实际需要的部分。没有活动流时以 Thread 观察为范围。只存当前未解决事实，视图退出释放局部状态，不按每次失败积累记录。

| 事实 | 确认与失效 | 用户看到的结果 |
| --- | --- | --- |
| 入口或远端连接 | 由连接目录和共享传输判断，显式连接不能换线 | 连接区主提示，关联控件标明未确认，其他来源正常 |
| 正文增量 | 同代连续水位、可接受快照或权威历史接管对应范围 | 需要补齐时显示正在同步，保留仍有权阅读的内容，不把流消失当成执行结束 |
| 历史、轮廓、详情 | 原查询范围与视图版本，分页和局部正文分别确认 | 缓存待确认、页错误和单项失败就近显示，保留其他可读页 |
| 执行控制与待处理队列 | [observeThreadExecution](../../../src/clients/web/src/api/jobs.ts) 共用一个逻辑订阅，control 与 pending 分别确认各自状态 | 一路快照成功只确认相应范围，共享订阅停止只提供一次恢复 |
| 会话事件 | 原事件观察与已消费游标 | 不与正文、控制和队列互相清除独立错误 |
| 模型和工具 | 已确认的请求、尝试、工具回执及整轮终态 | 模型重试、工具效果未知、停止中、已暂停及整轮失败各自呈现。仅有 model.retrying 时不声称已切换模型，需原 owner 明确证据 |

换代、同名重建、权限撤销时执行原失效规则。缓存不能授予读取或写入，读权限明确被撤销时立即撤下受限内容、媒体和旧动作。迟到结果不得恢复旧提示、覆盖新目标或清掉下一次故障。已确认终态优先于同一执行迟到的活动帧，后续新执行独立。

**观察归属与读取范围分开。** [内嵌历史](../../../src/clients/web/src/hooks/sessionTurnHistory/useInlineTurnHistory.ts)和主会话在同页同一目标共用正文观察。共享观察管理断线、失败、续点与恢复中的请求，单视图只管理自己的历史页、详情、读位置与取消。一个订阅失败要让所有仍受影响的消费者有恢复入口，包括没有 Composer 的内嵌视图。某视图成功重读本页不能解除共享观察错误，局部失败也不能使其他视图重连。重试只替换已停止的源，保留所有有效消费者，旧源的成功、失败和释放均不得影响新源。

**确认依据随恢复阶段变化。** 连接建立只确认传输，正文位置帧只说明当前流与历史版本。按[正文交接合同](../relax-streaming-text-sync/specs/cross-end-state-sync/spec.md)区分以下情形。

- 断线期间 A 已结算，重连时空闲或已开始 B，按历史版本核实 A 受影响的已加载或可见范围。即使没有下一帧也要完成核实或显示失败。B 的基线和后续增量独立接收，不阻塞在 A 的补读上。
- 原前缀失效时丢弃旧续点、乱序帧及临时标记，即使新序号更大也不能拼接。引用正文必须属于本观察轮次、目标、流和世代，覆盖引用要求，按实际快照水位续接。同序号的当前权威快照可以推进已核实的历史覆盖，不复活已交接实体。
- 历史与轮廓分批到达时，按范围保留合法可见内容和锚点，不能用加载占位遮掉已确认的组。收到匹配终态只结清该执行的活动，当前 Thread 的持续观察或历史补读失败继续有独立入口。

### 3. 同一处选择恢复动作，业务仍各自处理

从原 Thread 运行时向状态栏和局部错误入口提供按当前来源绑定的动作，点击时复核目标、连接、权限和发生范围。相同在途恢复沿原入口复用，重复点击不重置预算。命令名称区分用户实际后果。

| 用户动作 | 调用与完成依据 |
| --- | --- |
| 重新连接 | 原连接恢复入口。只处理受影响连接，恢复后仍由各订阅分别确认 |
| 重新同步正文 | 原观察仍在恢复时复用其结果，已停止时按 Thread 共享源重新观察一次。仅在连续性可证时保留原续点，否则由原订阅交付基线。达到观察容量上限时先提示释放其他视图，不自动挤掉有效观察 |
| 重读历史或一段详情 | [原详情入口](../../../src/clients/web/src/hooks/sessionTurnHistory/details.ts)识别同代历史版本冲突。只为可跟随当前视图的窗口重取同一成员绑定并与轮廓一起发布。固定提交、Fork 切点与精确引用不能隐式换成最新项 |
| 刷新执行状态 | 单次读失败仅补相应控制或队列快照。共享订阅已停时，[控制消费者](../../../src/clients/web/src/hooks/composer/useExecutionControls.ts)与队列消费者一起接回同一源，不能只重启发起组件。会话事件单独按原游标续接 |
| 重试后台恢复 | 仅明确的 Thread 恢复阻断允许用户主动调用[原写入入口](../../../app/api/session_turns.py)。按[运行时结果](../../../app/services/orchestration/workspace_runtime_lifecycle.py)区分 retried=true 和已无待重试故障的 false，之后读取原目标的恢复状态。只读历史刷新不调用此 POST |
| 核对结果 | 发送、控制或工具效果未知时只走原操作身份的核实渠道，无核实能力则如实保留未知 |
| 重试执行 | 仅原可重试终态和原有明确用户确认，沿原回退与重试入口。不会由网络恢复、刷新、重新挂载或关闭提示触发 |

恢复动作绑定原失败发生范围。等待连接、用户确认或异步读取后，提交前再次核实原目标及资格。旧提示不得操作后继执行或另一连接。恢复写入与执行重试按原写入合同处理。响应丢失不能凭 HTTP 失败推断未执行，不发起第二次写入或用新身份补发。能查到当前恢复情况时更新当前状态，不能证明原请求结果时不得虚报该请求成功。只读观察和状态栏不引入自动重放，其他业务 owner 依其既有身份与回执履责。

统一指向实际 owner 后，检索全部调用方并移除闲置组合回调、同义按钮和重复状态。保留确有用途的整页主动刷新。同步入口不能拥有重发消息、重新运行工具或回退历史的隐式分支。

### 4. 恢复预算和提示归属

- [共享重连](../../../src/shared/realtime.js)负责物理连接等待与单订阅有限退避。[实时入口](../../../src/clients/web/src/api/stream/realtime.ts)按实际连接准入。业务只提交有效游标或所需基线，不包一层网络重试，不因 React 重挂载、首帧、历史刷新或无关事件重新获取预算。单订阅失败不可耗尽同入口其他订阅的预算。
- 历史首读区分来源已确认的短期可见性竞争、视图变化与真实传输错误。核实原 404、409、410 每条触发路径，保留必要的有界业务校准，沿一次用户读取的总期限扣除等待与重试。无结构化依据的拒绝、协议损坏和取消不做自动循环。正文引用失效与会话事件游标失效各沿原合同处理，不能反复相互重建。 同代游标失效须核对原因、原修订与目标修订。投影换代走原有界 bootstrap，已过期的 Turn 明确失效并从后续自动补读中排除。禁止携带原失效参数重复请求。保留连接入口已有的凭据刷新和授权判定，不能将临时认证刷新一律认作撤权。
- 沿[窗口连接提示](../unify-gateway-connection-recovery/specs/native-web-workbench/spec.md)保留同一父故障在窗口内的集中提示与原 40 秒规则。只在能证明同源时合并。Thread 级可操作问题在原 Composer 状态栏，局部读取失败在原位置。活动行只标状态，不逐工具报错，不向对话插入连接卡片。用户主动失败与永久拒绝及时反馈。保留安全诊断、实际 request_id 和来源，不按文案去重。
- 客户端同步提示不写共享已读账本。业务失败仍按原发生身份确认。暂时隐藏低优先级提示不能抹掉独立错误，父连接恢复后仍显示未解决项。实时与历史交接不重复通知，不抢焦点或重复朗读。

## Risks / Trade-offs

- 相同内容存在不同加载深度。对齐可确认事实和节点身份，不要求所有视图读取相同正文。测量热点调用次数、驻留引用与真实页面，不新增生产扫描或秒级全局刷新。
- 先按失败来源补测试并接通原操作，再逐项迁移展示派生与消费者，最后删除重复分支。每批维持单条生产链路，复用[既有交互预算](../../specs/interactive-latency-budgets/spec.md)。实测确认问题归属后在原 owner 修复，缺少事件证据时保留未知。
