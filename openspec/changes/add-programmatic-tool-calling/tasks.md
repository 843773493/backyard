## 1. 固定普通工具与依赖合同

- [x] 1.1 在真实工具目录核对直接工具、扩展信封、MCP、审批覆盖、暂停、调用身份、输出投影和当前前端展示。留存普通调用路径的请求、回执及相同设置任务的对照。
- [x] 1.2 完成[设置 11.1–11.4](../add-agent-assisted-backyard-settings/tasks.md) 的分批草稿与结构化结果。确认普通调用能按字段完成查询、预览、单次提交和冲突处理。与 [Thread 恢复](../recover-pending-thread-work/tasks.md) 共用原业务准入、交接和核销。设置 11.5 与下文 3.1–3.2 联合验收。

## 2. 接入受限 Python 和原工具执行链

- [x] 2.1 已选择内置 AST 白名单解释器，不启动子进程。受保护 Linux 单测覆盖循环、条件、结构化值、越界、递归、异常和源码／步数／数据规模限制；`tests/unit/agents/tools/test_programmatic_runtime.py` 与 dispatch 用例合计 36 项通过。Windows 发行环境未实测；进程终止场景不适用该无子进程实现，仍需核验发行包中的 Python 依赖与取消收尾。
- [x] 2.2 在现有工具目录注册可独立关闭的 `run_code`。接通 `call` 与 `parallel`，复用命名、渐进查找、冻结目录和真实扩展信封。核对未使用时无运行进程、无全量 SDK 或长提示注入。
- [x] 2.3 复用公共派发与结果处理。覆盖禁用工具、调用前撤权、换实例、跨 Gateway 同名目标、MCP 参数错误、无窗口执行、显式 LangChain 策略及默认无人点击续跑。核验拒绝项实际执行次数为零。**`tests/unit/agents/tools/test_programmatic_dispatch.py` 走实际 extension invoker 与 `AgentToolNode`，覆盖封存 MCP 连接换代拒绝改投、alpha/beta Gateway 各自的同名 search 目标、MCP 参数错误零进入目标、显式确认策略零执行及无确认策略直接执行；该文件 23 项通过。默认无人点击续跑由真实手工 SSE 证据 `out/tests/temp/2026/12/29/pending_thread_recovery/artifacts/ptc-reverify.log` 覆盖。**
- [x] 2.4 在同一执行内验证超过 10 项安全读取、不同完成顺序、局部失败与单槽调度。检查未知效果、同资源多路径、两个编排与普通调用竞争、读写依赖和写入串行。**共享 dispatch boundary 的现有读并发、写独占及父调用竞争用例保留；专属 dispatch 单测新增两个编排并发写同一文件，分别经工作区相对路径和规范 `backyard://` URI 调用真实 `WorkspaceService`，owner 回执均规范到同一 URI，跨编排最大重叠数为 1。未知效果仍按未声明并行安全的写入顺序派发。该文件 23 项通过。动态 MCP 信封未声明安全并发，仍按顺序派发。**
- [x] 2.5 将子调用身份、事件、结果或引用、回执与取消接入原工具及持久化边界。核对同参两次、跨轮同名、单项取消、父暂停／中断、结果截断、敏感字段、混合图片及 Fork 历史。确认 Provider 配对只有原父调用和结果。**单测覆盖子操作身份和事件、设置回执脱敏、混合媒体裁剪、单项取消、父中断后所有已启动并行子项终态、顺序子调用间暂停门、相同参数重复调用和跨轮复用父 tool_call_id 时身份区分；runtime 单测覆盖结果累计大小上限。真实 Gateway/Backend Fork 回归通过：子 Thread 下一次真实模型请求只含原 run_code 父调用和一个匹配结果，未将子调用合成为 Provider 调用。真实强退三场景核对原父调用、7 个子调用及相同 operation_id 的设置回执。MCP 子操作取消后保留 reconcile_required、父资格绑定和拒绝零执行另有单测。**

## 3. 手工 SSE 验收和故障复核

- [x] 3.1 复用现有回放装具，只手写模型 SSE。真实 Workbench → Gateway → Backend → 工具，分片发送一次 `run_code`，使用本次实际返回的 ID 完成设置查询、同源分批草稿、分页读取、完整预览、结构化条件判断和提交。检查下一次模型实收、配置回读、提交前零写入、最终恰好一次写入和原工具展示。
- [x] 3.2 同一场景覆盖差异不符主动放弃、修订过期、基线冲突、预览替换、跨执行引用、撤权、延迟生效和响应丢失。检查提交前、受理后及父结果发布前的进程中断，重启只对账，不重放程序和后续步骤，不重复写入。
- [x] 3.3 比较普通入口和编排的实际模型请求数、业务调用数、原始时延、响应字节、峰值资源和回收结果。按现有预算核验普通路径首次和至少 20 次暖读，记录规模、p95、最大值、request_id、SSE 资产来源及未验证范围。超限沿原样本归因，不放宽标准。
- [x] 3.4 更新实际工具说明、按需示例与相关指引，运行受影响的静态检查、隔离回归和三个提案的严格校验。按实测结果更新清单，标明手工 SSE 未覆盖的真实模型选择行为。


根工作区 `33ebd65de` 加未提交改动。验收用例在 `tests/integration/clients/web/`，证据在 `out/tests/integration/clients/web/<用例>/runs/`。

