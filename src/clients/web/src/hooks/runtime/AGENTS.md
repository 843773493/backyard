# 目录用途

存放请求装载与并发编排的运行期 hook 与基础原语：LLM 请求日志装载、待处理请求动作、Agent 状态消息快照装载、在途请求登记原语，以及把长任务串行化/只保留最新结果的 serialTaskQueue。

## 职责树

```text
runtime/
├── 请求数据装载
│   ├── useRequestLogLoader.ts          当前会话的 LLM 请求日志
│   ├── useRequestLogNavigation.ts      按命中核验单条原记录，隔离取消与迟到结果
│   ├── useTraceNavigation.ts           按精确 Session／Thread 核验单条原事件，原文仅用于本次定位
│   └── useAgentStateSnapshot.ts        Agent State 快照及按 message_id 取正文
├── 请求状态动作
│   └── usePendingRequestActions.ts     待处理请求策略、撤回与精确 Thread 重排
│   └── useUserQuestions.ts             留言数量订阅、按需分页与逐条删除
├── 并发原语
│   ├── inFlightRequests.ts             按请求身份登记与注销在途任务
│   └── serialTaskQueue.ts              FIFO 串行队列与 latest-only 队列
└── *.test.ts(x)                        原语与 hook 行为合同
```

需要更新 React 展示状态时使用对应 `use*` hook；跨子包登记请求或串行任务时使用无 React 依赖的基础原语，不把两类职责合并。

serialTaskQueue 是跨子包复用的基础原语，用于把异步任务串行化并支持 latest-only 短路；`hooks/session/`、`hooks/workspace/`、`hooks/gatewayWorkspace/` 等子包直接引用它，修改其对外语义会影响这些调用方。

inFlightRequests 是跨子包复用的在途请求登记原语：`hooks/session/`、`hooks/workspace/`、`hooks/sessionResourceExplorer/` 等子包用它在结算后按身份注销登记，避免被顶替的旧请求清掉新请求。

# 可修改内容

- LLM 请求日志的装载与状态写入。
- Agent 状态消息快照的装载与重置。
- 待处理请求的接受、拒绝与清理动作。
- 串行任务队列的入队、latest-only 短路与错误传播。
- 在途请求的登记、结算后按身份注销的判定规则。
- 与上述逻辑直接相关的纯函数测试。

# 不可修改内容

- 不定义后端协议类型的权威来源，不实现 UI JSX 组件。
- 不吞掉请求或任务错误；错误必须写入状态或继续抛出。
- 不伪造请求或队列状态，成功状态只来自后端返回值。
- 在途请求登记不得省略失败分支，也不得按 key 无条件删除（必须比对请求身份）。

# 规范

- 队列与装载逻辑保持输入输出显式，串行队列语义变更必须同步核对全部引用方。
- 在途请求登记语义变更必须同步核对全部引用方。
- 导入其他 hook 或共享模块时使用显式相对路径，禁止任何指向旧平铺路径的转发层。
- 代码注释使用中文，专业术语除外。
- 修改本目录后需要运行前端静态检查和 `bun run build`。
- `useRecordNavigation.test.ts` 运行真实请求日志／Trace hook，仅在原定位 API 边界控制结算，验证取消、迟到结果和精确归属；不把该合同替代真实 Gateway、原记录删除或页面定位验收。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
