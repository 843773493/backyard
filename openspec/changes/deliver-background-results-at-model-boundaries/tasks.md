## 1. 安全请求边界和队列接续

- [x] 1.1 在原执行 owner 接受已提交的后台结果引用，绑定精确 Thread 和因果目标，复用现有安全边界与 CSM 封存事务。保留显式 Steer 的抢占、工具批次闭合、输入优先和现有历史锚点。
  - 真实 Gateway／Workspace 与本地 Provider HTTP 验证两个已提交委派回报在原执行的同一次请求采用，均位于最后一条工具结果之后，并保持原执行身份（`test_runtime_source_pipeline/run-26d5bb23a52d`）。团队结论及 MCP 目录的同轮采用见 2.1、2.2。
- [x] 1.2 经原任务队列实现同源结果有界合并和一次接续，核对原执行采用、终态及独立接续之间的并发裁决。恢复复用原身份和派发证据，对取消、删除、失效和结果未知沿原 owner 结算。
  - 同一批次核对原执行结束后先处理排队的用户输入，两个结果均不进入该用户请求，随后只开启一次内部接续。v42→v45 显式迁移回归通过（`test_v42_sqlite_to_v45_sqlite/run-18d3e08f0981`）。
  - 启动入口复验 v42 只读预检、备份、升级和重复启动，旧封存与 canonical JSONL 保持一致。显式预检拒绝 v39，公共启动保留原件并由对应 Workspace 拒绝读入。两个针对性用例及执行输入矩阵 29 通过（`run-7f6d7972413c`）。
  - 在结果已持久提交且接续尚未领取时硬退出 Workspace，冷启动只领取原回执，真实 Provider 只收到一次结果；再次重启保留原回执和子 Thread 历史（`run-f58ec935131b`）。另复验已派发 Provider 请求结果未知时保留原执行及封存身份，以及显式 Steer 等待工具批次完成（`run-e989fbaca753` 中对应运行服务用例通过）。

## 2. 迁齐生产者

- [x] 2.1 普通 `task` 迁到自动结果交付。成员初始化只登记团队状态。团队任务完成、失败、阻塞沿同一交付入口进入协调者请求，任务正文由 CSM 提供，同次采用有效状态版本。迁齐协调工具说明和状态展示，去掉强制结束当前 Job 及重复附带任务摘要的路径。
  - Gateway、Workspace 和 Provider HTTP 批次覆盖完成、失败、阻塞、退队再加入后撤回通知、以及 `model_call` 策略下在原执行下一请求采用结论。通知引用任务和最低看板版本，正文只在 CSM 任务来源出现一次（`run-a6bacd91fcd8`，5 通过）。
  - 真实 Provider 对照覆盖完成、失败、阻塞和完成后退队再加入，并复验成员初始化没有唤醒协调者，共 5 通过（`team-startup-and-result-states.log`）。初始准入仍为 `pending` 时，成员创建回执返回原成员和真实状态，定向 10 通过（`team-member-pending-after.log`）。
  - 普通委派改用原后台结果队列。真实 Gateway 验证两个子 Thread 的普通最终文本自动回报，显式 Steer 接受后因原执行结算而失效时，仅原自动回报进入请求。上述并行两种边界与失效回归共 3 通过，110.27 秒（`run-26d5bb23a52d`）。
- [x] 2.2 后台 Shell 以原终端的已核实且未观察的完成回执提交，保留 `write_stdin` 定点读取。MCP 沿原 mailbox/checkpoint 提交结果，在原执行采用和受控接续之间裁决并验证工具目录，避免同一继续意图二次派发。
  - 终端插件明确拒绝已失效的命令完成回执。Gateway／Workspace 联调在原终端提交时分别发送过时的 claim 和 finish，原资源保持已核实，真实完成照常进入精确的冷子 Thread，模型调用读取实际终端输出。该批 2 通过（`background-terminal-generation-integration-r2.log`），相关 Python 121、Node 55 通过。
  - 终端 owner 在原领取边界重新核对资源已经核实且命令代际仍有效，恢复时保留未结清的原 claim。插件单测 55 通过，真实 Gateway／Workspace／Terminal 验证精确冷子 Thread 及后续 `write_stdin`（`background-terminal-verified-cold.log`，1 通过）。
  - 真实 Gateway、Workspace 和 Terminal 并行启动三个命令，在 `write_stdin` 提交其中一个完成结果后扫描两次。下一条模型请求仍属原执行，只在工具结果之后各采用一次另外两条完成通知，未追加接续 Turn（`run-ff94784e261c`，`shell-already-read.log`，1 通过，38.65 秒）。
  - MCP 在接续准入前同步复核原操作、连接及期限。真实 Gateway／Workspace 用例在原邮箱提交后分别断开和同配置重连，两种情况都保留原成功回执但不创建接续执行，原两条封存请求不变（`background-mcp-disconnect-r2.log`，2 通过）。首次授权及冷恢复见 `background-mcp-wait-matrix-r5.log`（7 通过，后续断开账本检查变更前）。
  - 同步准入在模型方案选择之后复核工具权限。定向批次 27 通过，覆盖选择期间撤权，以及通过真实 Gateway 删除仍在等待授权的 Session。原授权继续成功，删除后不新增模型请求（`background-mcp-delete-and-permission-r4.log`）。
  - 真实 Gateway／Workspace 验证 `model_call` 策略在原执行的下一请求采用授权完成与正确工具目录，原请求封存逐字节保持，随后实际调用 `probe`。默认 Turn 策略下，队列中的普通用户输入先完成，原授权结果只开一次内部接续（`mcp-boundary-active-r3.log`，2 通过）。在完成通知入队、原执行尚未封存时断开连接，同一执行继续，但后续模型请求没有成功通知，原队列回执为已撤回，未创建接续执行（`mcp-queued-disconnect.log`，1 通过）。
  - 最新真实 Gateway／Workspace 的 MCP 等待矩阵 7 通过，覆盖两种激活边界、原 mailbox 提交后退出、原 dispatcher 接受后退出、精确冷子 Thread 恢复和并行等待取消。pytest 496.36 秒，峰值合计 RSS 约 975 MiB，`run-2c4d7e1bde89`（`mcp-boundary-restart-r3.log`）。
