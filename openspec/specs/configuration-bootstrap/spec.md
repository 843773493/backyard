## Purpose

定义 Backyard 用户配置从首次安装到日常启动的完整生命周期，包括缺失初始化、显式强制重建、版本化 schema 安装、源码开发配置安装，以及单父来源链与热重载判定。
## Requirements
### Requirement: 仅在缺失时初始化、升级或迁移配置布局
配置初始化 SHALL（必须）仅在 Gateway 或 Workspace 用户配置不存在时，从对应普通静态 JSONC 模板创建该配置及同目录 schema；普通启动 MUST NOT（不得）完整重建或覆盖现有用户配置，但 SHALL 在加载前执行保留用户值的逐版本迁移。

#### Scenario: 安装后首次启动
- **WHEN** `bkyd` 启动且用户配置不存在
- **THEN** 内置生成器在 Gateway 启动前以原子方式创建带当前 `config_version` 和稳定内置工具 ID 的 Gateway、Workspace 配置及各自同目录 schema

#### Scenario: 配置已经是当前版本
- **WHEN** `bkyd` 启动且用户配置已经是当前版本
- **THEN** 启动流程验证并加载配置，不重写其内容

#### Scenario: 配置属于旧版本
- **WHEN** `bkyd` 启动且用户配置版本低于当前版本
- **THEN** 启动流程保留用户自定义值并原子升级该配置，然后验证和加载迁移结果

#### Scenario: 部分配置已经存在
- **WHEN** 一个用户配置已经存在而另一个缺失
- **THEN** 启动流程保留已有文件，只初始化缺失配置并验证两个配置域

### Requirement: 显式执行破坏性重建
完整配置重建 MUST（必须）要求显式 force 命令，并 MUST（必须）在替换前明确 Gateway、Workspace 配置及 schema 的全部目标位置。

#### Scenario: 强制重建
- **WHEN** 用户运行配置初始化的 force 形式
- **THEN** 两个普通静态配置和两个 schema 以原子单文件替换方式写入，命令报告解析后的全部路径

### Requirement: 安装打包的 schema
源码发行和安装发行 SHALL（必须）在 Gateway 与 Workspace 用户配置旁安装匹配版本的独立 JSON schema，且不依赖源码仓库路径。

#### Scenario: npm 配置引导
- **WHEN** 从 npm runtime 初始化配置
- **THEN** 两个 schema 和两个普通配置模板来自已打包的 runtime 资源，且每个 `$schema` 解析到配置同目录

### Requirement: 开发配置隔离
源码开发启动 MUST（必须）在进程启动前将 `workspace_dev.jsonc` 安装或更新到 development `BACKYARD_HOME/config/`，新建的 Workspace 用户层显式继承该模板。初始化同时安装缺失的 `.env`、Gateway 用户层和当前 schema。仅本地模式使用普通 Gateway 模板，其它源码开发启动使用 `gateway_dev.jsonc` 初始化 Gateway 用户层。运行期 MUST NOT（不得）直接读取源码 `.env` 或源码开发模板，且不得修改正常安装使用的 `BACKYARD_HOME`。

#### Scenario: 固定 dev 同步与启动
- **WHEN** 创建、初始化或同步本机固定 dev 工作树，或执行 `bun run workspace dev start`
- **THEN** 固定 dev 的 `.env` 取根工作树的完整文件，启动前同时更新固定 dev Home 的 `config/.env`。已删除的变量不保留，密钥值不进入 Git、回执或日志。保留独立的用户 JSONC、工作区和实例端口选择。

#### Scenario: 其它源码开发启动
- **WHEN** 启动根源码、实验工作树或显式指定的独立后端
- **THEN** 启动器原子发布变更的受管模板和 schema，保留已有的用户配置及 `.env`，再通过与安装发行相同的加载路径启动 Launcher

#### Scenario: 仅本地模式源码开发启动
- **WHEN** 使用仅本地模式初始化源码开发实例
- **THEN** Gateway 不加载开发 SSH 测试目标，Workspace 仍通过同一父链得到开发模型和默认方案

