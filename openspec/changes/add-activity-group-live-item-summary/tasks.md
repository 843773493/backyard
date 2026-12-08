## 1. 入口核对与合同

- [x] 1.1 核对根 worktree 和相关目录约束，枚举工具声明／目录、invoker target binding、block／attempt lifecycle、stream snapshot、恢复／历史、前端投影和组摘要消费者；按 design 的 owner 表划界，禁止 Gateway 接管会话／Item 逻辑、禁止新增活动注册表或展示恢复通道；保留并发改动，不将未验收开发数据视为迁移输入。
- [x] 1.2 在原工具 UI 元数据和 Item／stream 合同定义可选 `ui.activity.running` 与 `activity_timing.elapsed_ms`；原 started_seq／started_at 不在计时块重复声明，不增加采样时间戳或版本合同。明确真实顺序、起止、未知时间及目标身份，保留 source.elapsed_ms、工具区间和过程 duration_ms 原语义，允许展示耗时暂缺。
- [x] 1.3 沿现有配置 schema、typed DTO、protobuf／JSON 与 SDK 生成链迁齐声明和消费者，不手改生成产物、不预造版本迁移或新增独立查询接口；跨层签名完成后优先真实类型核验。

## 2. 工具贡献与实际目标文案

- [x] 2.1 内置／纯自定义沿原声明接入 UI；插件沿既有 `plugins[].contributes.services[].ui.tools.<tool_id>.activity.running` 声明，迁齐受影响原 schema、PluginServiceContribution、SDK 类型和绑定交接 DTO／proto。唯一交付点为原 refresh 请求／回执：workspace_lifecycle._start_mcp 和原配置交接消费者明确交付当前已提交 bindings，Gateway 从原已安装声明 owner 投影精确绑定的可选服务 UI，Backend 供原目录／适配器使用。静态 UI 不依赖 waiting／ready 或运行 revision，缺值／旧绑定才用通用文案；不改 PluginBinding 身份，不增加查询、缓存、订阅、重试或等待 ready，SDK 不重复注册文案，未关联合法条目不影响执行。
- [x] 2.2 原注册对象／工具定义以可选内存展示属性供原目录 DTO、前端镜像和调用摘要消费；不进入 ToolMetadata、模型 description／参数 schema、执行冻结 resource_payload／contract_payload、activation 正文或其 revision。沿原声明／服务元数据加载和目录刷新取得 UI，不构建 Graph、模型或第二目录，不新增展示 facet、UI 缓存／版本、watcher 或即时刷新流程。
- [x] 2.3 固定扩展调用沿已解析的实际 target binding 附入稳定工具身份与可得 UI；MCP 使用原适配器的远端原名／目录 ID 映射，不接受上游 _meta 自称可信插件来源。绑定可能晚于 tool.started，有值搭载下一次正常业务更新／快照，缺值继续通用；不为取文案提前启动插件、打开终端、等待或新增专门事件，不由 React 解析参数，不新增子工具计数、nested attempt 或重置计时。
- [x] 2.4 实际绑定已有 UI 就在原调用内存／正常快照携带可选展示值；驻留调用沿用它，刷新／重启后缺值则通用。不为原文案增加数据库字段、历史回填或冻结账本，frozen_catalog 不补 live UI，不为展示加载旧包或阻断恢复。

## 3. 原生命周期提供真实计时样本

