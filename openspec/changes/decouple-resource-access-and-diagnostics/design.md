## Context

下表的现状来自源码检查。行为场景由实施时的真实入口验收核实。

| 模块 | 需要知道什么 | 不需要知道什么 | 如何被使用 | 当前耦合情况 |
| --- | --- | --- | --- | --- |
| Workbench 原生文件与比较编辑器 | 稳定资源身份、打开时的连接、工作副本及保存基线 | 文件区后来选择的连接、搜索返回但未打开的结果 | 文件区、Thread、搜索、调试和 SCM 在打开时给出目标。工作副本持有本次绑定 | 搜索回填会覆盖按 URI 共享的路由，监听建立后保留原请求键，保存时重新查询。Git 比较读借用文件区选择。[文件路由](../../../src/clients/workbench/src/workspace/workspaceFiles.ts#L50) · [搜索回填](../../../src/clients/workbench/src/search/fileProvider.ts#L274) · [保存和监听](../../../src/clients/workbench/src/workspace/workspaceFiles.ts#L427) · [Git 正文](../../../src/clients/workbench/src/resources/gitComparisonDocuments.ts#L145) |
| SSH 发布与联邦长期 channel | Registry 持有发布结果、当前隧道及代际。Channel 持有连接任务与对端认证 | 调用方无需知道持久化快照或 runtime map | 登记、重连与批量配置消费原发布结果。Channel 读取 registry 提供的当前可拨号视图 | 登记、重连、批量投影均以私有快照与 runtime map 判断异常发生在提交前或提交后，controller 再判一次。Channel 直接取 runtime 做健康判断。[登记](../../../app/gateway/remote_gateway.py#L309) · [批量投影](../../../app/gateway/remote_gateway.py#L438) · [重连](../../../app/gateway/runtime/controller.py#L473) · [Channel](../../../app/gateway/federation/channel_owner.py#L74) |
| Gateway 跨端查询 | 精确查询目标、显式连接及原引用的有效期 | 数据领域无需重新搭配地址、认证与隧道代际 | 搜索、资源目录与会话目录同步消费原路由；各领域核对业务响应 | 搜索分别取 URL、请求头和租约再等待失效。资源目录及会话目录自行拼路由，版本探测和条件导出只复核稳定 owner。[搜索](../../../app/gateway/search/transport.py#L107) · [资源目录](../../../app/gateway/control/resource_catalog.py#L102) · [目录同步](../../../app/gateway/control/catalog_search.py#L363) |
| 会话附件预览与草稿删除 | 会话读准入、原件归属、占用和草稿引用 | HTTP 路由无需知道 Job 写入门或 checkpoint 实现 | 会话 owner 提供读取窗口，附件 owner 持有读取及引用判断，删除消费窄消息引用接口 | 预览进入 Job preparation，下载使用会话共享读取窗口，草稿删除路由注入具体 saver。[读取入口](../../../app/api/messages.py#L615) · [草稿删除](../../../app/api/messages.py#L571) · [删除约束](../../../app/services/infrastructure/attachment_blob_catalog/uploads.py#L95) |
| 离线配置诊断 | 物理位置、格式支持状态与脱敏摘要 | CLI 无需知道各数据库的私有列、状态或连接方式 | Gateway、Workspace 和共享来源各给出已有状态的只读投影 | 三种载体共用按字段投影的通用读取，CLI 知道账本和 registry 私有表。缺表和缺列被折叠为空结果。[字段投影](../../../configs/diagnostics.py#L301) · [账本读取](../../../configs/diagnostics.py#L490) · [三种数据库](../../../configs/diagnostics.py#L735) |
| Codex OAuth 与实际模型来源 | 认证 owner 知道实际账号及短期凭据。模型调用知道非秘密来源和本次发送绑定 | CSM、历史和冷却无需读取认证文件或解析刷新响应 | 封存、传输、私有 reasoning 和响应共同消费本次认证结果 | 模型构建读一次账号来生成来源和冷却身份，Responses 发送再读凭据。响应使用模型对象上的来源写私有 reasoning 元数据。[构建与来源](../../../app/runtime/provider_model.py#L123) · [发送](../../../app/agents/providers/openai_responses.py#L595) · [归属元数据](../../../app/agents/providers/openai_responses.py#L358) |
| 工具测试的运行及尝试证据 | 运行、模型、用例、尝试 ID 和可读证据保留期 | 详情读取者无需猜该用例磁盘上存的是哪一次尝试 | 运行结果、证据、详情按已有运行与尝试身份关联 | 每次重复产生独立尝试 ID，工作目录和三份证据文件却只按工具、模型和用例寻址，下一次重复会清掉同目录。[尝试分配](../../../app/tool_testing/service.py#L323) · [证据路径](../../../app/tool_testing/store.py#L41) |
| 工具准确率测试装配 | 用例知道目标数据、隔离文件 owner、显式测试权限和结果断言 | 用例无需维护生产工具描述、模型可见 schema 或生产装配规则 | 测试调用正式工具构造，使用用例提供的隔离依赖 | `edit_file` 测试新建默认 FilesystemMiddleware，正式路径另设描述和权限。两者共享低层实现，测试未走现有正式文件工具装配。[测试组装](../../../app/runtime/tool_test_tools.py#L23) · [正式组装](../../../app/agents/middleware_assembly.py#L127) |
| 会话目录复制编排 | 目标 Backend 知道原批次、冻结来源、已发布事实和下一合法动作。Gateway 知道两端授权和路由 | HTTP 代理无需解释目录项类型、准备状态和领域错误码 | Gateway 消费目标复制 owner 的动作及回执，协调源捕获和目标操作 | Gateway 按行状态、`kind`、`has_plan` 及错误码决定捕获、准备、发布和是否可重试。目标 Backend 同时持有批次状态和结算记录。[Gateway 决策](../../../app/gateway/routes/workspace_migration.py#L235) · [目标回执](../../../app/services/business/session_navigation/copy_target.py#L130) |

### 需要统一的保护操作

- **SQLite 事务收尾。** 两库各自实现提交、首错保留和回滚失败处理。控制库提交后通知抛错时进入事务异常分支，清空内存中的待发布协作通知。[目录事务](../../../app/core/session_catalog_store/__init__.py#L360) · [控制事务](../../../app/core/session_control_store/__init__.py#L314)
- **模型流关闭。** 内存探针中，关闭入口收到两次取消后先返回，清理仍在运行。用 SDK 等待同一清理任务的对照中，调用方继续等待。[流关闭](../../../app/core/cancelable_stream.py#L22) · [SDK](../../../sdk/python/src/backyard_plugin_sdk/lifecycle.py#L26)
- **单文件发布。** 配置安装器、Gateway 控制 JSON 和联邦凭据各自实现临时文件、同步、替换和清理，对目录同步和清理次错的处理有差异。[安装器](../../../configs/installer.py#L31) · [控制 JSON](../../../app/gateway/control/storage.py#L24) · [凭据](../../../app/gateway/credentials.py#L148)
- **短命命令退出。** 内置 Python 工具在取消时调用 `kill()` 并取消管道任务，随即清理脚本。现有受控命令层已经处理实际进程退出及管道回收。[Python 工具](../../../app/agents/tools/python_execution.py#L100) · [受控命令](../../../app/runtime/native_command.py#L23)
- **在途读取。** 目录确认与 MCP 管理基线分别维护任务引用、屏蔽等待者取消、移除已结束任务并读取后台异常。[目录确认](../../../app/gateway/control/catalog_search.py#L329) · [MCP 基线](../../../app/services/infrastructure/mcp/connection_service.py#L156)

## Goals / Non-Goals

每条链只传递原 owner 的公开结果。沿用原资源 URI、VS Code 工作副本、Gateway 路由、会话生命周期锁与只读诊断入口。模型使用原上下文封存，工具测试使用原运行，目录复制使用原批次。插件管理、镜像选择、分片传输和持久格式迁移各有现行合同。

### 联邦业务错误透传

Workspace 的原 HTTP adapter 给出可公开的业务错误，包含适用的状态、代码、机器原因和详情。联邦 Workspace port 核对请求 ID 和响应信封，将原结果装入现有联邦错误信封，移除通用 HTTP port 按路径和领域错误代码重写业务结果的分支。现有联邦分类可用于区分目标拒绝、本层传输故障或路由失效，授权与资源存在性披露仍按原合同执行。上下文版本冲突保留期望版本、实际版本及原因，响应脱敏和有界提取复用既有机制。 [Workspace 版本冲突](../../../app/api/errors.py#L34) · [联邦转换](../../../app/gateway/federation/workspace_port.py#L246) · [统一错误合同](../../specs/failure-reporting/spec.md#requirement-gateway-及跨进程传输不得重新猜测下游错误)

## Decisions

1. **按原工作副本绑定连接。** 显式打开从本次动作捕获入口 Gateway 与精确连接，归一化保留同一捕获结果。搜索结果的路由只随该结果送到打开动作。以 Code OSS 按 URI 共用的工作副本为边界，存活期复用已有绑定，显式切换沿原关闭、重开和脏稿确认流程。文件 Provider 的读、写、重读冲突及监听共同使用这一绑定。Git 比较在原输入侧捕获同一路由，并让需要合并的在途比较请求共享该目标。独立恢复时重新验证原有选择，无法唯一定位时进入原连接选择流程。持久资源 URI 和工作副本标识继续使用稳定资源归属。[上游工作副本](../../../reference_repo/vscode/src/vs/workbench/services/textfile/common/textFileEditorModelManager.ts#L342) · [跨端路由](../../../docs/architecture/cross-end-routing.md)
2. **在原 registry 发布点交付结果。** 通过现有保存和投影切换边界区分提交前失败、已发布及后续通知或清理失败。使用实际发布的连接和 runtime 代际结算，保留原异常及必要的后续错误。调用方据此处理候选关闭或依赖核对，迁齐单条登记、重连、批量应用和 controller 的快照重判。长期 channel 从现有路由 owner 获取已校验的可拨号视图，继续管理自己的任务、对端身份、认证与重连。已有租约保护被替换的隧道至原引用排空。[提交点](../../../app/gateway/registry/persistence.py#L249) · [退役逻辑](../../../app/gateway/registry/remote.py#L183)
3. **跨端查询使用原路由引用。** 在 registry 已有引用边界一次取得精确目标、地址、认证与实际代际。搜索路径、目录导出和资源目录消费同一组结果。目录探测及必要的导出共用本次确认范围，失效时依原合同结束本次结果确认。响应体读完或取消结清后释放引用。现有查询层继续拥有 request ID、限额、镜像取舍、版本和 DTO 核对。重用现有路由引用和鉴权链，有限请求与长期 channel 继续使用各自生命周期。
4. **附件读和草稿写分属现有准入。** 预览从 Session 读准入进入附件读取，保留附件 owner 的会话／Thread 归属、现有原件及变体核验、物理占用与缓存生成。下载继续沿原文件交付，建立交付与实际取用分别复查原权限，正文保持原件引用保护。草稿删除所需消息引用读取器由装配提供给原业务操作，保留删除锁、引用、认领和 pin 的原判断。会话删除及归档继续由会话生命周期裁定。[会话读准入](../../../app/services/business/session_service.py#L252) · [文件响应保护](../../../app/api/workspace_file_response.py#L66) · [附件交付设计](../unify-file-transfers/design.md)
5. **离线诊断解释由载体 owner 提供。** 每个存储 owner 以只读入口提供现有字段的有界脱敏投影，按实际存储格式识别预期状态。按已识别版本区分合法缺失、空表、未知版本及应有结构损坏。CLI 组装输出，保留物理路径、来源 URI、错误归属、脱敏和既有字段含义。打开只读投影时复用明确的载体和版本入口，避开初始化、写入及自动迁移。[本机诊断约定](../../specs/virtual-resource-addressing/spec.md)
6. **OAuth 绑定本次调用。** 沿现有认证模块在 CSM 选择私有块和生成请求身份前取得本次账号及发送资格。冻结的非秘密来源供实际传输、响应标注和候选冷却使用。凭据留在发送边界的内存中，复用已有同账号刷新和代理；若最终发送凭据的账号不匹配，在发送前结束原尝试。需要改用另一账号时，通过原入口按新来源重新投影及封存，保留已封存原件和结果未知处理。单模型测试复用同一绑定。通过可控认证 fixture 验证，避免依赖真实账号或修改开发机凭据。[现行私有来源合同](../../specs/provider-model-configuration/spec.md)
7. **工具运行和尝试各自有可读身份。** 沿现有工具测试存储，用原 run ID 和 attempt ID 建立工作目录、结果与文件关联。结果摘要继续按运行聚合，原最新运行入口只选择要展示的运行。保留期内的后续尝试不能覆盖前一份证据。原存储负责保留期与释放，活跃运行与在途证据仍由其 owner 管理。证据缺失只报告该尝试的缺失，禁止借用另一次的文件。沿现有失败及脱敏规则写入，作用域仅限产品工具测试存储。
8. **准确率测试复用正式构造入口。** 用例沿原隔离目录、文件 owner、隔离权限和测试调用上下文装配。通过现有正式文件工具构造取得 `edit_file`、`apply_patch` 的模型可见定义及实际执行实现。验证正式构造改动时测试路径同步获得同样的名称、描述和参数结构。独立测试继续隔离模型候选选择、真实会话和工作区数据。
9. **目标复制 owner 发布可继续动作。** 目标 Backend 在原批次窗口按已提交事实决定下一步、允许重试的原因和已结算结果。Gateway 调用源捕获和目标操作，逐步复核现有路由、实际代际及授权，再提交原身份下的工作。可执行动作只供本次调用消费，路由跨 await 失效和陈旧动作仍由原 owner 核验。保留源已冻结计划、父优先、单会话发布原子性、已提交回执和取消／结果未知行为。Gateway 不另存批次或从响应状态码重新分类领域失败。[原复制设计](../relocate-default-workspace/design.md)
10. **共用 SQLite 事务收尾。** 在现有 SQLite 基础设施中提供对单个给定连接的事务作用域。保留读事务的 `BEGIN DEFERRED` 和写事务先取准入的 `BEGIN IMMEDIATE`。成功开启后由同一作用域管理提交和异常回滚。开启失败不得回滚调用方已持有的事务。事务体、提交前写入或 `COMMIT` 失败时，若本次事务仍活动则回滚。回滚失败时保留首错和清理诊断，由原连接 owner 隔离失效连接。两库保留原连接锁、错误语义和同库组合写入入口，嵌套操作继续用显式传入的现有事务连接，公共原语不自动重试、嵌套或协调多库事务。
    - 目录 `generation` 仍在写事务内推进一次，节点 revision 和导航 revision 仍按原各自的规则变化。并发校验与写入在同一事务内完成，由业务 owner 判断哪些写入需要 CAS。普通写入沿原调用合同，无需携带新增版本参数。
    - 目录失效和控制库协作通知由各库在提交成功后按原发布顺序处理。失败的通知按提交后失败报告，仍以已提交记录和现有结算规则处理，不能触发事务回滚、业务重放或丢弃待发布工作。公共原语不持有通知、回执或外部副作用状态。
    - 两库继续使用各自的 `PRAGMA user_version`、schema 检查、初始化及原升级入口。复用事务原语不提升结构版本、不生成迁移、不建立 `schema_migrations`。使用 `SQLiteStateDatabase` 的其他库继续由该设施执行 owner 显式登记的迁移，数据库结构或持久格式变化时才按原约定添加相应迁移。首批只收敛两库的运行时读写事务。[迁移执行](../../../app/core/sqlite_state.py#L459) · [版本与 worktree 约定](../../../docs/architecture/worktree-and-release-policy.md)
11. **用 SDK 等待模型流实际关闭。** 模型流的关闭入口沿既有 `run_cleanup_shielded` 等待同一个清理任务。待清理任务与挂起读取结清后，调用边界交还原取消或失败，附带必要的次错。正常关闭遭取消时仍向调用方传递取消。取消触发关闭时沿用当前流的取消语义。Provider 的事件解析及模型执行的状态结算留在原位置。[进程内释放合同](../../specs/context-injection-lifecycle/spec.md#requirement-进程内资源释放必须只有一个无业务决策的所有权机制)
12. **单文件发布共用文件系统操作。** 在 `atomic_fs` 和 `file_permissions` 收敛同目录临时文件、发布前权限、按原要求同步文件和目录、替换及失败清理。配置安装和控制面调用方保留符号链接策略、内容格式、Windows ACL 和实际持久性要求。替换前失败保持旧原件，清理次错保留在首错后。替换后同步失败要保留文件已替换这一事实，持久性失败沿原写入 owner 报告和结算。控制面可重建镜像沿原同步要求，避免只因切换实现新增刷盘。此切片以配置安装、Gateway 控制 JSON 和联邦凭据为首批。用户工作区文件的冲突验证和附件原件发布继续使用各自已有流程。
13. **短命命令沿现有监督层退出。** 内置 Python 工具继续在原 Backend 运行，保留解释器选择、`cwd` 和 `PYTHONPATH`。复用 `run_native_command` 所用的进程监督、终止确认及管道回收，沿用工具自身的期限和已声明的限制。脚本和相关资源在实际进程和管道任务结清后才释放。取消与超时沿原结果合同，包括超时已捕获输出和独立的 stdout／stderr 诊断。Windows 通过持有的实际进程或作业确认退出。长期服务接管和终端、Debug 插件进程树继续使用各自现有入口。[工具执行归属](../../specs/multi-target-extension-hosts/spec.md#requirement-python-工具条件脚本和视频预处理必须保持现有实现) · [服务关停设计](../converge-process-local-shutdown/design.md)
14. **同一 owner 合并等价读取。** 先由原 owner 确认本次目标以及有效授权、路由和读取窗口，再决定共享同一个在途任务。读取等价时，各等待者得到同一次计算出的结果或失败，但仍有各自等待期限、取消和响应身份。单个等待者取消不停止同等有效的其他等待者，owner 关闭或任务失效时沿原规则结清。任务完成后移除在途引用，原领域缓存仍各自管理。目录同步沿第 3 条的路由边界判断等价；MCP 管理基线沿原实例和管理读取范围判断等价。此处共用任务创建和收尾，不新增跨 owner 缓存、重试预算或常驻请求。[订阅恢复设计](../converge-realtime-subscription-recovery/design.md)

配置应用权继续复用现有申请、续租和结算入口。Session 操作租约按原 owner 处理接管和 fencing，外部资源租约按原派发和回执结算。两个租约的失效及结果未知语义留在各自领域。[配置应用权](../converge-config-apply-settlement/design.md) · [Session 接管](../../../app/core/session_control_operation_lease/operation_lease.py#L273) · [外部资源派发](../../../app/services/infrastructure/external_resource_leases/ledger.py#L223)

### 命名与文件归属

内部函数用实际执行的动作和返回时已达到的阶段命名。启动任务返回句柄、等待结果、提交、发送通知和完成持久化各有明确语义。跨 owner 传参时，用对象名限定容易混淆的版本、代际和任务。局部作用域已说明对象时沿用简洁命名。协议字段、公开接口和持久化列名沿本次变更的既有合同。

- **SQLite 事务。** 公共作用域可用 `sqlite_transaction()`，放在 `app/core/sqlite_state.py`。两个 store 各自保留原 `read_transaction()`、`write_transaction()`、业务版本和提交后通知。跨边界同时传递多个版本时，区分 `schema_version`、`expected_node_revision` 和 `catalog_generation`。
- **模型流取消。** SDK 的 `run_cleanup_shielded()` 等待清理，`app/core/cancelable_stream.py` 的 `close_async_stream()` 关闭流并交还原取消。区分 `read_task` 与 `close_task`，移除被 SDK 替代的 `_await_cleanup()`。
- **单文件发布。** `app/core/atomic_fs.py` 保留 `atomic_write_bytes()`，ACL 和私有权限归 `app/core/file_permissions.py`。诊断以 `replace`、`sync_directory` 区分内容已经替换和目录完成同步。安装器、控制存储和凭据模块各自维护格式与策略。
- **短命命令。** `run_native_command()` 及平台监督归 `app/runtime/`。分阶段调用用 `request_termination()` 表达发出终止请求，`wait_for_exit()` 表达等待实际退出。Python 工具的解释器选择和结果解释归 `app/agents/tools/python_execution.py`。
- **在途读取。** 目录确认的 `_request_sync()` 返回任务句柄，可用 `_get_or_start_catalog_sync()`；`_sync_workspace()` 等待并返回结果。MCP 可用 `_baseline_read_task` 指明它持有任务。公共任务操作归 `app/core/` 并发基础设施，目录读取和 MCP 基线继续在各自 owner 定义等价条件。

这些私有函数名用于说明语义。每个切片一起迁齐受影响的导入、直接调用、装配和测试替身，并删除已被替代的实现与引用。目录指引随实际职责或路径变化修订。

### 搜索期限和工作区 Git 命名

- **搜索期限。** `session_navigation/name_search_budget.py` 的 `NameSearchBudget` 已被名称、上下文正文、Trace、模型请求日志和 Gateway 查询共同使用。把它迁到双方可直接使用的纯搜索期限模块，可用 `app/core/search_deadline.py` 中的 `SearchDeadline` 表示共同的端到端期限。内部区分 UTC 期限和单调时钟期限，各领域仍负责自己的单页调度预算。沿用既有 HTTP 头、时间单位、上限和错误语义。 [现有期限实现](../../../app/services/business/session_navigation/name_search_budget.py) · [Gateway 查询使用](../../../app/gateway/search/scheduler.py#L45)
- **工作区 Git。** `workspace_files/git_status.py` 的 `WorkspaceGitStatus` 当前协调本地状态、写入、网络、历史和观察，可迁为同目录下的 `git_workspace.py` 和 `WorkspaceGit`。状态读取及状态 DTO 继续保留 `status` 名称。内部用能辨认副作用的入口区分等待网络结果与请求取消后等待。复用同一个运行记录、结果和错误映射，继续沿现有 GET 结果与 POST 取消入口。 [Git owner](../../../app/services/infrastructure/workspace_files/git_status.py#L104) · [等待和取消](../../../app/services/infrastructure/workspace_files/git_status.py#L536) · [API](../../../app/api/workspace.py#L533)

### 外部资源派发的内部命名

- `mark_operation_dispatched()` 在调用外部服务之前写入 `dispatching`，表示本次操作已落下派发意图，后续不能直接释放占用。用 `record_operation_dispatch_intent()` 表示这个写入时点。调用方确认原回执或确认请求未发出后，沿同一个 `finish_operation_dispatch()` 解除保护。可用 `release_lease` 标明其中可选的释放动作。[账本写入](../../../app/services/infrastructure/external_resource_leases/ledger.py#L223) · [实际派发边界](../../../app/services/business/workspace_resources/operations.py#L34)
- `acquire_operation()` 的 `turn_stream_id` 参数也接收管理操作、Fork、调试和 MCP 的持有者标识。调用参数及局部变量用 `holder_id`，原账本列 `turn_stream_id` 与索引继续承载同一值。实际 Turn 结束处仍可用 `turn_stream_id` 标明该调用持有者的来源。`operation_id` 继续标识这一次操作，`lease_id` 继续定位占用记录。[账本入口](../../../app/services/infrastructure/external_resource_leases/ledger.py#L198) · [资源管理调用](../../../app/services/business/workspace_resources/owner.py#L1152) · [调试调用](../../../app/services/infrastructure/node_debug/process/claim_runtime.py#L231)

### 联邦通信等待的传输与授权期限

来源 Workspace 按原业务规则冻结 `wait`，从同一预算产生本次联邦传输所需的显式期限。Gateway 复用现有联邦 deadline 及 grant 绑定，分别核对传输上限与执行所需的授权期限，保留时钟偏差余量、撤权及返回前的授权复核。入口与目标 Gateway 共享类型化的协议期限，移除各自索引 `body.query.deadline` 后换算的路径。Workspace 继续按冻结的单调时钟／UTC 合同裁决等待超时。终态恢复沿原等待身份和授权执行，传输余量或重连不会延长等待。 [原等待预算](../../../app/services/business/communication/wait.py#L138) · [入口计算](../../../app/gateway/federation/router.py#L136) · [目标授权](../../../app/gateway/federation/rpc.py#L821)

## Risks / Trade-offs

- 搜索和 Git 比较可能共用同一个模型。验证两个明确连接、同一文件、分屏、后台搜索、入口切换与连接撤销，检查观察及保存的真实上游和保存冲突行为。
- Gateway 只读任务使用原租约后参与排空。超时和取消须及时释放，保留现有请求与长流的不同额度和排空规则。确认两个目录请求属于同一次有效确认时再发布镜像。
- 缩略图可能触发按需生成。测试已有原件和实际生成两条路径，保住占用、长度限制及临界区。下载 Range 和完整响应沿已有交付处理。
- OAuth 同账号换令牌应继续工作，跨账号变更须在实际发送前核对。验证封存、出站身份、结果和冷却记录同源，凭据值不进入快照和日志。
- 工具测试既有证据保留范围、当前运行和观察预算继续适用。用真实运行入口测同一用例两次，核对分开的文件和回执，并量化诊断读取的附加开销。
- SQLite 事务切换复用两库的现有真实数据库装具。区分尚未开始、尚未提交和已提交三个失败位置，覆盖写锁竞争、`COMMIT` 失败、回滚失败及提交后通知失败。核对业务行、读快照、版本与通知时机，不以调用是否抛错推断数据库是否已提交。
- 普通场景沿现有交互预算，从真实入口到完整响应或实际可操作内容计时，计入内部路由、HTTP、重试和序列化。诊断样本明确区分服务停机下的只读结果和格式错误。[交互延迟预算](../../specs/interactive-latency-budgets/spec.md)

## Migration Plan

依任务切片各自迁齐消费者，退休对应旧分支后再验收。编辑器使用期连接、SSH 代际和请求引用均沿现有运行时边界处理。离线诊断按各 owner 已支持的格式工作，数据库升级仍从原入口执行。SQLite 事务在两库各自的现有运行时入口一次切换，现有当前格式库直接打开。与当前正在实施的目录镜像、归档与附件传输对齐公开接口及回归场景。