#### Scenario: 源码开发配置无效
- **WHEN** 源码 `.env`、本次选择的配置模板或 schema 缺失，或者待发布模板或 schema 校验失败
- **THEN** development profile 在启动任何服务前失败，并报告源配置路径

### Requirement: 统一运行时配置来源
development、源码安装和 npm 安装的 runtime MUST（必须）只从 `${BACKYARD_HOME}/config/.env`、Gateway 的显式入口 `${BACKYARD_HOME}/config/gateway_local.jsonc`、当前工作区的显式入口 `.bkyd/workspace.jsonc` 及各入口明确引用的同域祖先加载配置；用户可显式选择其它合法入口。

#### Scenario: 运行源码开发版本
- **WHEN** Gateway 或 Workspace Backend 在 development profile 中启动
- **THEN** runtime 不访问项目根 `.env` 或 `configs/*_dev.jsonc`

### Requirement: 有效配置沿单父来源链解析

Workspace runtime SHALL（必须）按实际单父链解析用户级与当前工作区配置；来源类别不决定优先级，且仅在最终有效配置或来源归属发生变化时刷新相应配置状态。Gateway 配置不参与 Workspace 合并。产品诊断日志 SHALL 从 Gateway `logging.runtime` 获取进程设置，不再作为 Workspace 的配置层。已由连接监督支持的 MCP 变更 SHALL（必须）通过统一候选流水线准备和热应用，不能仅因属于 MCP 段就要求重启；未支持安全替换的路径 SHALL（必须）保留真实重启分类。

#### Scenario: 迁移旧 SSH 直连 Gateway 配置

- **WHEN** v3 配置包含 kind: ssh 或旧的远程后端直连字段
- **THEN** runtime 将其迁移为 kind: remote_gateway、补充 remote_gateway_port 并删除新 schema 不再支持的直连字段

#### Scenario: 被子节点遮蔽的父值修改

- **WHEN** 父节点修改了仍被后代节点明确覆盖的值
- **THEN** 有效值与资源应用保持不变，来源 revision／digest 仍更新并保留可核验归属

#### Scenario: 必须重启的配置段变化

- **WHEN** 按当前生效策略判定需要重启的有效配置发生变化
- **THEN** 后端报告需要重启，而不是部分应用候选配置

#### Scenario: 仅修改产品日志设置

- **WHEN** 有效 Gateway 候选仅改变日志等级或格式
- **THEN** 候选经真实进程确认后热生效，不进入 Workspace pending_restart

#### Scenario: 日志与需重启的 Gateway 字段一起修改

- **WHEN** 一个 Gateway 候选同时包含日志设置和需要 Gateway 重启的字段
- **THEN** 系统保持候选整体应用规则，不提前热应用日志部分后宣称整个候选已经生效

#### Scenario: 受支持 MCP 候选生效

- **WHEN** MCP 候选的全部受影响连接准备成功且完成受控切换和 active 提交
- **THEN** 后端报告实际热应用结果，不创建虚假的待重启状态

### Requirement: 配置变化必须经过统一候选流水线

Gateway 与 Workspace SHALL（必须）对 JSONC 文件变化、配置 API/UI 修改使用同一条候选配置流水线。流水线 MUST（必须）在提交前完成实际单父链解析、schema 校验、业务预检和生效策略分类；有效值或需展示的来源归属变化按各自发布合同处理。

#### Scenario: 工作区级 JSONC 被修改
- **WHEN** 用户修改当前工作区 `.bkyd/workspace.jsonc`
- **THEN** Workspace 沿该入口的实际父链生成完整候选快照，不只解析本地片段或静默忽略变化

#### Scenario: 连续修改多个配置来源
- **WHEN** 用户在一个防抖窗口内连续修改用户级和工作区级配置
- **THEN** 系统合并为一个有序候选提交，并只产生一个对应的有效 revision 变化

