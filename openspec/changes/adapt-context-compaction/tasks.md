## 1. 收敛工作区设置与请求采用

- [x] 1.1 核对已实施的模型方案及派生执行合同，确认实际调用收口、现有 `next_request` 路径、WS 状态及 CSM owner。检查发布记录、有效 Workspace JSONC／快照和已验收迁移链，登记可证明的来源与实际变更，按版本约定处理。当前正式发布登记为空，Workspace 当前合同升为 v6；保留已冻结旧迁移，不为未验收 v5 开发数据新增兼容。
- [x] 1.2 同步 Workspace 默认值、schema、示例、读取和设置。只公开可选 `apply_fraction`，保留继承、自动开关与手动入口。迁齐状态消费者和测试，删除 `apply_policy`、旧配置比例及 Thread 内存单向降档，不保留两种自动采用模式。
- [x] 1.3 在真实模型准备末端复用首个安全边界采用，并保留原 CSM／rollout CAS、封存、幂等和来源读取。对正常续跑、无 Turn 执行、工具循环、手动、fork 后首发、消息注入和小窗口回退使用同一准备行为，保持已接受输入和在途请求。

## 2. 核实摘要端输入和输出

- [x] 2.1 沿原摘要 handler 和模型方案路由确定各成员的真实协议、已验证参数映射、完整输入及独立规划预留。处理 16k／32k／64k 档位、较小可信上限、未知限制和可见摘要软目标。核实真实请求省略或发送输出字段时的行为，普通模型请求参数保持。
- [x] 2.2 将同一合同用于块和合并的规划、封存、模型 fallback 和结果校验。只有完整覆盖及可用正文才发布候选；截断、超限和容量不适配沿已有期限、次数和失败裁决。维持已成功块、来源覆盖及前台重新模拟。

## 3. 本地学习与目录采用

- [x] 3.1 从现有请求／摘要／采用结算点读取活跃及增长、首个切换后的重发尾部、可用 cache usage、摘要输出和完成原因。按真实端点、阶段与代际聚合，使用唯一结算身份、有限写入和现有维护，不在常规请求扫描历史。
- [x] 3.2 实现准备线与输出档位的独立有界调整、工作区持久化及不可变策略快照。核对重启、端点变更、稀疏会话、外部失败、失败诊断及原任务不变等边界。
- [x] 3.3 提供一个目录格式及内置快照，实现受信来源的主动获取、同合同校验、预览确认、原子采用、恢复内置。按稳定身份和真实部署匹配，沿现有设置范围及权限，复用统一实时入口。确认未配置远端时可完整离线运行，且拉取不传本地业务数据。

- [x] 3.4 收紧采集和运行状态边界：复用原请求／提交／摘要／采用接口，按稳定预算观察、摘要任务和学习周期组合状态，移除集中 scope 中跨职责的直接修改与重复计算。保持原策略 owner、有限写入队列和存储链，不引入采集框架或另一套投影、模型发送及业务账本。稳定提交评估沿原 Thread 生命周期合并执行，不影响原业务错误传播。

3.1／3.2／3.4 的实现与单元证据：策略学习、持久化、不可变发布仍集中在唯一 workspace policy owner；准备 scope 已按稳定预算观察、摘要任务和学习周期组合，稳定提交只复用一个 worker；观测 writer 每批至多 32 条，每条只结算一次，单条失败报告后继续且不重新入队。在途摘要冻结创建时的策略快照，后续更新只供下一代使用。受影响的 runtime、writer 与 learning 单元组合共 28 项通过，真实模型调用结算组合另有 76 项通过。

## 4. 验收与收敛