- [x] 3.1 工具沿原 callback／attempt 记录开始和真实完成，复用已存在 evidence；snapshot／原业务事件在需要时派生 activity_timing，不以完成镜像、结果提交或其它工具的完成时间替代。
- [x] 3.2 将真实 reasoning block／语义 Item 生命周期传入轻摘要；已有可见 block 不因正文为空丢失活动，model.started 不伪造思考 Item，completed／intermediate／superseded 及原重试规则退出展示的旧 block 不参与当前选择。摘要／正文／carrier 不重复计时，不用 ModelCall 起点代替、不补历史账本，也不因模型切换提前结算工具。
- [x] 3.3 原 stream reducer／snapshot hydration／response projection 从已有 blocks／toolExecutions 镜像投影来源、Item／draft、attempt、开始、状态及可选 UI／elapsed，与正文分页分离；前端派生组内选择，Backend 不新建 ActivityGroup 或 active_members 注册表，不复制全史／活动集合，沿原身份与合并规则消费。
- [x] 3.4 原恢复和历史入口保留真实区间及未知边界，普通 Turn 和 execution-only 消费各自已有入口共用展示语义，不新增无 Turn 消息流或修改 TurnStream 必需 turn_id 合同；耗时只搭载正常业务更新／快照，缺样本允许暂缺数字，不因计时增加请求、恢复协议、存活探测或后台任务。业务集合替换、重放和去重直接复用原 owner，不复制一套计时恢复算法。

## 4. 活动组当前 Item 与前端时钟

- [x] 4.1 在原时间线纯派生入口从当前活动轻摘要选取本组真实最早且未结束工具，不限于 group.items 已加载正文；迁齐原组坐标与 draft→canonical 来源交接，前插／补页不串组或重建展开选择，不新增组身份表，归属不明不硬套可见组。后启动不抢占，暂停／等待／状态待确认不当作完成，缺可比较顺序不猜选、不显示 Item 耗时；当前结束后才选下一项，无未结束工具才取活动思考，不另存 selectedToolId／执行队列。
- [x] 4.2 只为当前显示且确认运行的 Item 保留临时基线，按可用 server elapsed＋单调经过时间插值；普通渲染不重置，后端正常样本和真实最终值可覆盖估值。切换到 B 无可用样本就显示文案，不从切换时刻归零；不为未获选成员维护接收基线，不比较样本字段、不增加同 seq 校准分支。
- [x] 4.3 保留原 useProcessDuration 的顶层过程行为，实现同目录最小 Item 显示计时 hook，只有同义的清理原语才复用，不引入模式开关统一不同时间语义。独立小区域按秒刷新，组详情折叠继续；顶层收起时向顶层摘要交接当前 Item 的临时基线、由可见标题继续计时；卸载、关闭、隐藏或结束清理 tick。隐藏但仍挂载可保留必要可见性监听，卸载／effect 清理时移除其监听。再挂载有可用证据才显示耗时，否则允许缺数字，不要求跨挂载保存基线。
- [x] 4.4 复用原逻辑订阅连接／恢复状态控制走表，已知 gap／断线／未知时停止插值；不能直接确认缓存样本适用就省略数字，等待正常更新，不新增就绪状态、回放协议或计时恢复请求。基线不可用同样丢弃数字，不新增休眠检测或为补秒查询状态。

## 5. 原标题布局与本地化

- [x] 5.1 在原 ActivityGroup 标题加入“组计数 → 当前文案 → 当前耗时 → 最右箭头”，沿原主题和响应式优先级收窄，不新增按钮、折叠层、行高或横向滚动，不改变顶层总耗时及 final 布局。
- [x] 5.2 中文／英文时分秒按需格式化，秒始终显示、前导零单位省略；沿原结构化悬停与键盘入口交付等价信息，避免每秒 aria-live 播报。确认 running 才用插件文案，等待／暂停等沿原内置状态标签；说明耗时为含等待／暂停间隔的 attempt 经过时间，冻结插值不扣除间隔、不新增暂停账本。

## 6. 集中定向验证