#### Scenario: 候选配置无效
- **WHEN** JSONC 语法、schema、版本、工具声明或业务预检失败
- **THEN** 系统保留当前 active snapshot，不得部分应用，并报告具体来源、配置路径和错误原因

### Requirement: 候选配置提交必须原子且可区分待重启状态

系统 SHALL（必须）在配置提交时保持 active snapshot、持久化来源和运行时应用结果的一致性。包含需要重启的配置变化时，系统 MUST（必须）保存已校验的 pending revision，保持旧 active snapshot 继续服务，并明确报告 restart_required；不得把同一候选的一部分应用、另一部分丢弃。全部路径可热应用时 MUST（必须）在所有必要副作用准备成功、受控切换与 active promotion 确认后报告 applied。MCP 目录、连接准入和 active 配置 MUST（必须）具有共同可观察的提交边界；准备失败且旧运行态可保留时报告 apply_failed，无法恢复时报告 recovery_required。

MCP 提交 SHALL 复用现有配置 applying journal、claim 与 promotion owner；candidate_applier 内提前切换、返回后再独立 commit MUST 不被视为共同提交。受控准入 MUST 覆盖 publication 和 active promotion 之间的可观察窗口，恢复 MUST 依据持久阶段核实连接事实，而不是新增配置存储或假定外部 session 可由 SQLite 回滚。

#### Scenario: 候选同时包含可热更新和需重启字段

- **WHEN** 一个候选同时修改可热更新模型配置和按当前策略仍需重启的运行时配置
- **THEN** 系统不应用模型配置的部分变化，保留旧 active snapshot，并报告完整 changed paths 与 pending restart revision

#### Scenario: 重启后应用待重启配置

- **WHEN** 用户完成对应 Gateway 或 Workspace runtime 的受控重启
- **THEN** pending revision 成为新的 active revision，并清除对应待重启状态

#### Scenario: MCP 准备失败

- **WHEN** 全可热应用候选中的某个 MCP Server 初始化失败，而旧连接仍可用
- **THEN** 旧 active 和旧目录保持有效，返回应用失败及具体原因，不部分发布其他已准备 Server

#### Scenario: 连接准备完成但 active 尚未提交

- **WHEN** candidate_applier 或其准备参与方已完成新连接初始化，而 active promotion 尚未确认
- **THEN** preparation、API 和工具调用不能观察候选目录配旧 active 配置；进程在该窗口崩溃后依据现有 journal 和 claim 对账，不宣称候选已应用

#### Scenario: 不可恢复的外部副作用

- **WHEN** 单实例连接替换已停止旧实例，候选失败且旧实例无法恢复
- **THEN** 系统保留候选及实际阶段并报告 recovery_required，不声称数据库回滚已经恢复连接

#### Scenario: 崩溃后在 apply lease 过期前重启

- **WHEN** 进程在 MCP 候选准备后、active promotion 前退出，并在原 apply lease 仍有效时重启
- **THEN** 系统先从已确认 active 重建连接，不提前抢占原 claim；lease 自然到期后主动对账并通过原候选流水线重新验证和提交，不依赖用户再次修改文件，不将原未提交 attempt 改写为成功

#### Scenario: active 已提交但 claim 尚未释放时退出

- **WHEN** active snapshot、pending 终态、apply journal 和配置事件已在同一事务提交，而进程在运行时激活或 claim 释放前退出
- **THEN** 重启依据持久 active 建立新连接，保留原已提交事件及其续读游标，按原期限清理遗留 claim，不重复 promotion、伪造旧 socket 恢复或重放业务工具

### Requirement: 配置候选必须遵循可恢复状态机

