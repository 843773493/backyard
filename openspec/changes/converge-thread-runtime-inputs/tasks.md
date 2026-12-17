## 1. 冻结切换边界

- [x] 1.1 从生产入口核对运行时来源的四种意图：独立对话、原执行控制或恢复、纯发布、派生判断。标明每个现存调用方、幂等与权限 owner、真实写入点和直接／间接读方；核对模型检查当前使用的模型方案、工具和确认能力，先解决不能保留的既有契约，不留备选对话发送路径。
- [x] 1.2 核实已验收发布来源与实际受影响的 rollout／任务 Run 格式。在同一切换中保留已有历史原件、封存请求与已登记支持边界；只对已确认来源提供必要的单向升级。以冻结事实区分可安全继续、仅可查看和升级前必须结算的旧无 Turn 执行，不猜补或重放既有工具操作。

## 2. 统一执行与主上下文写入

- [x] 2.1 将持久任务模型检查迁到已有派生提交和统一模型／工具循环：从判断 Thread（含真实空来源）冻结配置、输入、Run/revision、期限和工具授权。用派生身份及注册器的变更通知迁齐 Run 持久引用、公开历史投影、开始前版本校验和终态对账，删除旧 wakeup/主 Job 监听依赖；缺省字段不填假的 Item／Job／Execution。只从成功终态定点读取最终 Model Call 的完成输出，不采纳旧轮正文；保留原决策解析、取消、手动仅检查及正式动作的幂等投递。
- [x] 2.2 在运行时 ingress 明确区分发布、原执行控制和独立任务。独立任务走现有 `task_input`、任务 Turn、共享队列与 append；去掉缺少触发类型时的无 Turn 准入。带 Turn 恢复不重写根；确有明确继续意图且冻结事实完备的旧无 Turn 业务，经正常任务准入关联前序，不迁入旧 admission 或用来源 Thread 猜测输入。仅发布仍不启动模型。
- [x] 2.3 连根移除新运行时的已处理通知选集和专用重建：迁齐领取与直接接收、冻结 metadata、Provider／LangGraph fence、差集、seal、transition owner、恢复／fork／序列化及其测试，不留空字段或 fallback。审查 `test_runtime_notice_consumption.py`：当前写入必须删除前缀、建立消费 epoch 或为 Fork 新写 acceptance 消费证明的断言，由新任务前缀与边界场景取代；保留仍适用的精确冷读、准入完整性和合法重建断言，不为继续生成旧记录保留生产入口。

- [x] 2.4 沿同一 ContextStore 来源 writer 保持打断提醒及自动化仅发布的事务、权限和幂等边界。直接收敛 `rollout_context` 的 `execution_context_selection`，沿实际领取顺序执行队列 fence，移除普通消息后拼提醒及 prefix compiler 按类型移尾。工具预检、seal 和活动恢复投影消费同一选集的有序协议成员；不改变已有冻结 Graph channel。把重试作用域改在登记处，并修正同一 owner 的续写前驱选择：不继承无派发依据的已结束执行控制帧，不改原 seal 或为其开清理 epoch；确定未发出的候选不耗掉跨轮打断提醒。
- [x] 2.5 在现有 Turn anchor resolver 内，按稳定 Item（必要时到 content-part）在冻结 view 的位置及方向确定有序前缀范围。迁齐 reader、工具闭合校验、boundary writer 及 CSM source-cut，删除读方逐条按消息水位过滤和写方寻找最后满足水位成员的两套旧逻辑。先读后写沿现有事务复核传入的原范围，不接受只凭 Turn ID 换算切点；复用现有冲突用例核对拒绝时不创建分支或接受新任务。保留只读 history selector、非消息 header 和冲突规则；不改队列持久化、不增加顺序表、不为定界预读正文。
- [x] 2.6 核对压缩采用、有界 Fork 与普通派生三个现有 owner 的来源选择及投影。在已观察到的断点修正 cut 之后来源误带入、有效保留尾部静默丢失或登记／审计来源被提升的问题，已有 owner 合同满足场景的路径只补断言；不扩大操作范围、不新增扫描、缓存或持久化轨道，不调整压缩策略或复制父执行状态。

## 3. 用已有虚线展示任务输入