- [x] 6.1 复用实际声明→原 refresh 启动／配置交接→适配器→目录／binding→stream→公开序列化的少量合同检查，核无密参引用时终端声明文案也能实际贯通、waiting 回执按新 binding 交付静态文案且不串旧版本、插件唯一来源、未匹配合法 UI 不影响执行、自定义／MCP 映射与缺省翻译；只改 UI 不改变执行冻结正文、revision、策略结果或模型契约，恢复缺 UI 使用通用文案且不新增持久化。覆盖延迟绑定不为文案提前启动实例或新增请求／专门事件；不能只手塞 metadata 给 helper 当作贯通证据。
- [x] 6.2 复用少量 owner／reducer 场景核 A先开始且未结束时B不抢占；A结束后立即显示B，有可用样本则显示B累计耗时，无样本则只有文案。合并覆盖真实开始与发布顺序相反、页外A、重试旧思考退出、组归属、取消及真实完成；沿用原业务去重／恢复测试，不新增计时样本去重、同seq校准或全成员基线恢复矩阵。
- [x] 6.3 复用组件生命周期装具核组折叠继续、顶层折叠时在两个摘要位置间交接且同一 Item 不归零、卸载／隐藏／结束时 tick 停止、隐藏后再显示可恢复、卸载后 listener 清理，以及重连／重挂载缺样本时文案正常、数字省略且无新增请求；不要求跨恢复数字连续，不对每秒文案、CSS 类名或每个字段写重复快照。
- [x] 6.4 完成受影响 Python／JS 静态分析、真实 TS 类型检查、共享协议生成检查和 `bun run --cwd src/clients/web build`；按实际依赖补验受影响 Workbench 集成，不默认全仓长跑，测试使用进程外超时和内存保护。
- [x] 6.5 普通 Turn 通过真实 Workbench 经 Gateway／Backend 操作，在常规和极窄编辑器核三层折叠、原顺序、焦点／阅读锚点、final、文案及本 Item 时长；execution-only 沿当前已有 HTTP 历史入口和共用过程组件核真实区间、身份与缺实时证据时不走表，不为验收制造无 Turn 实时协议；两个独立浏览器上下文同时观察，关闭一端后另一端与任务继续，阅读态不跨端覆盖。
- [x] 6.6 按实际影响选已有代表性长历史有界入口，核页外 A 选择、无正文补读／全史物化、局部计时刷新和零新增空闲请求；不机械要求每轮两种规模及20次采样。查询／窗口算法有改动才补受影响规模与原延迟预算测量，保留实际样本、request_id 和未验证范围；未测 p95 不宣称已证明，不新增生产监控或后台探测。

## 7. 最小实现复审与收尾

- [x] 7.1 从修改前代码重新推导最小方案，清理本次引入的不必要包装、双目录、执行状态副本、独立计时存储、选择状态机、fallback 和重复测试；每个新增计时机制对应已验证的生命周期需求，不扩改无关代码。
- [x] 7.2 核对全部直接／间接消费者与生成合同，没有旧字段双读、悬空调用、误用 source.elapsed_ms、最新工具抢占或客户端估计冒充完成事实；保留准确命令、源码指纹、退出码、原件及未验证范围，完成 strict OpenSpec 验证后据真实业务证据勾选任务。


## 本次验收证据与限制（2026-11-26）

证据目录：`out/tests/temp/2026/11/26/activity-group-live-item-summary/artifacts/`。准确命令及退出码见 `verification-commands.json`；触达源码指纹见 `source-fingerprints.json`。本次未提交、归档、同步或重启现有 dev。