- `test_programmatic_settings_sse/run-0c174d8308c0` 通过。普通入口 4 次模型请求，编排 2 次。7 个子操作只产生一个与父调用配对的模型工具结果。真实配置来源修订增加 1。只替换模型 SSE，未验证线上模型选择。
- 本轮 `run-31975a061a05` 的浏览器业务阶段完整通过：普通入口 4 次模型请求／3 个工具行，PTC 2 次模型请求／7 个子调用；屏障时来源 `layer_revision=2`、source writes=0，提交后 source edit=1。Python 收尾只因 Chromium CDP 未提供 `residentMemory` 而未通过，已将采样改为按 CDP PID 读取进程 RSS。首次读取 214064 字节、122ms；20 次暖读均 214064 字节，21 个 request_id 唯一，p50=74.6ms、p95/max=3146.7ms。当前暖读样本超过交互预算 p95≤500ms、单次≤1500ms，保留该次失败样本，与下面的两次复验分开报告。模型 SSE 使用本地手写 `browser-chat-tool-loop-stub`，没有验证真实模型是否会选择编排。
- `test_programmatic_settings_faults/run-5eea062e185c` 通过。核对 14 次实际模型请求。覆盖差异不符主动放弃、旧修订、替换预览、跨执行引用、其他窗口保存与同一程序内提交前撤权。拒绝后配置源没有额外修改。
- Linux 解释器 17 项测试通过，包含非法语法零派发、累计数据限额和取消。使用内置 AST 和白名单解释，无额外运行进程。未在 Windows 发行环境复测。

- `test_programmatic_settings_faults/run-693aee839f1a` 通过，8 个场景、19 次实际模型请求。受理后真实断开测试控制连接，调用方沿原操作查询保存回执，提交一次、来源修订增一。新方案本轮未切换，下一轮请求收到新模型名。另 6 项拒绝与放弃均无额外写入。
- `test_programmatic_settings_restart/run-76bc7bc33f8c` 三项通过。依次在提交前、已受理、父结果发布前强退隔离 Backend，来源修订增量为 0、1、1，重启后只有原父调用的一条结果。每个场景原始派发均为 7 次，原设置操作回执依次为 unknown、active、active。

- `run-daa912c6923a` 复测，普通入口 11231.6 ms、编排 5281 ms。读取 214064 字节，首次 149.8 ms，20 次暖读 p50／p95／最大值分别为 79、193.3、296.2 ms，21 个请求 ID 不重复。Chromium 进程 RSS 采样峰值 1281306624 字节，退出后已回收。此前一次超限未能单独归因，未修改预算。
- `run-761f7aef2511` 在实际工作台重跑 SSE、冲突和强退五项通过。普通模型 4 请求、3 业务调用、10369.6 ms，编排 2 请求、7 子调用、5529.6 ms。首次读取 214062 字节、170.6 ms，暖读 20 次 p50／p95／最大值 79.4、126、208.8 ms。提交前阻塞点零写入，成功一次写入，三次强退分别 0、1、1 次，未重跑。请求 ID、逐次字节及时序见 `test_programmatic_settings_sse/runs/run-761f7aef2511/nodes/node-0176f50faf56/artifacts/` 的 `browser-result.json` 和 `tool-comparison.json`。模型上游均为手写 SSE。
- `run-ee8ae04229dc` 在原工作台完成五项手工 SSE 复验，详见 `out/tests/temp/2026/12/29/pending_thread_recovery/artifacts/wb-receipt-final.log`。普通路径 4 次模型请求、3 次业务调用，用时 10923.4 ms。编排 2 次模型请求、7 个子调用，用时 5404.5 ms。屏障时零写入，提交一次，三处强退分别写入 0、1、1 次。首次读 214064 B、79.4 ms，20 次暖读 p50、p95、最大值分别为 83.2、179.7、201.6 ms，21 个请求 ID 唯一。Chromium 采样峰值 RSS 1298657280 B，退出后已回收。该耗时只反映手写 SSE 装具，未测线上模型选择与时延。
- 同一未结子调用记录保存设置原目标、操作 ID 及收到的精简回执，不保存程序、预览、配置值和凭据。原 owner 核验远端来源、安装或重启。卸载无可归因回执时保留未知。直接与扩展调用、真实 SQLite 重开、断连及目标隔离分别见 `ptc-verified-unit-2.log` 的 171 项和 `relay-receipt-2.log` 的双 Gateway 回归。工具说明和按需示例位于 `app/agents/tools/programmatic.py` 与 `resources/skills/backyard-settings/SKILL.md`。Ruff、协议生成一致性和四个提案的严格校验通过。
- 解释器复审先用 `ptc-evaluation-before.log` 复现非法写目标未提前拒绝及切片失败。预检现拒绝下标赋值、字典展开和非 JSON 字面量。字典按键、值逐项求值，切片按序列原语义执行。设置、消息流、派发与解释器回归合计 178 项通过，见 `ptc-order-final.log`。
- `wb-ptc-order-final.log` 五项通过。手工 SSE 最新同组记录为 `test_programmatic_settings_{sse,faults,restart}/runs/run-642115831c5b`。普通路径 4 次模型请求、3 次业务调用，9452.8 ms。编排 2 次模型请求、7 个子调用，5530.9 ms。动态预览提交前零写，成功一次，提交前、已受理以及父结果发布前强退重开各写 0、1、1 次。首次读取 214064 B、198.1 ms，20 次暖读 p50、p95、最大值为 67.5、128.7、160.6 ms。Chromium 采样峰值 RSS 1271681024 B，关闭成功。可在 SSE 的 `nodes/node-0176f50faf56/artifacts/` 查看 `tool-comparison.json` 与 `browser-result.json`。仅验证手写模型响应下的行为。