每个配置域 SHALL（必须）为配置提交维护以下状态：`none`、`candidate_validated`、`pending_restart`、`applying`、`active`、`rejected`、`discarded`、`conflict` 和 `recovery_required`。持久化候选 MUST（必须）包含完整规范化候选配置、来源层标识、各来源基线 revision/digest、候选 digest、基于的 active revision 以及配置域的持久化位置；Workspace 候选存放在当前工作区状态 SQLite，Gateway 候选存放在 Gateway 控制面 SQLite。Workspace 的 source layer/desired state、active snapshot 和 pending candidate 必须是可分别读取的记录：导入可先更新 source layer，但 active snapshot 在 promotion 前保持旧值；旧 runtime 只绑定 active snapshot，新 generation 只通过 candidate ref 绑定 pending candidate。

状态只能按以下语义迁移：初始候选经过校验后进入 `candidate_validated`；校验失败进入 `rejected`；CAS/TOCTOU 失败进入 `conflict`；可在当前 runtime 应用的候选从 `candidate_validated` 进入 `applying`，副作用全部成功后进入 `active`；需要重启的候选从 `candidate_validated` 进入 `pending_restart`，用户接受应用或满足下述发行版内置配置升级条件后进入 `applying`。`pending_restart` 可在来源基线未变时激活，或在不重叠变化时基于最新 active 重建后替换；用户显式丢弃进入 `discarded`；副作用失败但旧 runtime 恢复成功时回到 `pending_restart`，旧 runtime 无法恢复时进入 `recovery_required`。不得通过重启隐式丢弃 pending。

#### Scenario: 有效候选进入待重启
- **WHEN** 候选通过完整校验但至少一个路径的策略为 `restart_workspace` 或 `restart_gateway`
- **THEN** 系统在对应 SQLite 配置域保存候选、来源层和基线信息，状态为 `pending_restart`，active snapshot 保持不变

#### Scenario: 重启前来源发生变化
- **WHEN** pending 候选等待期间其来源层 revision 或 digest 发生变化
- **THEN** 系统在激活前重新执行 CAS；不重叠变化可以基于最新 active 重建候选，重叠变化进入 `conflict`，不得直接覆盖新来源

#### Scenario: 用户显式丢弃 pending
- **WHEN** 用户显式请求丢弃一个 pending 候选
- **THEN** 系统将其标记为 `discarded`，保留候选和来源摘要，继续使用旧 active，并且在来源 digest 未变化时不重复产生 watcher 事件

#### Scenario: 重启后自动激活 pending
- **WHEN** 服务启动时 pending 的来源基线和候选 digest 仍与持久化记录一致
- **THEN** 系统先完成运行时副作用确认，再原子地将 pending 提升为 active；失败时不得清除 pending

### Requirement: 配置提交 revision 与内容 digest 必须分离

系统 SHALL（必须）分别维护每个配置域单调递增的 `commit_revision`、当前 active/pending 所引用的 revision、完整规范化配置的 `effective_digest`、每个 JSONC 层的 `layer_digest` 和候选 digest。内容 digest MUST NOT（不得）作为提交序号、事件序号或 cursor 使用；没有有效配置变化时不得递增 commit revision。

#### Scenario: 相同内容重复写入
- **WHEN** 文件事件或 API 请求产生与 active 完全相同的规范化内容
- **THEN** 系统保持 effective_digest、commit_revision 和事件 cursor 不变，并报告 unchanged

#### Scenario: 待重启候选提交
- **WHEN** 候选通过校验但进入 pending_restart
- **THEN** 系统可递增持久化 commit_revision 记录候选，但 active revision/effective_digest 仍指向旧 active，直到重启成功

### Requirement: Pending runtime 必须通过启动契约证明配置已加载

任何从 `pending_restart` 启动或重建的 runtime generation SHALL（必须）接收绑定 Workspace、配置域、candidate_id、候选 commit revision、candidate/effective digest、generation token 和过期时间的不透明 `candidate_ref`。Workspace backend 必须通过 Workspace-owned candidate loader 使用该 ref 从 Workspace SQLite 读取 pending 的完整候选；有 ref 时不能读 active 代替 pending，无 ref 时不能读取 pending。Gateway 只能传递 candidate_ref、接收 proof 和调用 Workspace lifecycle/API，不能读取或修改 Workspace SQLite。其健康确认 MUST（必须）返回 generation id、实际加载的配置域、`loaded_source`、实际加载的 active/pending revision、effective/candidate digest、secret binding digest 和 candidate id；Gateway 或 Workspace 只有在这些值与待应用候选完全匹配时才能 promotion active。健康 HTTP 状态本身不能作为配置加载证明。