- 合同与构建：`check:protocol`、`check:protocol:application`、Node SDK 检查、完整 Web／Workbench 构建和真实 Workbench 投影类型检查退出 0；生成产物来自既有生成器。
- 定向行为：后端 callback／延迟绑定、公开计时序列化、插件 waiting／ready 静态交接及配置交接 8 项通过；自定义工具真实声明→目录且不改变执行合同 1 项通过；无 Turn 历史真实区间 1 项通过。普通历史映射 2 项通过，既有无 Turn HTTP 历史与写入复制成本 3 项通过。
- 前端：原投影、A／B 与页外选择、重试思考退出、局部时钟生命周期及原过程折叠 20 项通过；原订阅入口及新样本接收规则 4 项通过。补入 execution-only 共用组件后，该组件组 12 项全部通过。用例之间有交集，不将这些数字相加声称独立覆盖数。
- 真实入口：`smoke-5/result.json`、`running.png`、`narrow.png`、`completed.png`。独立 Home／Gateway／Backend 从原插件 ZIP 安装和配置交接取得终端文案，真实 UI 新建会话并经 Composer 触发两个工具，最终正常结束；两个独立浏览器上下文同时观察，关闭第二端后任务和第一端继续。194px 活动组宽度与 scrollWidth 相等、高 22px；最终稳定空闲观察 1.6 秒新增业务 HTTP 为 0，无页面异常。
- 当前无 Turn 入口仅提供既有提交历史，没有实时成员快照时不假造活动。验收使用原 HTTP 历史有界分页、执行区间映射和共用组件，不新增无 Turn 流。该历史场景含 300 个成员，原窗口仍为 256；本次未修改查询／窗口算法，未另跑 50k／100k、p95 或完整阅读锚点回归，不宣称相应性能预算已重新测量。
- 完整 Web `tsc` 已实际执行，退出 2，唯一诊断为共享改动 `sessionJobReconciliation.ts:49/94/110` 缺少 `JobStatus` 导入；该文件未由本变更修改。受影响 Python Ruff 除两文件原有 11 个 TRY004 外无新增诊断，已与 HEAD 原件核对；本次新增文件、文件工具接入及新增／修改测试的定向 Ruff 退出 0。
- 扩大的原 hook 组曾有 3 项失败：child loader 已改为订阅触发，而装具未触发订阅；另外两项仍断言旧 HTTP 错误拼装文案，实际已输出后端 message。这三项不经过新增计时分支，保留 `web-receipt-clock.log` 原件，未为通过放宽断言。相关真实订阅、状态更新和卸载场景已定向通过。
- Workbench 全入口检查曾报共享投影目录缺少扩展配置；随后对现存真实投影直接调用编译器退出 0。未修改类型规则或用忽略诊断代替检查。

完成最小实现复审：无新查询／常驻连接、逐成员本地基线、计时存储、恢复状态机、活动注册表或同名文案扫描；声明 UI 不进入模型合同／执行冻结正文，延迟目标 UI 不二次认领 attempt。缺少顺序或时钟证据时省略辅助展示，原执行与过程状态继续由原 owner 提供。


## 8. 折叠层级修正

- [x] 8.1 顶层展开只在二层活动组显示 Item 摘要；顶层收起显示同一选择规则得到的当前 Item 摘要，移除顶层最后活动项的旧独立逻辑，保持总耗时与自动折叠规则。
- [x] 8.2 两个可见位置只交接当前 Item 的临时基线；不同时运行两个 interval，不为隐藏详情保留组件或保存全成员时钟，结束／隐藏／卸载仍清理。
- [x] 8.3 定向核折叠位置、最早未结束工具、无新样本时切换不归零和计时器释放；完成真实类型检查、前端构建及隔离真实入口验证，不操作现有 dev。


折叠修正验收：产物位于 `out/tests/temp/2026/11/26/activity-summary-disclosure/artifacts/`。定向组件／选择／生命周期 15 项、响应展示 21 项通过；完整前端构建退出 0，strict OpenSpec 校验通过。真实 Workbench 经独立 Gateway／Backend 的终端调用验证二层→顶层→二层交接、双客户端及最终回答；二层窄标题 194px、顶层窄标题 230px 均无横向溢出且保持 22px 行高，顶层箭头位于同一行。保留 `smoke/top-collapsed.png`、`smoke/narrow-top.png`、`smoke/result.json` 等截图和原始结果；结束后的空闲观察新增业务 HTTP 为 0。完整 Web 类型检查仍只有原共享文件 `sessionJobReconciliation.ts` 三处缺少 `JobStatus` 的诊断，未修改该文件。未同步或重启现有 dev，未提交或归档。