- [x] 4.1 用真实 Gateway／Backend 和手工可控的上游流式装具验证后台生成时继续发送、ready 后第一个安全 seal、竞争时的新增尾部、手动及自动关闭、实际缩窗回退、分块覆盖和明确输出耗尽。核对实际发送体、CSM／rollout、请求身份和输出参数。对比有缓存读数和无读数两种调用，保存重复尾部与观测的原始证据。
- [x] 4.2 复用同一流式装具验证工作负载资格、双向调整、实际备用与同名端点隔离及重启恢复。真实 Workbench 设置验证继承、目录预览／采用／恢复、显式值优先、无匹配、非法或不可达目录。通过独立客户端或现有多端装具确认更新沿统一入口，空闲无新增业务轮询。
- [x] 4.3 使用已有 50k／100k 语义 Item 历史装具，各采集 20 个独立可比样本，计至完整可派发 seal，验证 p95≤500ms、max≤1500ms。记录原始样本、数据规模、请求封存身份与读取范围，外部等待和冷读单列。该计时在进程内由模型准备入口开始，样本以 `assembly_id` 和 `request_hash` 关联封存。
- [x] 4.4 沿真实请求及摘要入口核对调用与采集边界：连续稳定提交只合并评估、摘要内部输出不触发嵌套压缩、观测失败不重发且原业务错误仍传播、重复结算不重复学习、策略更新不改变在途计划。覆盖分块／合并、回退和失败重试的共享计数及期限耗尽，核对真实派发次数；关闭／换代不留下观察任务或提交过期结果。复用现有装具，不另建模型实现。
- [x] 4.5 设置暖读计至完整响应／可操作 UI。保留原始样本、数据规模、p95／max、request_id、命令、源码指纹和退出码。完成受影响静态检查、前端类型检查和 Web 构建，复审单链路及重复状态。

本轮验证证据：`out/tests/temp/2026/11/30/adapt_context_compaction/artifacts/` 中 `generation-04.log`（37 项）、`generation-limits-07.log`（最新 10 项）、`provider-budget-05.log`（98 项）均退出 0。最新档位集成核对真实 SDK 派发与 seal 的 16k、较小 8k、无显式输出字段及未知限制，原普通模型不变；截断正文不得发布。`tail-evidence-03.log`（29 项）验证封存尾部来源、去重和 unknown，`assets-tools-01.log`（45 项）验证共用响应资产及工具合同。`preparation-03.log`（25 项）与 `preparation-limits-05.log`（38 项）补齐真实 CSM／rollout、竞争尾部、实际缩窗 fallback 和容量边界。学习闭环与性能验收仍由第 4 节登记，局部通过不代替其完成。

4.1 的真实产品证据：`workbench-cache-07.log` 通过 cache-known／cache-unknown 两个参数实例（2 项，502.71 秒，退出 0），测试起止生产源码指纹一致，两份浏览器结果均为 `phase=complete` 且 `pageErrors=[]`。真实 Gateway／Workbench 与可控 model-stream 覆盖后台摘要阻塞时主对话继续、ready 后首个安全请求采用、竞争新增尾部在实际发送体中各保留一次、自动关闭后仍可手动生成并采用，以及容量拒绝在派发前透明失败。原始观测分别记录重复尾部 2662 tokens；有缓存读数为 `24000/1000 → 600/2000`、摘要 `6000/100`，无读数实例对应字段保持 `null`。浏览器结果、模型请求、CSM／rollout 和观测 JSON 保存在 `out/tests/integration/clients/web/itemized_context/test_compaction_derived_execution/runs/run-84b29e6afbda/`；分块／合并、输出档位及明确耗尽拒绝由上述 preparation／generation 组合补齐。

初次热采用性能测试 `run-a713445acec6` 各 20 次独立 SDK 生成后采用，50k 历史 p95=1889.89ms、max=7285.83ms，100k 历史 p95=1353.44ms、max=7889.64ms，退出 1。追加阶段测量 `run-c0a89d10764e` 的 50k／20 样本 p95=1411.14ms、max=1722.97ms，同样退出 1，源码前后指纹一致。阶段记录显示三次完整准备及五次 canonical 边界读取，部分长尾位于采用 checkpoint。原始 JSON 位于 `out/tests/integration/backend/sessions/rollout_context/test_compaction_preparation_performance/artifacts/2026/11/30/`。