旧 generation 在新 generation 完成健康确认前 SHALL（必须）保持可服务或保持可恢复句柄；新 generation 不匹配、超时或加载失败时必须优先保留/恢复旧 generation，并保留 pending。

#### Scenario: 新 generation 加载目标候选
- **WHEN** Gateway 启动一个带有 pending candidate_id 的新 Workspace backend
- **THEN** backend 的健康响应返回相同 candidate_id、候选 revision 和 effective digest，Gateway 才允许 active promotion

#### Scenario: 新 generation 只返回健康状态
- **WHEN** 新 backend 返回 HTTP healthy 但没有返回或返回不匹配的配置 revision/digest
- **THEN** Gateway 拒绝 promotion，保留旧 generation 和 pending，并报告 config_proof_missing 或 config_proof_mismatch

#### Scenario: 新 generation 启动失败
- **WHEN** 新 backend 无法启动、加载候选失败或在确认期限内没有提供匹配证明
- **THEN** 系统不清除 pending；旧 generation 继续服务或进入恢复流程

#### Scenario: pending candidate 的读取边界
- **WHEN** 新 backend 使用有效 candidate_ref 启动，或旧 backend 在没有 candidate_ref 的情况下启动
- **THEN** 前者从 Workspace-owned SQLite 精确读取匹配的 pending candidate，后者只能读取 active snapshot；candidate 缺失、绑定不匹配或 secret resolver 失败时直接失败，不回退到另一份配置

#### Scenario: Gateway 不越权读取 Workspace 候选
- **WHEN** Gateway 触发 Workspace backend 重启并等待配置证明
- **THEN** Gateway 只传递不透明 candidate_ref 并接收脱敏 proof/结果，不打开 Workspace `.bkyd/` 数据库，也不在 Gateway SQLite 保存 Workspace 候选 payload

### Requirement: Applying 必须具有单占用、fencing 和崩溃恢复协议

每次配置应用 SHALL（必须）创建唯一 `apply_id` 和 attempt_id，并在对应 SQLite 事务中以 active/pending revision CAS claim `applying`。claim MUST（必须）包含 owner、candidate_id、claimed base revision、target generation、lease/deadline 和 fencing token；只有持有当前 fencing token 的 apply 才能写入 promotion、失败或恢复结果。watcher、API/UI 和重启操作不能同时拥有同一配置域的 applying claim。

进程崩溃、超时或 lease 过期后，启动恢复流程 MUST（必须）读取遗留 applying 记录和 runtime generation 证明：若旧 generation 健康且新 generation 无匹配证明，则清理失效 claim 并回到 pending/旧 active；若状态无法证明安全回滚，则进入 `recovery_required`，不得重复盲目应用。

#### Scenario: 两个应用者竞争
- **WHEN** watcher 和 API/UI 同时尝试应用不同候选
- **THEN** 只有一个 apply_id 获得 CAS claim，另一个收到 conflict/busy 并重新读取 active/pending 状态

#### Scenario: 过期 apply 尝试提交
- **WHEN** 旧 apply_id 在 lease 过期或新的 generation fencing 后尝试 promotion
- **THEN** SQLite 拒绝其写入，旧 apply 不能覆盖新的 active/pending 状态或发布成功事件

#### Scenario: 启动发现遗留 applying
- **WHEN** 服务启动时发现未完成的 applying 记录
- **THEN** 系统依据旧/新 generation 的配置证明决定恢复到 pending 或进入 recovery_required，并记录新的恢复 attempt_id

### Requirement: Gateway 自身 pending 重启必须由持久启动意图驱动

