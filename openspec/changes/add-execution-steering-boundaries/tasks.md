## 0. 先修通普通队列的同一纵向链路

- [x] 0.1 拆开 `_ensure_pending_loaded` 的查询装载、启动恢复和派发职责；迁齐 Job／pending 查询、变更准备、新输入、显式恢复及执行终态调用方。GET 和修改准备不再伪造 idle；原准入事务在现有队列记录冻结 idle_eligible，移除入口临时 allow_idle 授权，恢复沿用原资格并核当前前序终态；策略修改／撤回后由原派发临界区按当前最近执行事实重评，拒绝过期快照及迟到旧终态，不依赖后续 GET。启动恢复保留原策略／暂停门和已领取未启动记录，不增加执行重试机制。
- [x] 0.2 统一公开 pending 展示出口与执行原文读取职责；迁齐 Session／Thread／main-thread、修改回执、`_load_pending_records` 及启动恢复，删除混用 project／display 分支，复用现有内部消息展示规则，不由前端过滤原文。
- [x] 0.3 策略请求改为必填目标 Thread／expected_thread_revision；迁齐 DTO、API、SDK、生成类型和前端调用，删除策略的 aggregate CAS。controller 到 HTTP 只传递一次匹配目标范围的最终快照，客户端成功直用回执、失败按原规则对账；撤回沿原消息引用解析目标，保留真正 Session 清空及聚合水位用途。

本节先作为独立队列实现批次完成并验证，再接入 steer。活动队列保持简单读取和遍历，不做专项摘要查询、索引、锁拆分、容量限制或校验时机调整。Job 释放不属于本变更任务，留待独立变更，不扩展本次验收范围。

## 1. 贯通输入身份与原持久 owner

- [x] 1.1 按 design 命名表全仓梳理声明、直接／间接调用、序列化、配置、SDK、脚本、当前文档、active spec 和测试；同步主 FIFO Purpose 的 Thread／durable claim 合同，移除当前规范的合并 steering Job 语义，将分支 continue/resume 的新 Turn 约束限定于普通发送，显式 steer 不创建或恢复执行；核对本变更全部 capability delta 的合并结果及存储／恢复／历史／fork 与原 storage owner 的当前格式闸门；核实各 owner 支持来源／目标版本并记录 release 缺口，排除参考仓库、vendored 源码及归档历史。
- [x] 1.2 将普通调度统一为 QueueDispatchPolicy／QueueDispatchBoundary 与 queue_dispatch 字段；after_turn→after_execution、after_interrupt→after_execution_interrupt，边界独立为 idle／execution_finished／execution_interrupted；迁齐 API／DTO／生成协议及实际消费者。rollout 目标35覆盖队列／wakeup，SessionControlStore目标21覆盖通信列；新库使用当前结构，保留历史迁移 SQL、目标版本及离线入口的历史结构，不自动迁移开发中间库。冻结 pending v5 来源 DTO 与真实输入装具，核对原启动调用和目标合同，不继承当前 DTO 或把新字段冒充 v5；启动只检查旧输入，不隐式执行离线导入，未登记的目标转换在写入前明确拒绝并保留原件，不新增猜测映射。默认策略沿原浏览器展示设置 reader／writer 和声明改名、校验；保留原记录及其它设置，不将其迁入 Gateway 配置，不机械升级未含该字段的 JSONC 域。
- [x] 1.3 物理删除 after_tool_result、tool_result_available、无效工具边界通知／回退／等待文案；重命名 notify_boundary、调度入口及对应展示／轮换函数，移除第三个策略按钮，不保留旧别名或 forwarding wrapper。
- [x] 1.4 沿终端完成通知纵向链统一 TerminalSteeringService、claim／finish 方法、JS 状态、辅助路由、SQLite owner、装配／恢复及测试为 completion notification 命名，保持原通知行为，移除旧接口。
- [x] 1.5 在原 Thread 输入调度及 rollout SQLite owner 中实现 steer 引用、稳定操作幂等、pending／applied／not_applied 投影；复用 user_input／turn_member、原附件准入及提交类型；迁齐附件 pin 的接收结算／冷恢复，以原 steer 消息事实保护已接受附件，不新增 Turn／Job／execution、scope、正文副本或第二队列；补充引用不参加普通队列派发、重排或 Job 计数。
- [x] 1.6 提供精确 execution 的 POST 接收及 GET 操作对账；重复操作先核原事实与载荷，新操作在附件准备完成后的实际接受边界重核原目标及普通队首，不改投后继执行；相同重试即使目标已终态也返回原事实，身份载荷冲突明确报错。