- [x] 3.1 复用现有历史和实时 `ContextNotice` 投影，为真实派发的任务根建立同一稳定锚点和安全展示，不再为同一根另造回报卡片或用户气泡。页级只读元数据，按原权限明确操作才读冻结正文；派生、未派发、其它 lineage 和受保护正文不借标记进入主 Transcript。不新增 API、连接或轮询。

## 4. 验收真实链路与开销

- [x] 4.1 复用现有业务入口和确定性流式上游：在普通请求 U1 之后发送真实任务 T，检查未领取根不进入其他请求，任务完成带工具调用／结果后用户发送 U2，直接比较上游实际收到的稳定模型前缀与封存证据：保留原 system／工具字节与 T，补齐工具配对和有效响应后才追加 U2。覆盖普通用户优先／重排、合法重试与显式重建边界、重开后的历史一致性；对照只发布一次不会创建 Turn 或发送模型请求。
- [x] 4.2 经实际持久任务入口在判断 Thread 正忙时提交检查，验证首次冻结范围、工具权限、不重入、受理后中断的恢复、迟到／失效 revision、仅检查和合法 proceed 的区别；同时核对判断与动作 Thread 的主队列、最近主 assembly、CSM 和时间线，证明只有原 Run 和真正派发的任务推进对应事实。复用该装具经真实检查入口验证空判断 Thread（无需先聊天或伪造引用），以及工具中间输出看似有效、终轮没有决定时不投递工作的判别场景。
- [x] 4.3 经实际 Workbench → Gateway → Backend 打开任务所在 Thread，观察首次派发、无输出失败、分页／重开后的虚线位置及去重，验证源入口或正文的授权边界：默认加载、悬停和打开菜单不读取正文，明确查看只定点读一次；受保护输入不可通过详情旁路读取。扩展既有打断续发集成场景：控制旧轮工具完成／取消的时序，分别验证 B 在打断后发送和 B 已接受但在前序打断收敛后才首次领取的情形，直接比对同一次派发的 SQLite 封存顺序、上游实际输入与虚线锚点，要求“有效工具结果 → 打断提醒 → B”；晚到提醒不改写已封存请求。对照自动化仅发布保留原事件／状态规则且不唤醒模型。运行 Web 类型检查及 `bun run --cwd src/clients/web build`。
- [x] 4.4 复用既有历史／标记及前缀 I/O 装具，分别比较两种历史规模：Replay 固定锚点、前缀和依赖而增长切点外历史，验证定界／建分支不枚举无关成员、不读其正文；同 epoch 续写固定新增尾部和待生效来源而增长既有封存前缀，验证选集、闭合和前驱资格不全量扫前缀、不重读旧正文。沿既有预算记录至少 20 个暖样本，并保留规模、p50／p95／max、request_id、命令与真实退出码。保存查询计划及扫描范围或实际 SQLite 工作量、JSONL 读取范围／字节，不能只凭查询次数或时延判通过。实际物化及完整请求编解码／发送开销单列。继续验证 marker 不扫全史、不预取正文，正常领取不读旧通知私有输出；不另建压测套件，使用隔离目录及进程外超时／内存保护。
  - Replay 原件 `out/tests/integration/backend/sessions/test_thread_runtime_runner/runs/run-f63d41f33fc8/`。新增 0／6 个后继 Turn，各 20 个暖样本，定界与受理均只读 18,138 B，切点外正文及建分支正文均为 0 B，公开受理的 SQLite VM 计数为 115,380／118,570。后台重建独立计量，分别读 118,117／206,962 B，封存请求均为 60,151 B。TODO：进一步将 Replay 后新 epoch 的旧 assembly 完整性检查限定到重建所需范围。
  - 同 epoch 续写原件 `out/tests/integration/backend/sessions/rollout_context/test_runtime_notice_consumption/artifacts/2026/12/05/run-230e560ccaeb/`。每种规模各 20 个样本，记录选集、前驱资格、闭合、读取范围、查询计划、时延和独立请求物化。相同运行的真实 Gateway／Backend／SDK HTTP 记录在 `test_source_closure/runs/run-230e560ccaeb/`，实际工具循环和跨 Turn 均复用同 epoch 前缀。Graph 载体的独立完整性核对单列，通常在封存时检查一次，实测工具循环和跨 Turn 各读取 5,894 B，跨 Turn 的这部分属于旧工具组。启用 model-call 资源时，跨 Registry 等待的边界仍会复核。
  - 命令、源码指纹和退出码在 `out/tests/temp/2026/12/05/openspec_completion/artifacts/` 的 `context-replay-stages-02.log` 和 `context-final-wire-03.log`。同批验证 marker 元数据定点读取且不预取正文、领取和恢复不读取历史通知的私有输出。
