## Context

下面的现状依据源码调用点。双连接归档和替换插件的实际表现由实施验收核实。

| 模块 | 需要知道什么 | 不需要知道什么 | 如何被使用 | 当前耦合情况 |
| --- | --- | --- | --- | --- |
| 归档导航 | 本视图的稳定工作区身份、本次连接选择、目标和续点 | 当前 Thread 标签及其路由 | 列表动作与补读消费视图捕获的原路由 | 归档视图只存工作区 key。列表借当前会话连接，恢复用列表目标，打开和删除重新从当前会话解析。 [视图选择](../../../src/clients/workbench/src/sessions/navigation/navigationView.tsx#L137) · [条目动作](../../../src/clients/workbench/src/sessions/navigation/navigationView.tsx#L329) |
| 插件服务代理 | 连接、精确实例、声明的服务以及宿主批准的入口权限和传输属性 | 内置包的管理头、产物路径和领域策略 | 终端与浏览器的原宿主接线提供入口规则，代理持有路由和流租约 | 通用代理按 `backyard.developer-tools`、插件 ID 和子路径决定远程目标核验、原 Backend 管理权限、产物读取及事件流限制。 [管理分支](../../../app/gateway/server/service_plugin_proxy.py#L122) · [HTTP 分类](../../../app/gateway/server/service_plugin_proxy.py#L428) |
| 插件进程与通道 | 进程 owner 知道实例及代际。通道 owner 知道账号、provider 注册、发送及接管状态 | 通用进程无需解释 `channels.accounts`。通道无需直接操作进程槽 | 原生命周期 hook 传递精确实例和候选，原通道 owner 结算账号变化 | 进程运行时判断账号差异及接管对账。通道枚举 `runtime.slots` 并修改槽中的注册与 revision。 [进程应用](../../../app/gateway/runtime/service_plugins/runtime.py#L443) · [通道解析](../../../app/gateway/channels/runtime.py#L118) |
| Workspace 配置应用 | 原来源、候选、作用域、应用权、准备回执与已提交状态 | MCP 对插件的引用细节、参数差异和运行实例启动规则 | 原配置 owner 调用已有 prepare／publish，按候选身份跟踪领域回执 | 通用 reload 比较 MCP 和插件绑定／参数，预启动候选插件并记录副作用。 [候选准备](../../../app/services/infrastructure/config_service/config_reload.py#L266) · [差异判定](../../../app/services/infrastructure/config_service/config_reload.py#L677) |
| 浏览器截图与录制 | 产物身份、所属工作区、访问权限、实际正文和字节元数据 | 通用文件入口无需知道录制命名规则或插件私有目录 | 浏览器产物 owner 提供列举、定点读取和删除，复用文件交付通路 | 客户端在文件 `path` 中拼 `browser-capture:`。通用文件 API 解析此前缀，文件基础设施直接知道录制目录。 [客户端](../../../src/clients/workbench/src/resources/browserEditor.tsx#L113) · [文件 API](../../../app/api/workspace.py#L883) · [目录约定](../../../app/services/infrastructure/workspace_files/browser_captures.py#L19) |
| Fork 与资源继承 | 冻结选点、目标、显式选择、原发布身份、领域回执 | 资源实例关联、资格判断和数据格式 | Fork 从原资源入口取得预检和提交结果，按原操作聚合 | Fork 按 kind 选 Terminal／Browser，读取快照判断资格，关联后又读状态推断结果；发布响应还结算远端导出及任务复制。 [资源分派](../../../app/services/business/session_context_fork_service.py#L171) · [发布结果](../../../app/services/business/session_context_fork_service.py#L1144) |
| 持久任务运行详情 | 任务运行、原投递身份及被读取的正文、采用、执行结果 | Rollout payload 形状、解码与采集顺序 | 任务服务将原执行读取结果与任务自身配置及检查结果组合 | `inspect_run` 访问 `runtime._saver`，分辨 canonical 正文形状，再分开查询消费与执行结果。 [运行详情](../../../app/services/business/persistent_task_service.py#L206) |
| Gateway 会话目录镜像 | 已公开的目录投影、版本和新鲜度、原路由选择 | Workspace SQL 与业务写入规则 | 目录 owner 提供适用镜像或明确转向原权威范围 | Gateway 与 Workspace 分别以镜像索引和 SQL 支持分页，已有共享游标和搜索规则。通用代理仍识别目录路径、调用镜像并转换游标错误。 [代理分派](../../../app/gateway/server/workspace_proxy.py#L538) · [权威分页](../../../app/services/business/session_navigation/read_service.py#L86) |
| Workspace 业务默认配置 | 工作区有效配置、发行包内置 Skill 组、历史读取窗口与投影 | Gateway 启动方式、代理跳数 | Skill 目录与历史读取服务消费原 Workspace 配置快照 | Gateway 启动 Backend 时注入 Skill 组环境变量，并在通用代理逐跳注入历史策略请求头。 [启动参数](../../../app/gateway/runtime/local_workspace.py#L488) · [代理注入](../../../app/gateway/server/workspace_proxy.py#L203) |

## Goals / Non-Goals

消费者使用原 owner 的目标、已提交结果或可验证的投影。保留现有进程管理、共享实时传输、领域游标、资源授权与操作幂等。表中各条链路独立验证。扩展任意第三方服务、通用贡献总线、跨 owner 事务及新持久账本超出本次范围。

## Decisions

1. **归档视图捕获原连接。** 沿现有 Workbench 连接选择和请求身份类型保存本视图目标，菜单入口随原选择传递明确连接。只有稳定工作区身份时沿原 Gateway 解析，歧义由既有选择入口处理。归档列表、底层目录观察、打开及动作参数都从同一原目标派生。破坏性操作在打开确认对话框前固定路由和条目。切换归档视图目标时，按工作区及连接隔离分页、在途读取、版本和结果通知。连接失效由入口 Gateway 决定，按原错误交付。归档目录状态机和操作 ID 仍由归档 owner 持有。 [跨端路由](../../../docs/architecture/cross-end-routing.md)
2. **在现有插件服务接线注册入口规则。** 先清点内置终端和浏览器的管理、只读产物、观察及字节流入口，把子路径和领域授权规则放回相应宿主接线。入站规则由宿主按方法、规范服务路径及实例选择；声明和请求提供的数据只参与原身份解析。入口 Gateway 在转发前核验显式连接与工作区关联，目标端继续核验本机 Backend 管理身份、浏览器 actor、一次性附加凭据及实际业务权限。复用原权限失效观察和流租约。以插件版本替换和两条远端连接验证接入边界。
3. **通道拥有账号差异与登记状态。** 让现有 channel hook 消费冻结的实例和候选配置，判断账号原位更新、正常接管对账或仍需走原进程应用策略。通道 owner 用现有配置 revision 与精确实例标识管理登记，通过进程 owner 的实例结果核对存活状态。结果写回前沿原绑定串行边界复核代际及配置 revision。撤销准入、过程失败、正常接管及退出沿原生命周期结算。沿现有 hook 和恢复入口迁齐通道对进程槽的直接读写。
4. **配置事务交付领域准备结果。** Workspace 的文件监听、候选身份、CAS、应用权和发布继续在原配置 owner。MCP owner 判断哪些引用受影响，插件 owner 核对实际绑定、版本和就绪。调用会产生外部副作用的准备前，沿原应用 journal 写意图；用同一候选、尝试、绑定和实例身份记录准备回执。保留 active 配置快照与 MCP publication 的共同发布边界。恢复沿原意图核验结果并由有权 owner 结算，结果待核实时沿用现有待恢复状态。跳过与插件和 MCP 无关的运行操作。 [现行配置生命周期](../../../docs/architecture/runtime-distribution.md#配置生命周期)
5. **浏览器产物复用领域寻址与文件交付。** 将已发布截图和录制接入实际 owner 和资源分派，保留已发布产物 ID、正文及所属工作区。由原 owner 提供列表、删除及定点读取。现有下载交接记录保存精确 URI、原目标和连接，交付时复核原授权。联邦读取沿 `read`，删除沿 `file_write`。迁齐独立 attach、Workbench 和原生下载交接才退休内部伪路径分支，复用同一实体及磁盘布局。发布范围内若存在外部旧调用，先按项目发布基线核实入口合同。 [统一文件操作](../../specs/resource-file-operations/spec.md)
6. **Fork 消费领域回执。** 原预检及提交点调用对应 owner 的已有操作，确有缺口时补精确结果。资源 owner 在真实关联时核对作用域和版本，并分别给出原提交回执及当下关联可用性。Task owner 处理目标端任务复制；远端制品仍由来源 owner 保留，目标发出的释放请求必须有原发布或中止终态。Fork 保持冻结来源、目标发布和幂等事实，按原操作聚合结果。恢复沿原任务复制或远端释放续点处理，保留已发布目标。普通分支只走所选范围。
7. **运行详情直接读取权威投影。** 用原工作区及投递回执中的 Session、Thread、Item 和适用的来源版本／执行身份调用 Rollout 的只读入口。事件按 Item 定位，状态按来源和 revision 定位，采用证据取实际派发的封存请求。采用者和任务绑定执行是两份事实，分别使用已有的身份和结果字段。Rollout 内复用原读取快照取得对应事实；任务侧使用原运行冻结配置、触发和检查结果。移除服务层经 runtime 访问 saver 的路径。
8. **目录入口消费公开镜像。** Gateway 现有目录读取入口负责同一 owner 的镜像资格、版本和适用范围。共享现有纯目录排序、游标和错误合同，Workspace SQL 仍查询原 catalog，Gateway 只维护原公开投影。保留最低提交版本、过期游标、离线标记、撤权失效和同步合并。入口 Gateway 先完成路由和授权，再将显式连接请求交该连接；入口的缓存只服务符合原条件的镜像读取。确认读取按原权威范围补读，无需等待完整镜像导出。
9. **Workspace 从自己的配置来源读取业务默认值。** 将发行包默认 Skill 组移到 `workspace_inline.jsonc`，由原 Workspace 配置链解析，沿现有 Skill 目录发布和激活边界使用。组名和发行包资源继续沿现有规则校验。移除 Gateway 配置项与 `BACKYARD_DEFAULT_SKILL_GROUPS` 传递。Gateway 用户 Skill、插件 Skill 仍由各自来源发布。历史策略同样从所属 Workspace 的已提交配置读取，复用原会话／Thread 的历史服务和请求级显式分页参数。迁齐 bootstrap、Session／Thread 历史及游标消费者后，移除 Gateway 历史配置和 `X-Backyard-History-Loading` 的写入与读取；外部同名请求头不得决定策略。归属迁移时逐个入口核对当前实际缺省行为，保留 bootstrap 最新一轮、分页和锚点各自的默认值、显式参数及现有预算。 [Skill 目录](../../../app/agents/skill_catalog.py#L174) · [历史入口](../../../app/api/session_turns.py#L190)

10. **按工作区隔离目录镜像加载故障。** 目录镜像服务在单个工作区的快照加载边界处理权限、读取和解码错误，记录所属 Gateway、工作区及失败原因，并将镜像标为不可用。其余镜像继续加载，单份派生快照故障不阻塞 Gateway 启动或候选接管。该工作区在线时，目录入口沿原授权和连接读取所需权威范围，无须等待镜像修复。目标不可达或权威读取失败时，明确返回实际失败。沿现有同步链路用有效的公开快照恢复镜像资格，继续遵守版本、新鲜度和撤权规则。 [启动入口](../../../app/gateway/lifespan.py#L705) · [快照加载](../../../app/gateway/control/catalog_search.py#L155)
11. **HTML 预览由浏览器入口声明额外授权。** 由现有浏览器专用入口或宿主接线声明 `open-html` 所需的联邦 `read`，目标 Gateway 在使用文件前核对该连接的授予范围。目标 Workspace 的原文件读取入口校验资源 URI、工作区归属与实际文件访问权限。通用代理复用路由和授权机制，移除解析浏览器请求正文以辨别操作的分支。普通网页打开、标签切换等仍使用已有浏览器权限，转发继续沿用户选择的连接。 [代理解析](../../../app/gateway/server/workspace_proxy.py#L458) · [浏览器操作入口](../../../app/api/resources.py#L454)

12. **联邦会话发现使用权威定点查询。** Gateway 按请求的 Gateway、工作区及现有发现授权限定候选，再查询各候选 Workspace。已指定工作区时不访问该 Gateway 上的其它工作区；未指定时只在既有授权与期限内查询候选。由原会话目录 owner 一次给出符合现有发现规则的会话身份及其权威 main Thread，复用现有精确读取。移除 Gateway 下载完整目录、扫描节点及随后补查 main Thread 的链路。保留联邦扇出上限、撤权、歧义和不可解析合同。候选查询失败沿原错误语义处理，不能当作无匹配并据此确认唯一结果。 [当前目录查询](../../../app/gateway/federation/workspace_port.py#L98) · [当前候选过滤](../../../app/gateway/federation/rpc.py#L1011)
13. **原生目录导航共用同机执行路由。** Gateway 范围的原生目录继续由原生 Gateway 持有 URI 根绑定。HTTP 与联邦导航统一经现有路由 owner 选择并固定有资格的同机 Workspace 文件服务，复用相同的目标、可用性和租约检查。请求已有合法的明确执行路由时沿该路由；不可用时按原错误返回。文件服务负责读取和权限校验，执行身份不进入目录 URI 或绑定。去掉两个导航入口独立按 UUID 选执行进程的分支。 [本机导航](../../../app/gateway/server/resource_navigation.py#L140) · [联邦导航](../../../app/gateway/federation/workspace_port.py#L445) · [根绑定合同](../../specs/virtual-resource-addressing/spec.md#requirement-原生目录根绑定必须由目标-gateway-唯一持有)

14. **Workspace 配置 owner 决定受控重启的候选。** 由原配置 owner 提供无副作用的类型化准备结果，区分普通重启、待启动候选和可重试候选。Gateway 在产生配置副作用前核对原配置写授权，继续负责进程组排空与路由租约。排空获准后，由 Workspace 按原候选和版本条件取得启动契约，允许重试时才轮换代次与 fencing token。排空受阻时保留原候选身份、代次和状态。新进程通过完整组健康校验后，把其中已校验的同一 `config_proof` 连同候选身份交回 Workspace 提升，正常成功路径无需第二次读取 `/health`。保留进程与挂载核验、候选证明匹配、原 CAS 及结果未知恢复。移除 Gateway 从展示状态推断配置步骤、手写启动字段清单及自行构造配置证明的代码。 [当前准备](../../../app/gateway/runtime/controller.py#L272) · [完整组健康检查](../../../app/gateway/runtime/local_workspace.py#L302) · [应用权与结算](../converge-config-apply-settlement/design.md)
15. **DAP 转发交付原调试目标。** Gateway 按显式连接解析目标 Gateway 与 Workspace、核验原授权并持有 WebSocket 租约。原调试服务根据 Thread 或 Workspace 方案身份绑定确切 `run_id`，在该处决定业务归属及拒绝原因。代理传递业务参数，去掉代理层对两种归属形态的互斥分支。 [代理入口](../../../app/gateway/server/workspace_proxy.py#L1002) · [调试 owner](../../../app/services/infrastructure/node_debug/service.py#L401)
16. **进程 owner 结算插件交接。** 沿原范围应用入口返回各绑定的实际就绪或停止结果，携带所属范围、配置 revision 和适用的实例身份。声明式插件、运行插件、禁用绑定以及停止失败由进程 owner 自行判定。启动交接、普通刷新、停止和移除使用同一结果来源，交接层移除为了推断结果而枚举 `runtime.slots` 的路径。范围失败仍可查看具体绑定诊断。独立业务可按原启动合同继续。 [范围应用](../../../app/gateway/runtime/service_plugins/runtime.py#L447) · [交接结果](../../../app/gateway/plugins/workspaces.py#L263)
17. **会话投影消费统一身份和权威名称。** 将会话上下文的规范 URI 与资源身份对应规则集中到可供 DTO、搜索和 Workspace 使用的纯合同，沿用 [会话上下文资源寻址](../../specs/session-context-resource-addressing/spec.md)。Gateway 继续核对请求工作区、结果类别、额度和 grant audience。Workspace 原服务继续负责实际资源存在性、访问和领域匹配。`/api/gateway/resources` 的会话 ID 与标题分别消费对应的权威字段。资源列表未交付名称时，现有可空 `session_title` 返回 `null`，移除以会话 ID 充当标题的赋值，无需逐条补读目录。 [搜索结果核验](../../../app/gateway/search/scheduler.py#L263) · [授权目标](../../../app/schemas/gateway/federation_targets.py#L38) · [资源目录](../../../app/gateway/control/resource_catalog.py#L92)

### 工作区身份、选择与路由命名

- `workspaceId`／`workspace_id` 表示后端原生 UUID。`workspaceKey` 表示 Gateway 与工作区共同构成的稳定键，`workspaceRequestKey`／`workspaceRequestTarget` 表示可携带显式连接的请求目标。Thread 资源区和观察代码分别调整把组合键叫作 `workspaceId` 的局部变量、属性和受影响的客户端入口。Gateway 启动时，把实际为 `WorkspaceKey` 的 `requested_active_workspace_id` 改用 `requested_active_workspace_key`。既有请求头、资源 URI、持久身份及路由选择规则继续沿原合同。 [Thread 资源区](../../../src/clients/workbench/src/sessions/resourceView.tsx#L163) · [Thread 观察](../../../src/clients/workbench/src/sessions/threadAttention.ts#L62) · [Gateway 启动](../../../app/gateway/server/bootstrap.py#L366)
- `GatewaySearchWorkspaceOwnerDTO` 的 Python 定义虽然在搜索 schema 下，实际还供注册、导航、诊断和运行组使用。将同一个 Python 声明归位到 Gateway 通用工作区身份 schema，所属模块体现稳定归属。OpenAPI 组件与 protobuf 沿用既有公开类型名和字段。 [身份声明](../../../app/schemas/gateway/workspace_identity.py#L13) · [注册表使用](../../../app/gateway/registry/owners.py#L7)

### 会话目录的提交版本、投影规则和视图版本

- `catalog_revision` 是 SQLite 目录提交序号。`CATALOG_PROJECTION_REVISION` 是投影规则版本标记，可用 `CATALOG_PROJECTION_RULES_VERSION`。`catalog_projection_revision()` 将两者组合为用于分页游标和镜像确认的 token，可用 `compute_catalog_view_revision()`。版本探测的 `projection_revision` 承载规则标记，导航快照的同名字段承载组合 token。读到内部后分别用 `projection_rules_version` 和 `catalog_view_revision`，沿用原 JSON 字段、取值和 token 算法。[组合函数](../../../app/services/business/session_navigation/catalog_query.py#L23) · [版本探测](../../../app/services/business/session_navigation/read_service.py#L72) · [导航快照](../../../app/services/business/session_navigation/service.py#L329)
- Gateway 的 `_read_authoritative_version()` 返回已确认的目录快照，镜像过期时还会下载并保存权威导出。用 `_confirm_catalog_snapshot()` 说明返回结果，继续经原确认任务和原路由获取。[镜像确认](../../../app/gateway/control/catalog_search.py#L363)

### 联邦授权的校验、准入和首次使用

- `_verify_inbound_grant()` 除了校验 grant，还检查当前通道和策略并记录 nonce 的首次使用，适合用 `_admit_inbound_grant()`。同一路径的 `_verify_grant_current()` 在长等待前和调用后复核签名绑定与剩余有效期，可用 `_reverify_grant_binding()`；调用点仍按原顺序另行调用当前策略检查。[首次准入与复核](../../../app/gateway/federation/rpc.py#L1072) · [长等待及返回边界](../../../app/gateway/federation/rpc.py#L821)
- 存储层 `adopt_grant()` 持久记录已准入 grant 的首次使用，建议用 `record_grant_first_use()`。继续在原事务中提交 nonce 和请求摘要，并沿用同 nonce 重放或正文冲突的原错误。[首次使用记录](../../../app/gateway/federation/store.py#L106)

### 插件候选的应用权

原 Workspace 在准备意图登记和实际准入之间继续使用现有应用权，按候选、尝试、绑定及当前 fencing token 确认本次准备资格。Gateway 在允许插件进程产生副作用的边界消费这个确认，继续核对本机调用身份、目标代际、精确包版本和运行绑定。移除持拓扑锁回读完整插件快照并比较旧绑定和 revision 的路径。快照版本可以确认读取来源，应用权仍由原 owner 确认。先核对同一次准备是否已有回执，已受理但结果未知时沿原准备记录恢复。 [当前 Gateway 准入](../../../app/gateway/plugins/workspaces.py#L102) · [Workspace 应用权](../../../app/services/infrastructure/config/apply_settlement.py#L232)

### 卸载与清理的 Workspace 引用

由原 Workspace 配置 owner 接收本批待查包版本，返回匹配的 active／pending 引用和来源。手动卸载、清理预览和自动清理共用引用读取。剥离运行接管快照、插件参数和其它包版本数据，停止成员可用的既有引用证据继续按原规则使用。安装 owner 仍结合实例、模板、冻结创建意图和读取 lease 判定删除资格。保留原拓扑／删除互斥及入锁后必要的复核，锁内只读取本次删除所需事实。无法核实的引用保留对应候选包并指出来源，不为核验启动 Backend。 [安装清理](../../../app/gateway/plugins/package_retention.py#L96) · [Workspace 引用](../../../app/gateway/plugins/workspaces.py#L383)

### 升级与维护状态及动作

Gateway 汇总原 owner 返回的升级单元，校验响应的工作区身份与路由归属。工作区名称可从登记补充。连接失败、身份不符和状态回执无效显示为对应来源的读取失败，其它来源仍可展示。任务 owner 提供当前适用的动作及其目标，Workbench 依据该结果显示暂停、继续和重试，直接把所选目标交给 Gateway。注册表的只读预检出错时沿实际 owner 的恢复入口引导。Gateway 本地协调器的动作返回同一次动作结果，面板应用该结果或按需刷新受影响的状态。一次动作不触发两次全量汇总，Workspace 的迁移与恢复仍沿原入口执行。 [当前聚合](../../../app/gateway/routes/maintenance.py#L40) · [动作回执消费](../../../src/clients/workbench/src/settings/management/management.tsx#L353) · [当前重试按钮](../../../src/clients/web/src/components/settings/MaintenanceSettings.tsx#L95)

## Risks / Trade-offs

- 迁移插件业务入口时，授权规则随全部消费者一起迁齐。用业务权限、本机 Backend 管理身份、显式远端连接和旧实例失效的结果核验原边界。
- 插件接管与配置结果未知时，只沿原实例和原候选记录结算。原结果仍未知时明确报告。候选失败仅由相应 owner 处理已发生副作用。
- 镜像与 Task 投影的查询范围应能从请求身份及版本解释。真实入口验收到完整解码响应或正确对象可操作，沿既有更严格预算，计入所有内部请求与补读。 [交互延迟预算](../../specs/interactive-latency-budgets/spec.md)

## Migration Plan

先交付归档连接，再按任务切片迁齐生产入口并移除对应旧分支。归档事务、候选应用权、插件源码发布及 Fork I/O 的任务继续放在关联变更。涉及历史格式、对外交付入口或终止行为的变更先核对受支持发布基线，再沿原 owner 的已有升级和恢复约定处理。

迁移业务默认值前，核对受支持发布基线中可声明的 Gateway 覆盖。仅在已有数据支持合同要求时走显式配置迁移，保留可无损对应的用户值；生产读取只使用 Workspace 来源。