Gateway SHALL（必须）为自身的 `restart_gateway` 维护独立于 Workspace backend 的 pending candidate、active snapshot、runtime generation、restart intent 和 apply claim。普通恢复、发行版升级与用户确认的 pending 应用 MUST（必须）使用各自的准入条件。加载 pending 必须持有未过期且完全匹配的 restart intent；intent 与 apply claim 必须绑定 candidate、source baseline、target generation 和 fencing token。

Gateway 新 generation 的启动契约 MUST（必须）只携带不透明 `gateway_candidate_ref`，由 Gateway-owned loader 读取本 Gateway SQLite 中与 ref 完全匹配的 pending。健康 proof MUST（必须）包含 gateway identity、generation、loaded source、candidate/pending revision、effective/candidate digest、secret binding digest、fencing token 摘要，以及目录/Generator scheduler、health controller、registry batch、SSH tunnel/proxy、Workspace process、remote projection 六类 consumer 的脱敏 proof digest；普通 HTTP healthy 不能代替该 proof。

#### Scenario: 普通 Gateway 崩溃恢复
- **WHEN** Gateway 普通重启，SQLite 中存在 pending，但本次启动未获得匹配的 restart intent
- **THEN** 新 Gateway 加载 active snapshot，并保留原 pending

#### Scenario: 冷启动应用发行版内置配置变更
- **WHEN** Gateway 在同一发行类型的版本升级后冷启动，当前来源组成有效候选，且候选中所有需重启的变更均由内置配置提供
- **THEN** Gateway 使用原 restart intent、apply claim 和健康 proof 发布整个候选，已保存的热更新项一同生效
- **AND** 用户来源包含需重启的变更时，整个候选仍等待用户确认。已丢弃的来源变更保持未应用
- **AND** 发行版升级意图若在开始应用前过期，且仍满足相同升级条件，可沿原重试入口更新 generation 和 fencing token。进入 `recovery_required` 的候选保留原失败，等待显式处理

#### Scenario: 用户确认 Gateway pending
- **WHEN** 用户确认应用一个 `restart_gateway` 候选
- **THEN** 系统在同一事务中创建匹配的 restart intent 和 apply claim，新 generation 只能通过 candidate_ref 加载该 pending

#### Scenario: Gateway proof 不匹配
- **WHEN** 新 Gateway 返回的 candidate、revision、digest、generation 或 fencing token 与 intent 不一致
- **THEN** Gateway 不得 promotion active，旧 generation/active 继续保留，结果为 proof mismatch 或 restart_failed

#### Scenario: Gateway pending intent 过期后显式重试
- **WHEN** pending restart intent 已过期，但其 candidate 仍处于 `pending_restart` 或 `recovery_required`
- **THEN** Gateway-owned loader 拒绝直接加载；用户显式 retry 时必须 CAS 生成新的 target generation、fencing token 和有效期，沿用原 candidate/idempotency，不得静默采用旧 intent

#### Scenario: Gateway 新 generation 启动失败
- **WHEN** 新 Gateway 未健康启动或 proof 校验失败
- **THEN** supervisor 优先恢复旧 generation 或按 active snapshot 重启旧 generation；两者都无法恢复时进入 recovery_required，不能返回重启成功

#### Scenario: Gateway 在 loader 早期失败
- **WHEN** pending candidate 在 Gateway-owned loader 的 schema 校验、secret binding 或运行时初始化之前失败
- **THEN** 只有在 Gateway identity、target generation、fencing token 和未过期 intent 完全匹配时，系统才将 intent/candidate/apply journal 持久化到 `recovery_required` 并释放 claim；过期 intent、身份不匹配或 stale generation 不得改写原 pending

#### Scenario: 受控重启时保留旧 generation
- **WHEN** supervisor 为 pending Gateway generation 进行监听交接并要求旧 Gateway graceful shutdown
- **THEN** 旧 generation 必须以 `active/draining` 保留到新 generation promotion 或明确回退；没有匹配 pending intent 的普通停止才将 generation 关闭