- [x] 2.3 核对持久任务发布与执行动作、Goal 记账、团队新任务、显式协作消息、通道人类输入和其它后台产物的入口。只迁移应自动交付的结果，复用既有独立任务生命周期。
  - 定时提醒与独立任务、Goal 工具批次边界和取消由定向集成批次验证（9 通过，`background-independent-intents.log`）。通道人类输入走原用户入口（`run-a306ba75e849`），团队角色初始化不唤醒父执行（`background-team-initialization-r2.log`）。显式通信仍由原通信 owner 准入。
  - 真实 Workspace／Provider 在并发工具批次尚未提交完毕时发布提醒。下一请求仍使用原执行，提醒在两条工具结果之后出现一次，后一请求原样继承该前缀。发布时无消费证明，不产生唤醒或额外 Turn。新增场景及空闲提醒的两种模式共 3 通过（`background-persistent-boundary-r2.log`，50.49 秒）。

## 3. 验收与复审

- [x] 3.1 复用真实模型流与任务装具，覆盖并发结果在同一既有执行的安全边界交付、原执行结束后合批、普通用户优先、显式 Steer 仍能抢占以及重启重传。通过实际 Provider 请求、执行身份、历史和客户端回执核对无流截断、无重复 Turn、无旧结果改投。
  - 两种并行场景经真实 Gateway 检查消息受理／补读回执和公开历史，确认同轮只有原 Job；独立接续按原 Job、排队用户 Job、合批接续 Job 排列。对应模型请求中的两个结果均只出现一次（`run-c7171b5cb0d1`，2 通过）。显式 Steer、失效及重传证据见 1.2、2.1。
- [x] 3.2 验证团队启动、分派和完成／失败／阻塞，Shell 已读与未读完成，MCP 目录可采用与原 Turn 目录冻结两种路径，以及定时提醒与定时工作。核对已封存目录、状态来源版本、逐调用权限、旧前缀字节和原操作结果。
  - 真实 Shell 完成监控验证精确命令与来源执行（`background-shell-exact-source-integration-r3.log`），同轮采用及排除已读结果见 2.2。MCP 新目录的同轮采用、原 Turn 目录冻结与重启回执见 2.2，团队结果见 2.1，定时提醒和独立任务见 2.3。原 SQLite 租约与目录准备的故障探针迁到实际事务入口，验证取消、未派发和回执不明后的冷读（`team-and-terminal-r4.log`，87 通过）。
- [x] 3.3 记录结果数、实际请求与接续次数、原始耗时、p95、最大值、request ID 和未验证范围。计时以结果落盘至含该结果的首次真实 Provider 派发为止，单列工具批次和用户排队等待。复审并删除逐结果唤醒旧支路、重复正文及多余持久状态。
  - 最新受控联调中，同轮两条结果使用原 Job 的第 2 次 Provider 请求，落盘至回放端收到请求并准备响应为 1650.77／1301.36 ms，持有工具屏障占 404.92／55.51 ms。独立接续共 4 次请求、1 个接续 Turn，两条结果计时 7659.12／7454.56 ms。解除原执行屏障至接续领取为 5080.55 ms，期间先处理用户队列。每种模式两条样本，nearest-rank p95 和最大值分别同为 1650.77、7659.12 ms。落盘 request ID、历史 request ID、ModelCall ID 和原始计时保存在 `run-c7171b5cb0d1` 的 `parallel-delegation-results-actual.json`。这组样本覆盖指定屏障下的委派交付，不代表生产负载、外部 Provider 网络或其他结果来源的分位数。
  - 复核委派、团队、Terminal、MCP 生产者均经同一 `submit_background_result` 和原 Composer queue 结算。团队通知只引用权威正文，Terminal 与 MCP 保留业务 owner 的完成或连接回执，未增加第二份派发账本。定时提醒及新工作保留原独立入口。