用户确认将 4.3 的热采用延迟延期为 TODO。采用链由三次准备收敛为两次后，`run-a9236e2c3df4` 在 50k／100k 物理历史上各采集 20 个样本，p95 为 739.70／689.19ms，最大值为 987.29／709.06ms。同步采用复用 locator 与正文校验作用域后，重测 `run-f5fb9632a4ba`（`3d6892ff2`，退出 1），两组各 20 个独立样本，p50／p95／max 分别为 496.79／558.50／581.52ms 和 604.44／948.67／1535.79ms。两组均完成真实摘要生成和主请求封存，每次正文读取至多 7 个 Item，源码指纹前后一致。冷读为 28.23／46.33ms，摘要生成等待为 1100.95／1160.01ms，均单列。原始样本、封存身份、读取范围及指纹位于 `out/tests/integration/backend/sessions/rollout_context/test_compaction_preparation_performance/artifacts/2026/12/05/run-f5fb9632a4ba/`，命令及退出码见 `out/tests/temp/2026/12/05/openspec_completion/artifacts/compaction-performance-corrected.log`。

4.3 最终验收 `run-1843cc6f86a4`（退出 0）：SQLite v39 用无 Turn Item 的部分索引限定执行查找，同次准备复用已校验前驱和候选结果。50k／100k 各 20 次生成并采用，p50／p95／max 分别为 415.13／475.85／500.68ms 和 403.85／474.60／519.78ms。单次正文读取至多 7 个 Item，SQLite VM 计数低于 88,000 步。冷读为 30.50／41.50ms，摘要等待为 1255.07／982.96ms，均单列。上一轮 `run-3c0ec91c93bc` 的 100k p95 为 536.01ms，长样本耗时集中在 checkpoint 写入和封存。两轮原始数据及源码指纹位于 `out/tests/integration/backend/sessions/rollout_context/test_compaction_preparation_performance/artifacts/2026/12/05/`，命令和退出码见 `out/tests/temp/2026/12/05/openspec_completion/artifacts/compaction-performance-v39-0{1,2}.log`。v38→v39 的停写备份、中断续跑和显式回退由 `compaction-index-v39-startup-02.log` 验证，历史续写、实际缩窗回退与完整复制由同目录 `compaction-index-v39-regressions-03.log`、`compaction-index-v39-epoch-copy-01.log` 验证。

目录与设置暖读验收通过：真实 Gateway、托管 Backend、离线与受信 HTTPS 目录的 Workbench 用例 `run-373418ba3be1` 退出 0。两个独立浏览器上下文均显示显式值优先，目录预览、采用、无匹配、无效／不可达及恢复均通过；同一客户端同目标共享一条配置订阅，关闭一端后另一端仍可采用，稳定空闲窗口内业务 HTTP 和订阅重建均为 0。HTTPS 请求收据验证无本地凭据或业务正文。设置状态暖读 20 次的 p95／最大值为 33.70／39.20ms，首次完整响应为 24.10ms，两端首次目录控件可操作为 2238／1015ms。处于 7 个可验证端点、4 个受信来源的单工作区，原始样本、request_id、源码指纹与退出阶段在 `out/tests/integration/clients/web/test_compaction_policy_catalog/runs/run-373418ba3be1/`。

4.2／4.4 的执行证据位于 `out/tests/integration/backend/sessions/rollout_context/test_compaction_policy_learning/runs/`。`run-71c0b97394d1` 和恢复档定向复验 `run-ee6d87dd7b07` 验证工作负载资格及档位调整。`run-81848047eb65` 验证真实备用端点、同名隔离、重启和实际工具终态观察，两个回复 sink 只派发一次摘要。`run-60ba8e0c243b` 验证封存的来源增量。`out/tests/temp/2026/11/30/openspec_completion/artifacts/` 中 `compaction-lifecycle-01.log`（23 项）覆盖冻结快照、合并评估和关闭换代，`compaction-owner-01.log`（34 项）覆盖重复结算幂等。`adapt_context_compaction/artifacts/` 下的生成、准备和调用结算日志记录计数、期限、非递归、迟到发布及观测失败传播。静态验证与 Workbench 构建记录在 `openspec_completion/artifacts/`，真实构建对应 `build02`，类型检查为 `typecheck-02.log`。
