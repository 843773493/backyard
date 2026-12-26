# 目录用途

`plugins/developer-tools/src/browser/server/resources/` 存放浏览器资源治理实现，包括共享 Chromium 运行时、内存压力观测、候选页面决策和生命周期调度。

```text
resources/
├── browserRuntimePool.js  共享 Chromium、独立 context 与运行时代际
├── browserCheckpoint.js   页面恢复状态的捕获与应用
├── browserHtmlPreview.js  同机私有文件能力与单 Page 临时源
├── browserRecording.js    共享帧消费者、VP9 编码与 WebM 封装
├── memoryPressure.js      主机/cgroup 观测与压力迟滞
├── resourcePolicy.js      从快照选择冻结、回收候选的纯策略
└── resourceGovernor.js    采样、执行有界计划及失败回执
```

观测产生事实，策略产生计划，调度器调用 BrowserSession 执行；运行时池只管理 Chromium 句柄和 context。调度扫描统一调用同步的`resourcePolicySnapshot()`读取已知保护事实，不执行页面脚本；冻结前与检查点捕获后的复核调用`inspectResourceSnapshot()`检查页面并刷新保护缓存，两者不通过布尔参数或旧入口互相回退。检查点正文通过 BrowserStateStore 落盘，不由压力观测或候选策略维护。

`BrowserContextAcquisition` 返回共享 Chromium、受限句柄、独立 context 及 `chromiumInstanceGeneration`。这个代际只在当前池内每次成功启动时递增，同一实例共用；池重建从零开始，不是持久资源身份。断线回调捕获创建时的代际，Session 据此区分旧实例与当前实例；公开诊断仍使用 `generation/runtime_generation`，不得与授权版本或操作序号互换。

`resourcePolicy.js` 在构造候选前统一筛选常驻状态：热页面、冻结页面和转换中页面参与容量及阻塞归因，冷回收、丢失、关闭等非常驻记录不参与，也不解析它们的活动时间。每个候选一次组装活动时刻、空闲时长和从同一快照派生的保护理由，不另建中间候选副本。逻辑资源仍由Manager保存，策略不删除记录或维护第二份活跃索引。`nowUnixMs`、`lastActivityUnixMs` 是绝对时刻，`idleMs` 与冻结稳定阈值是持续时长；策略只比较这些值，不改变快照中的原始ISO字段。

`memoryPressure.js` 的 `memory.events` 是所属 cgroup 的累计计数，只对同一目录的连续有效观测求增量；换组、观测缺失或取消限额后，下一次有效观测仅建立基线，不补报历史 OOM。主机比例、当前 cgroup 比例仍参与当轮压力分类。`now`只为公开`sampled_at`提供Unix观察时刻；稳定降级使用独立的`monotonicNow`，默认`performance.now()`，`exitCandidateSinceMonotonicMs/nowMonotonicMs`只在这个时钟内求差。`*StableMs`是降级所需持续时长，系统校时不提前或延后窗口；每次采样仍至多降一级，失去退出条件或重新升级时清空候选起点。

cgroup目录只留在采样器内部，用于同组累计事件的基线判定；公开sample与健康状态只返回压力和计数。调度轮次失败仍停止治理并保留上次成功采样，公开error报告阶段与错误码，原始异常、cause与堆栈通过统一诊断日志记录。不得把健康状态当作原始日志管理入口，也不以采样失败伪造正常压力。

cgroup单测的文件查询键与目录断言使用宿主`path.join`，匹配被测模块拼接的路径；`/proc/self/cgroup`的模拟正文仍采用Linux统一层级的斜杠格式。宿主文件路径与模拟内核文件的内容是两种边界，不能为了在Windows执行单测而把正文也转换为反斜杠；这些用例不读取宿主的真实cgroup。

动作失败的退避期限由 `resourceGovernor.js` 持有，值为下次允许动作的Unix毫秒时刻，不是持续时间。每轮先按Manager当前治理列表及到期时间清理记录，再读取资源快照；退出治理或到期的记录不能等快照成功才释放。最近失败历史有自己的有界列表，不随退避清理而删除；策略只消费当前有效的退避保护，不另存第二份期限。