## 2. 实现生成抢占与整批收尾

- [x] 2.1 在原执行 owner 中串联 steer 接受、模型响应结算、工具整批准入及无工具响应自然结束的有序转换；最终业务校验后的执行结束不得越过仍 pending 的已接受输入；迁齐模型响应已成功结算但 execution 未结束的间隙，保持原调用事实、不补造 model.failed。保留批内并发，移除本链路对“一个工具返回就能注入”的误判。
- [x] 2.2 为 model call 接入专用 steer 取消：关闭实际 HTTP 响应并终止模型重试等待，只收尾旧调用及其 draft，以新 model_call_id／assembly 继续；原 Job／execution／Turn／TurnStream 保持活动。统一 model.failed 的 steer 局部闭合在事件／snapshot／前端中的投影，不污染整轮 failure；准备中未 started 不伪造流式调用，已闭合旧调用的迟到 delta／发送任务不能进入新调用。不吞真实错误，不漏监听前到达的输入。
- [x] 2.3 每个新封存 assembly 至多首次采用一条输入；原 seal 事务核对目标／候选／view 及最终 included 输入引用后提交首次引用与 applied，准备不提前发布全局选集，候选自身及准备前已知 pending 不得导致反复自取消，重复／迟到通知不抢占已采用它的调用；原 fence／admission／acceptance 冻结选集不变，仅已应用非 root 输入可进入发送选集，pending／not_applied 在后续执行、恢复及 fork 中也保持排除。按原路径结算被抢占的未发送 assembly 和截断输出，沿原选集保持截断输出在后续请求／恢复／fork 中排除，不改已提交 item 或 sealed bytes，保持 root、工具结果配对和历史可读。
- [x] 2.4 接通批次全部结果和 checkpoint 收尾后的 steer 消费；等待审批／锁的成员仍按原流程，pause／interrupt／失败／删除先取得控制时不隐式续跑或改绑输入。重启保留原 ready assembly／checkpoint 恢复合同，当前可运行 owner 的旧 pending steer 在原启动收敛为 not_applied，不驱动续跑；applied 保留首次封存关系。fork 导入回执沿原只读历史 binding 保存捕获状态，不参加目标候选、幂等准入或启动结算。

## 3. 接入原 Composer 与同步链路

- [x] 3.1 迁齐后端声明、共享 DTO、客户端 API 和状态消费者，先完成跨层真实类型检查；复用原未确认输入冻结／对账并按操作类型交接，steer 不进入普通发送／队列项镜像，不覆盖新草稿。
- [x] 3.2 在现有 Composer 控制菜单增加“补充当前执行”及不可用原因，展示等待工具／等待应用／已加入请求／未应用；普通队列只显示执行结束后／执行打断后，保持默认普通发送、空输入继续及停止行为。
- [x] 3.3 沿原 Gateway realtime 和 Thread 权威快照同步补充操作回执与旧 draft 结算；提交端消费 POST／原 outbox 对账回执，活动快照只携带尚待应用引用，实时事件交付变化操作的完整回执；单条按操作 revision 合并，只有完整快照推进其覆盖范围水位，不丢弃其它操作或复活旧 pending；断线／已知 pending 缺项时定点对账，不从缺项推断 applied；原初始化、重连和输入变化交接通过有界 Turn 历史同步从未见过 pending 的输入，保留正文窗口和阅读位置，不累计重送、全史扫描或永久缓存；冷读／live 在原 Turn 内保留非 root 输入及状态，不覆盖 root；活动组沿原调用生命周期切换，等待工具只用原已准入批次事实，证据不足显示等待应用，不新增阶段状态、轮询或常驻连接。

## 4. 集中验证与复杂度复审