- [x] 4.5 补齐下列定向回归。优先扩展已有 fixture 和产品入口；强制交错用现有屏障，不用固定 sleep 猜时序，不给每种控制文案或 Provider 克隆一份 E2E。旧断言只在其锁定已废止的新写入行为时替换；受支持旧证据的精确冷读、现有协议、隔离和 I/O 断言继续保留。

| 现有测试支点 | 当前缺口及最小验收 |
| --- | --- |
| `test_thread_runtime_runner.py::test_real_http_queued_child_turn_is_readable_and_fenced_from_active_execution`；`fork/test_thread_rewind.py::test_main_regenerate_preserves_child_storage_request_and_restart` | 前者制造交错但没 Replay，后者 Replay 但输入依次完成。沿真实消息、队列和 Replay API 串起一例：保留 B 已持久化但未进入 A 真实请求的断言，并证明 A 的结果消息编号大于 B 根、在有效顺序中却先于 B。Replay B 时对照读出的有序前缀、分支成员和实际上游请求：精确保留 A 的调用、结果及有效收尾，排除旧 B 与其后缀，替换根仅出现一次。复用打断续发场景核对已实际位于 B 根前的 R 仍在前缀且只一次；切点后 delta 不从旧 lineage 复活（不限制合法 source restore），旧 seal 不变。不另跑一份浏览器 Replay。 |
| `test_runtime_source_pipeline.py::test_h3_four_retries_share_one_real_execution`；`test_e07_job_timeout_entry_publishes_pending_source_for_next_real_turn` | 保留正常重试的同 execution、wire 前缀、冷读及幂等断言；用请求资格替代旧 scope 断言。在同一装具卡住 seal 已提交但 Provider 未获发送的窗口，取消原执行再发送 B；证明旧 seal 仍可读、B 的 wire／seal 没借前缀补发，无清理 epoch。用同一屏障对照跨轮提醒：承接请求确定未发出不耗掉提醒；下一个合法请求带上一次，虚线只对应实际派发。不为四种重试类型各造用例。 |
| `test_runtime_source_pipeline.py::test_execution_steer_waits_for_entire_tool_batch`；`test_tool_protocol_boundary.py::test_parallel_tools_keep_exact_safe_cutoffs_and_neighbors` | 现有整批测试在实请求只数结果和检查 steer 文本，单元测试只查合法切点。用既有整批屏障加强真实请求的调用 ID／结果 ID、先后及 steer 位置断言；中间态不发新请求，取消不应用旧 steer。对照一次活动恢复取得的共用成员与封存、实请求顺序，不要求 Graph raw channel 包含 Provider 专用来源。已有完整／不完整闭合、拒绝不改旧 view 的用例原样保留，并与 4.3 共用打断场景的证据。 |
| `rollout_context/test_derived_execution_preparation.py::test_public_freeze_selects_ready_once_and_preserves_prefix_tail_and_concurrent_retry` | 现有测试阻止“受理后追加”，未覆盖“受理前，父较新的 seal 已有晚于所选切点的来源”。用真实来源 writer 和派生提交覆盖一个显式旧范围；核对晚到 delta／事件正文未进入 wire，合法来源仍按顺序，原派生输入、root／ToolSet 的可复用部分及父主状态不被改写。 |
| `fork/test_compacted_prefix.py::test_compacted_prefix_keeps_effective_and_display_orders` 及既有候选／采用和 Fork I/O 用例 | 现有真实压缩＋Fork 主要验证普通问答和摘要。用一组可辨识来源扩展：候选覆盖外的有效提醒在采用后首请求仍按原位置出现，覆盖和上一 seal 不变；用同一历史的有界 Fork 验证范围内已生效来源可继承，未生效控制和切点外来源不进目标首请求。断言身份、实际位置和资格，不仅对照同一 SQL 的成员集合；复用既有非全量正文读取证明，不重跑整套 Fork 模式矩阵。 |

## 5. 请求阶段命名

- [x] 5.1 迁齐内存准备／原 seal 复用、已封存待派发 payload 和草稿预期 revision 的内部名称及调用方。复用封存冲突与原 seal 重试用例，核对同一次请求的草稿、封存、领取和实际派发依据继续各自成立。