调度器的`now`返回Unix毫秒，用于策略、退避及ISO回执：动作/整轮起点为`actionStartedAtUnixMs/cycleStartedAtUnixMs`，错误观察时间为`occurredAtUnixMs`。耗时与批次软预算使用独立的`monotonicNow`，默认`performance.now()`；动作、执行批次与整轮各自的`*StartedAtMonotonicMs`只与同一时钟求差，不与Unix时刻相减。公开`started_at/occurred_at`仍为真实ISO观察时刻，`duration_ms`不受系统校时影响。`ResourceBatchLimits.maxDurationMs`是动作块之间检查的软预算，不取消或伪报在途动作；`backlogIntervalMs`只表示仍有积压时下一轮的等待，普通/压力轮询与整批失败退避各自使用对应间隔，不另设“动作后等待”别名。

`browserCheckpoint.js` 在一次同步页面采集内按父节点索引兄弟元素的同类总数与顺序，避免匿名表单为每个控件重复扫描整组兄弟；索引不跨采集保留。定位符继续使用原ID转义与同类型序号规则，不能为了减少扫描改变恢复目标。

检查点顶层`created_at`是页面采集后、读取context storage前的Node UTC ISO组装时刻；`pages[].created_at`保留原页面创建事实。两者都不是检查点落盘完成时间，顺序采集也不提供跨页面与storage的原子时刻保证。

# 可修改内容

- 可以调整资源压力阈值、迟滞策略、冻结/唤醒/回收候选排序。
- 可以维护 Chromium 运行时共享和空闲释放逻辑。
- 可以新增资源治理的单元测试。

# 不可修改内容

- 不在此目录实现 HTTP/WebSocket 路由。
- 不在此目录实现 attach 页面 UI 或 Agent 工具。
- 不直接读写工作区业务数据，持久化必须经由 BrowserStateStore。

# 规范

- 使用 ESM，通过组合将策略与 BrowserSession 执行逻辑分离。
- 压力观测失败必须暴露详细错误，不得将读取失败视为“内存充足”。
- 运行时事件绑定创建时的 browser 句柄与 `chromiumInstanceGeneration`；旧实例的迟到断线只能通知旧代际，不得清空当前实例或其 context。
- 运行时池同时统计正在获取和已经持有的 context；空闲回收不能抢占创建中的 context。关闭共用一个在途 Promise，新获取先等关闭完成，创建失败仍按空闲策略释放运行时。
- 关闭成功或收到所属实例的断线事件后，才能清空其 browser/context 归属。关闭失败原样抛错，保留仍存活的句柄并撤销本次预期断线标记；后续异常断线仍须通知对应代际，不能把失败伪装成已关闭。
- 共享和持久 Chromium 都由插件包锁定的 Playwright 通过产品原生监督器启动。Playwright 继续持有私有协议管道、共享 Context 与持久 profile，正常关闭经原 CDP 交互结清后等待实际进程退出。
- 关闭请求同时覆盖当前在途启动，启动失败须向获取方与关闭方原样报告；旧实例未完成的context获取不能在关闭后成功交付，迟到结果须释放，不能混入新实例。关闭期间不再安排空闲计时，关闭完成后的新获取仍可启动下一代运行时。
- 自动回收必须按压力等级使用有界批次；每批生成去重计划，限制动作数、并发数和执行时间，批次结束后重新采样。
- HTML 预览的同机读凭据只留在 Page route 闭包内；不恢复到新 Context，不交给页面脚本。
- 录制只保留一个在途帧及一个待消费帧；编码 Context 属于原 Chromium 池，产物经 BrowserStateStore 同卷暂存并原子发布。
- 单个浏览器的冻结或冷回收失败不得停止整个资源调度器，但内存压力观测失败必须显式停止并暴露错误。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

非持久浏览器冷恢复遇到显式替换当前页的导航时，保留页面身份、sessionStorage 和其他页恢复，跳过该页旧 URL、表单及滚动位置。普通恢复不得吞掉失败；不能把过期的 HTML 授权写回检查点。