- [x] 4.1 复用既有受控 HTTP transport、真实 Graph／工具入口，以少量参数化场景覆盖 reasoning／文字／半工具参数抢占、准备未发送、完整响应与批次准入的两种竞态顺序，以及 A 快 B 慢时等待整批；直接核下一次请求、旧调用迟到输出隔离、事件／snapshot 无整轮失败及实际副作用，不锁定 SQL／内部调用次数。
- [x] 4.2 在同一纵向装具覆盖重复提交、多条补充顺序、普通队首冲突、无工具 finalization 竞态及已完成模型仍在校验的间隙、候选自身／重复通知不反复取消、applied 先于 pending 回执、不同操作交错与断线缺项对账、pause／interrupt、Provider 失败、预算遗漏候选及封存前后退出／抢占；核原空闲准入领取前退出／领取恢复、带附件 steer 接收后 pin 结算前退出、两项普通策略及 steer 的区别，未应用输入不泄漏到后续执行／恢复／fork，导入的历史 pending 不被目标启动重新结算或纳入候选；model call interrupted 不关闭 TurnStream、推进等待 execution interrupt 的队首或结清通道来源回复；复用参数化边界场景，不逐 helper 增设测试。
- [x] 4.3 经真实 Workbench→Gateway→workspace 验证菜单、草稿、历史／live 收尾及重连；使用两个独立浏览器上下文核同步和单端关闭，包括接受后迅速应用、观察端离线期间接受并结算而未曾观察到 pending 的输入，确认原窗口及阅读位置保持；不以健康接口或 helper 替代验收。
- [x] 4.4 复用上述场景记录完整响应、真实 UI 交接时序、request_id 及外部等待；回执 GET 沿用主规范适用的暖读预算与采样规则，不将暖读阈值套到 steer POST／UI，不新增性能门槛或生产监控。
- [x] 4.5 所有测试采用进程外超时与内存保护、正式同名隔离目录并保留命令／源码指纹／原始输出／退出码；完成相关静态分析、真实前端类型检查和 `bun run --cwd src/clients/web build`，如实登记未验证范围。
- [x] 4.6 对普通调度与终端完成通知各跑原受影响入口的少量定向回归，检查请求／快照／浏览器展示设置序列化和冷恢复；旧字段／枚举明确拒绝且原记录保留，不能为通过测试保留别名。
- [x] 4.7 第0节完成后复用原队列装具和少量输入，定向核验查询不派发、内部展示安全、Thread 版本隔离、成功直用目标快照及原恢复／失败对账行为；不增加队列压力基准或绑定 SQL 次数的测试。
- [x] 4.8 从原批次结构重新推导最小实现，清理重复状态、包装器、兼容分支、死代码和冗余测试；核实只取消 model call、单一输入 owner、原身份不变。复查命名表旧词在受维护生产源码和当前协议中无有效入口，仅允许历史解释／支持来源迁移保留；完成 OpenSpec 严格校验与交付差异检查。

验证证据保存在 `out/tests/temp/2026/11/26/execution-steering-implementation/artifacts/`，包含命令、源码指纹、原始输出及退出码。集中复审修复了未发送 assembly 误更新不存在的 ModelCall，以及 rewind 重新选入被截断正文的问题；真实 transport／Graph、重启回执、附件退出、双客户端 Workbench、队列／终端回归、前端类型检查和构建已完成。最终 fork 选集补验及相关 ruff 检查通过；本变更及活跃规范交叉检查未发现剩余 P2 冲突。

扩大回归发现的独立旧分支问题，已按用户随后授权修复：rewind 后补回旧 Turn 时，派生 view 按实际 root membership 分配 Turn 坐标，保留可沿用的稀疏编号，不更改父 view、canonical 字节或 item 偏移。复用原 pruning 用例补验历史顺序、冷读取和旧检查点冻结；检查点语义／坐标24项、checkpoint／steer12项、fork选集1项及三种fork模式的首次Provider准备6项均通过，ruff和差异检查通过。新增证据在 `out/tests/temp/2026/11/26/rewind-turn-order/artifacts/`；原失败和归因证据仍保留。未动态组合验证 fork 目标完整 Backend 启动，不把 owner／Provider准备核验等同于该验收。缺少可核验 release 基线，未操作运行中的 dev／release 数据，也未宣称全仓测试通过。
- [x] 4.9 按用户授权迁移浏览器 views v1→v2 的旧默认策略：原 owner 单事务备份、精确转换和目标校验，验证回滚、重复打开、作用域与其它记录保留，并通过真实工作台确认插件列表及主题选择恢复。

浏览器偏好迁移验收：`out/tests/temp/2026/11/27/ui_queue_policy_migration/artifacts/` 保留原件。6 项迁移测试、17 项偏好／存储回归、5 项数据库生命周期回归和实际 Workbench 类型检查通过。真实 8027 页面从已核实的 v1 记录启动后自动升为 v2，核原值备份、两个 Gateway 的策略映射、其它偏好及草稿保留，Gateway 插件列表可见并能选择 1.0.9 主题，无页面异常。首次构建遇到并发插件页面语法中间态，第二次默认输出遇到语言检测分块不匹配；最终改用本任务独立输出的完整 Web 构建通过，未修改相关业务或构建代码。最小充分复审保持原 versionchange 事务及当前版本单读，不新增迁移调度器、运行时旧字段 fallback 或第二偏好存储。
