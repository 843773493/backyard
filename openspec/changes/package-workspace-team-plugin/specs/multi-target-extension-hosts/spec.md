## MODIFIED Requirements

### Requirement: 插件包必须采用多插件自有格式并退出旧扩展执行体系

插件包 Plugin Package SHALL 是标准 .zip 包或同结构显式开发目录，根 plugin.jsonc 声明 manifest_version、package_id、version、名称说明、extension_contract_version、plugins 及目标制品兼容信息。每个插件 Plugin SHALL 声明包内唯一 id（外部绑定的 plugin_id，与 package_id 共同确定逻辑插件）、名称、固定 gateway／workspace instance_scope、requires 与 contributes；独立进程插件须声明 Python／Node runtime、相对包根入口及参数数组和 management_protocol_version。随附 Workspace 进程内插件须明确声明该执行方式、包内入口和适用的宿主合同。纯声明插件无运行入口。贡献 Contribution 全部归 plugins[].contributes；运行实例 Runtime Instance 属于精确插件绑定。系统 MUST NOT 保留根级 runtime／entrypoint／scope／contributes、components／component_id、modules／features 双套模型或开发格式兼容。名称不能代替稳定 ID，入口不能为 shell 字符串。

包是整体安装／版本／卸载单位，插件是独立开启／关闭单位；独立进程插件可以单独重启，随附 Workspace 进程内插件由 Workspace 应用启停。同包运行插件分别使用独立实例，插件内工具和 Skill 共用该插件生命周期，纯声明插件无运行入口。随附制品的版本及可用管理动作遵循 `plugin-source-packaging` 和 `mcp-installation-management` 的发行约束。系统 SHALL 删除项目接入的 VSIX、市场、用户 Extension Host／vscode API／RPC 和旧动态 Provider，保留原 Workbench、内置贡献及业务实现。

#### Scenario: 一个包内两个插件独立运行
- **WHEN** 用户安装含终端与浏览器插件的合法包，只开启终端，再开启／重启浏览器
- **THEN** 包只有一份安装版本，两个代码插件使用独立入口及实例；浏览器动作不改变终端实例／输出，关闭浏览器不撤销终端贡献

#### Scenario: 声明插件与旧格式拒绝
- **WHEN** 用户启用没有运行字段的合法 Skill／菜单插件，或提交根级单入口旧设计、components／component_id 或 modules／features 格式、改名 VSIX 或未知合同
- **THEN** 声明插件无需进程可用；其他输入在发布前明确拒绝，不转换或启动旧宿主，不部分安装非法包

### Requirement: Backend 与客户端必须经 Gateway 访问精确服务实例

Backend SHALL 只通过 Gateway 的具名 HTTP／流式服务路由消费独立进程插件，不直接创建这些插件、MCP stdio、Node 调试目标或安装子进程，也不保存插件监听端口。随附 Workspace 进程内插件由原生 Workspace 通过本地公开能力接入，客户端与联邦访问仍经现有 Gateway 路由。python_exec、持续任务条件脚本、视频预处理 ffmpeg SHALL 保留现有 Backend 调用与执行，不受上述插件执行迁移要求影响。Terminal／Browser 交互与 Debug 通道 SHALL 同样经 Gateway，Debug 业务准入仍经过 Backend 原 owner。目标由稳定 Gateway、package_id／plugin_id、service_id、合法 workspace 和运行 instance_id 解析；未知、离线或旧运行身份 MUST 明确失败，不选择同名新实例、活动工作区、本机端口或任意请求 URL。

Gateway SHALL 仅处理授权、路由及托管，不解释 Agent 工具策略、不保存工作区业务状态；原服务继续管理 PTY／浏览器／stdio 子进程和领域状态，原 Backend owner 处理会话关联与结果。

#### Scenario: 三种服务均经真实 Gateway
- **WHEN** Backend 调用 MCP、创建终端或操作浏览器，客户端随后附加终端／浏览器流
- **THEN** 所有连接均经过目标 Gateway 到同一服务实例，保留资源身份、顺序、流控和原错误；这三条执行链没有 Backend 子进程或服务端口旁路

### Requirement: 插件绑定必须支持 Gateway 和工作区两种明确范围

插件 SHALL 固定声明 gateway 或 workspace instance_scope。gateway 插件在原生 Gateway 绑定下单实例，workspace 插件按精确工作区独立运行；package_id／plugin_id／原生 Gateway／必要 workspace_id 组合 SHALL 只有一个生命周期槽位，确切包版本是该槽位属性及注册调用核验值，不得按版本并行创建第二槽位。每绑定持有确切包版本，service_id 仅为插件内协议路由，不另有启用开关。共享包或 Gateway 实例不共享业务权限／凭据。纯声明插件使用相同范围和开关但无进程实例。

已启用 Gateway 插件 SHALL 随 Gateway 生命周期恢复，已启用 workspace 插件随所属工作区运行时恢复／完整停止；新启动所需的已提交非秘密绑定 SHALL 由 Workspace 配置 owner 重新认证交付，尚未交付则等待，不读 .boxteam 或从旧进程／库存推断 enabled。Backend 单独重启或 Gateway 正常换代时，已核实的独立进程实例沿原接管合同保留，不因暂待交接而停止、改绑或重复启动。Workspace 进程内实例随所属 Workspace 生命周期停止及恢复，原 Workspace 未退出时 Gateway 换代不替换实例。Backend 单独重启、页面关闭、Tab／导航切换不得改变 enabled。页面和导航变化不停止任何插件。普通工具、命令、Skill 访问及管理读取 MUST NOT 启动任何插件；新建工作区默认值不是第三种运行范围。

Workspace 配置 owner SHALL 向本地随附插件装配直接提供已提交绑定。Workspace SHALL 从当前发行已核验的本地制品装配随附实例，状态通过原受认证路径交付 Gateway 观察。随附绑定不得加入 Gateway 独立进程的启动、接管或等待交接集合；Gateway 暂不可达或尚未收到状态时，不影响该随附实例装配或普通 Workspace 就绪。当前绑定的制品、宿主或入口验证失败 SHALL 由 Workspace 报告该插件不可用。现有独立进程插件的交接合同继续适用。

#### Scenario: 工作区配置 owner 尚未交付恢复绑定
- **WHEN** Gateway 完整重启，而目标 Workspace owner 尚未就绪，或只是 Backend 单独重启
- **THEN** 前者等待认证配置交接后才新启动，不读工作区目录或猜测开关；后者保留已有核实的独立进程实例，不因暂时断连新建／关闭独立进程插件；Workspace 进程内实例在原代次结算后由 Workspace 恢复

#### Scenario: 同包跨范围和跨工作区隔离
- **WHEN** 同包有一个 gateway 插件和一个 workspace 插件，A1／A2 均启用同一个独立进程型工作区插件
- **THEN** Gateway 插件一个实例，workspace 插件两个实例。A1 关闭只停止 A1 对应实例和贡献。Backend 单独重启保留已核实的独立进程实例，Workspace 重新装配其进程内实例

#### Scenario: 首次挂载仅有随附绑定时 Gateway 观察未完成

- **WHEN** Workspace 从已核验制品启动，仅有随附团队绑定，Gateway 状态交接延迟或不可达
- **THEN** 普通 Workspace 就绪及团队本地装配不等待 Gateway 的插件交接确认。恢复连接后，Gateway 从原 Workspace 读取该代次的完整状态并续接事件，团队仍使用原实例

### Requirement: 所有服务必须实现统一且有版本的管理合同

独立进程插件 SHALL 提供匹配实例身份的 ready、status、shutdown、诊断配置 apply／status 和所声明统计能力；ready／status 管理回执 SHALL 以插件实例为身份，报告 package_id、包版本、plugin_id、scope、instance_id、管理及扩展合同版本、能力和可为空的服务清单；仅有命令代码时不要求服务，service_id 只用于清单和具体业务路由，不作为插件管理单值身份。纯声明插件 SHALL 使用独立贡献状态，不伪造运行中进程或 ready。独立进程的启动、接管、配置应用和停止 SHALL 复用现有进程 owner 与跨平台原语，不建立第二进程管理器、通用远程 shell 或插件业务数据库。

随附 Workspace 进程内插件 SHALL 由原生 Workspace 提供相同实例身份、版本和适用能力的管理事实。实际就绪由完成初始化和贡献注册证明，停止由原运行句柄释放及在途工作结算证明。状态不得伪造插件 PID、独立退出码、管理端口或不适用的诊断能力。

运行状态 SHALL 为 stopped／starting／ready／stopping／failed，连接状态独立报告；进程已创建不等于 ready，断连不等于进程死亡。完整停止 SHALL 在一个总期限内停止新准入、处理在途工作。独立进程插件须关闭实际子进程并核实退出；随附 Workspace 进程内插件须由 Workspace 按原代次核实工作和句柄已结算。失败保留具体阶段和原错误，不伪报已停止。

#### Scenario: Python 与 Node 就绪及退出行为一致
- **WHEN** 两种实现返回错误协议／实例回执，或停止 ACK 后子进程仍存活
- **THEN** 前者不得发布 ready，后者不得报告 stopped；相同合同测试适用于两种运行时，错误沿原进程诊断可见

### Requirement: 插件启停必须只由开关和所属生命周期驱动

enabled SHALL 是原配置 owner 持有的插件期望状态，实际 stopped／starting／ready／stopping／failed 单独报告。独立进程插件开启保存 true 并在所属范围运行时可用后启动。关闭保存 false 后停止新工具／命令／Skill 使用准入，在一个总期限内取消在途、关闭自有资源并核实进程退出。独立插件重启仅作用于已开启的独立进程插件，先核退出再启动新身份，保持 enabled。团队插件启停 SHALL 由目标 Workspace 在绑定修订提交后应用到本地实例，无须重启 Backend。范围尚未运行显示等待，启动失败保留 enabled=true 和原错误。崩溃不循环拉起；根据宿主类型支持显式恢复或所属完整生命周期恢复。

插件绑定的开关／重启 SHALL 由原 owner 依配置 revision 串行处理；启动中关闭、停止中开启不得双起，旧 ready／回执不能复活已停用实例。纯声明插件开启只发布资源、关闭撤销新准入。工具／命令／Skill MUST NOT 隐式开启或启动插件，系统 MUST NOT 提供首次调用、automatic／on_demand／manual 多策略或要求普通调用者取得启停管理权限；未就绪直接返回实际状态。

#### Scenario: 启动中关闭与旧就绪回执
- **WHEN** 独立进程插件开启提交后启动未完成，用户关闭。旧进程随后返回 ready，并有工具调用到达
- **THEN** 原 owner 按最新期望停止该绑定自有进程，旧 ready 不发布工具，调用返回关闭／停止中状态且不重新启动，兄弟插件不受影响

#### Scenario: 已关闭插件收到命令或 Skill 加载
- **WHEN** 仅有业务权限的主体调用已关闭插件命令／工具或尝试新加载其 Skill
- **THEN** 返回实际不可用原因，零启动／重启／新注册；开启后合法业务调用不另要求该主体拥有进程管理权

#### Scenario: 停止失败与重启不得重叠
- **WHEN** 关闭时原目标未能退出，随后用户请求开启或重启
- **THEN** 显示原存活／失败事实并阻止新实例与旧进程重叠，核实退出后才启动一次，不按每层重新给予完整等待预算

### Requirement: 插件管理 UI 必须按插件包分组并在明确范围管理插件

UI SHALL 复用原管理列表／详情及目标选择器，包级按原生安装 owner 提供的可用动作展示安装／整体更新／卸载及受限原因，包内按插件展示固定范围、启用开关和原生命周期允许的重启，各运行实例分别提供状态、日志和错误；组标题的全部启用／停用只是批量操作。仅有“当前 Gateway”“当前工作区”“新建工作区默认值”三类管理对象；最后一项只编辑创建模板，不操作当前实例。用户不能在 workspace 面板误关共享 Gateway 插件。纯声明插件显示启用状态而不伪造进程 ready。

包级全部开启／关闭 SHALL 只纳入当前管理目标中固定 scope 匹配的插件，执行前列出纳入及排除项：Gateway 视图排除 workspace 插件，工作区及新建默认值视图排除 gateway 插件，模板批量只写模板；不跨范围隐式追加。已绑定项 SHALL 保留各自确切版本和跟随意图，未绑定项使用用户明确选择的包版本；仅随应用更新的包由原生发行清单解析确切制品；确认中列明每项版本，批量开关不得隐式切版。选择配置来源后若该项绑定版本已变化，SHALL 明确拒绝该项并要求刷新，继续独立处理其他项；切版仍为单独显式操作。范围内权限不足或执行失败仍逐项报告，不伪装成范围排除。操作 SHALL 返回逐项结果，不新增包级 enabled、跨插件事务或自动依赖启用。开关经后端配置 owner 提交，UI 不以本地状态冒充成功。列表目标变化影响后续新动作；详情、草稿、在途开关冻结原目标，焦点和迟到响应不改投。

插件绑定及运行实例的 API／UI 结果项 SHALL 显式携带原生 Gateway、scope、必要 workspace_id、package_id、plugin_id、确切包版本及适用的 instance_id；纯声明插件不伪造实例字段。安装库存仍按包报告，不因尚无绑定而要求 workspace 或实例。列表可按包分组，但不得把不同目标／版本的绑定合并成同一状态行。

#### Scenario: 混合范围插件包的批量操作
- **WHEN** 同一包包含 Gateway 与 workspace 插件，用户在当前工作区点击全部停用
- **THEN** 仅关闭该工作区的 workspace 插件，执行前列出 Gateway 插件因范围排除；Gateway、另一工作区及新建默认值均不被修改，范围内失败单独报告

#### Scenario: 新版本分组的批量开关不隐式切版
- **WHEN** v1 仍为当前绑定，用户安装 v2 后从 v2 分组批量停用或启用当前范围插件
- **THEN** 确认与提交仍为已绑定插件的 v1，未绑定插件才使用所选 v2；若来源选择期间某项已变为 v3，该项拒绝且不覆盖 v3，其余项独立完成

#### Scenario: 包内批量关闭部分失败
- **WHEN** 用户关闭当前工作区包内插件，其中一个成功停止，另一个停止失败，随后切换列表到另一工作区
- **THEN** 显示原工作区逐插件实际结果，失败者不伪报关闭，另一工作区不受影响，不创建包级混淆开关或回滚已完成操作

### Requirement: 注册与调用必须绑定目标和运行代际

逻辑贡献 SHALL 使用 package_id／plugin_id 命名空间下的稳定 ID，注册归属包含明确 Gateway、必要工作区、包版本和启用绑定；运行期注册另含 instance_id、registration_id 与通道代际。同绑定重复 ID、跨插件冒名必须拒绝；同插件在 A/B 或多个工作区的合法绑定不得互相覆盖。

标题／分类、命令 precondition、菜单 when 及默认键位 SHALL 沿发起编辑器／视图的 scoped context 和合法目标版本投影，并包含产品约束的范围及实际可用性条件；命令面板绑定打开时的业务上下文，无目标时沿原选择流程。原 MenuRegistry 的隐式面板条目不得绕过这些条件；同 ID 全局元数据不可由不同目标逐次覆盖，键位不可取最后注册目标的 precondition。动作接受前仍须核原绑定有效，不因焦点或版本变化改投，不建立第二命令目录。

#### Scenario: 同命令跨目标的界面与执行同时隔离
- **WHEN** A v1／B v2 的同逻辑命令具有不同标题、启用条件和默认键位，用户分别使用两者所属编辑器并关闭 A 绑定
- **THEN** 标题、菜单呈现、命令面板和键位条件分别反映原目标，实际执行也到同一绑定；零隐式跨目标面板项，关闭 A 不删 B 的投影或唯一 dispatcher，B 不采用 A 的旧标题及条件

同逻辑 ID 的包版本或声明内容变化 SHALL 沿原 owner 候选校验和发布边界替换旧注册，不得仅凭 ID 未变跳过更新。替换 SHALL 先完整校验并构建候选声明，失败不动原发布；实际登记时先释放本绑定旧句柄，再按固定引用顺序注册，意外失败只释放本次新增句柄、报告贡献发布失败并停止后续发布，不重建已释放旧句柄。跨 owner 保留并报告已经发生的真实结果，不增加注册事务、回滚栈或补偿框架。仍残留的旧版本贡献只供诊断，不冒充新版本可用。

支持独立切版的插件版本切换 SHALL 依次完成原 owner 候选预校验、原 writer CAS 提交期望并撤新业务准入、有代码插件停旧核退出再启新、按固定引用顺序发布贡献；纯声明跳过进程步骤。首次失败停止后续推进，停止失败不双起，新启动失败不自动恢复旧版；仅目标、绑定版本、贡献发布与适用运行状态一致才开放新使用。期望已提交时不自动回滚配置；用户通过代码插件显式重启、纯声明插件关闭再开启重新应用，选择旧版本是另一次显式配置操作，不新增版本组合账本或自动重试器。仅随应用发行的 Workspace 进程内插件由受支持的应用升级更换制品，按 Workspace 生命周期结算旧实例并核实新贡献就绪。

客户端 SHALL 消费含目标、确切版本及原注册代际的完整快照，相同身份不重复装配，变化时只替换该绑定原 Disposable 句柄。标题、条件、键位和 schema 从快照派生，沿原 Menu／ContextKey／Keybinding／Configuration 服务解释；不分别保存可变镜像、不建元数据代理体系或逐字段同步协议，不在普通交互前远端发现。移除一个绑定只释放该范围句柄，其余合法绑定及仍被引用的唯一命令 dispatcher 保持。

每个目标的首次装配 SHALL 向对应原 owner 提供完整当前快照，不能只依赖连接后的增量。首批按固定最小引用顺序先发布命令，再发布引用它们的菜单／快捷键；菜单位置沿已公布的产品位置，不能借顺序规则开放插件自建 submenu。配置 schema 在对应目标设置发现前由原配置 owner 发布，运行能力仍须真实 ready 和注册完成后可用。系统 MUST NOT 为此引入可配置依赖图或通用拓扑调度器。

#### Scenario: 首次连接在贡献已发布之后
- **WHEN** 插件已发布声明后新窗口才连接或原消费处理者才安装
- **THEN** 原 owner 从完整快照恢复该目标合法贡献，命令先于引用它的菜单／快捷键可见；不丢失连接前声明、不重复注册，也不把未就绪处理者标为可执行

#### Scenario: 同 ID 声明更新与另一目标保留
- **WHEN** A／B 使用同逻辑插件，A 切换包版本并改变同 ID 命令标题／菜单／快捷键，随后收到重复快照并解除 A 绑定
- **THEN** A 在本 owner 成功发布后反映新声明而零重复项，解除只移除 A 注册；B 仍按原版本可用，不全局清空 dispatcher，失败候选不伪报更新

#### Scenario: 预校验失败与实际注册失败分别收口
- **WHEN** A 的候选声明预校验失败，或已通过预校验、释放 A 旧句柄后登记菜单时意外失败
- **THEN** 前者保留 A 原发布；后者释放本次新增句柄并停止后续发布、报告 A 不可用，不重建已释放的旧句柄；B 的合法注册和已确认业务结果保持

#### Scenario: 停旧后新版本启动失败
- **WHEN** 同槽位切换到 v2，期望已提交且 v1 退出已核实，但 v2 启动失败
- **THEN** 保留期望 v2 和真实 failed，不自动启动 v1 或重试 v2；用户显式重启才重新应用，普通列表与工具调用均零启动

发起调用 SHALL 冻结编辑器／视图提供的目标、原 Session／Thread 等业务身份、command_id、参数、调用身份和剩余期限；无明确接收目标时先选择，不用最后注册者或稍后焦点决定。输入／输出、进度、错误、取消按具名 typed 合同处理，Gateway 只授权／路由到精确实例，业务 owner 继续判权。运行管理、安装权限和菜单 when 不代授业务访问；插件命令也不自动进入 Agent 工具目录。

#### Scenario: 多目标同命令与切换焦点
- **WHEN** A/B 安装相同插件和命令，用户从 B1 Thread 发起调用，随后切焦点到 A1
- **THEN** 调用及结果始终属于 B1 的原绑定，包含原业务身份和 request_id；A1 不收到调用，B 离线或实例失效不转投 A

#### Scenario: 旧实例回执不能污染新注册
- **WHEN** 实例重启或原注册已释放，旧调用返回进度／结果
- **THEN** 新注册和新调用不受该回执影响；原调用保留真实结果或结果未知，不按同名命令重发

## ADDED Requirements

### Requirement: 随附 Workspace 插件能从统一插件页管理

随附 Workspace 进程内插件 SHALL 使用现有安装库存、固定 Workspace scope、插件绑定和运行状态投影。只有当前应用认可的随附制品可以采用此执行方式。Gateway SHALL 复用现有目标、身份、权限与事件路由持有库存并投影原生 Workspace 的结果。Workspace 配置 owner SHALL 沿原工作区范围和修订提交期望 enabled。已安装、已保存待生效和当前运行状态 SHALL 分别展示，其他工作区及新建工作区模板不因当前工作区开关发生变化。

Workspace SHALL 以原生目标、workspace_id、package_id、plugin_id、确切包版本及运行代次识别实例。旧运行未完成结算时不创建重叠实例。配置提交修订确定操作所依据的启用期望。Workspace SHALL 在读取或校验制品之前为新的启动尝试分配运行代次。尚无实例的尝试只报告其代次、阶段与结果。停止失败仍归原停止操作及其代次。Gateway 和 Workbench SHALL 使用当前原生 Workspace 快照、提交修订、尝试或实例代次及现有事件顺序收敛运行状态，断线或事件断档沿既有快照恢复。配置内容摘要不能替代提交顺序。旧代次的 ready、失败和关闭回执不能覆盖当前事实。失败显示实际阶段与可用恢复动作。列表沿既有接口和实时订阅刷新，不触发启动、逐插件探测或额外轮询。

显式恢复 SHALL 指向原生 Workspace 观察到的配置修订及待恢复尝试。Workspace 在接受新操作时核对该尝试仍是当前且请求的动作仍适用。重复发送同一个已接受操作沿用原身份和回执。同一待恢复尝试已有相同操作进行时可返回该操作，之后从旧尝试发起的新操作 SHALL 返回冲突，客户端从原状态订阅或重连快照取得当前状态。重试启动核验当前启用期望，继续停用结算核验当前停用期望，两者共用原实例转换入口和状态来源。

团队开关及失败后的显式恢复 SHALL 复用原插件管理入口和配置权限，作用于所选原生 Workspace 的确切绑定。插件页 SHALL 分别展示配置提交和实例切换结果，沿原实时订阅更新，不为团队开关或恢复动作要求 Backend 重启、整组确认或 Backend 进程管理权限。Workspace 不在线时报告原生目标的实际状态，管理读取不得启动 Backend。

#### Scenario: 插件页保存团队开关后跟踪热启停

- **WHEN** 用户在 A 的插件页关闭团队，另一客户端观察 A，发起者随后切到 B
- **THEN** 两端按同一已提交修订观察 A 从停止中到已停用。B 的绑定和实例继续运行，迟到的 A 回执不覆盖 B 的页面或 A 的新代次

#### Scenario: 共享 Backend 中只有目标团队切换

- **WHEN** A 和 B 共享 Backend，B 有活动执行和待重启候选，拥有 A 插件及配置管理权限的操作者单独切换 A 的团队开关
- **THEN** Backend PID 和 generation 不变，只有 A 的团队绑定和实例发生相应变化。B 的活动执行、队列、团队代次和待重启候选保持原状态

#### Scenario: Workspace 实例初始化失败或 Gateway 换代

- **WHEN** 一个随附插件初始化失败，同一 Gateway 随后重新连接原生 Workspace
- **THEN** 插件页显示精确工作区的原故障及真实恢复入口，不显示 ready，普通会话继续运行。Gateway 重新连接只恢复观察，不启动或替换 Workspace 实例

#### Scenario: 修复制品后原地重试初始化

- **WHEN** 启用期望已提交，团队实例初始化失败且本次注册已释放，操作者修复原因并显式重试
- **THEN** Workspace 核对当前启用修订和本地制品后只启动一次，Backend PID、generation 和其他插件实例不变。新代次完成初始化和贡献登记后才发布 ready

#### Scenario: 已接受的新修订使旧代次失效

- **WHEN** 工作区应用新绑定修订，旧实例此时送达延迟的就绪或状态事件
- **THEN** 只有当前确切制品和有效运行代次可以登记贡献，旧代次结果不覆盖当前状态，原生 owner 报告实际结算结果

#### Scenario: 同一修订内的重试与过期事件

- **WHEN** 同一启用修订下，第一次尝试在制品校验时失败。显式重试后第二次也失败，客户端重发原已接受操作，另一个仍显示第一次失败的客户端发送新的恢复请求。重连时又收到第一次的延迟状态
- **THEN** 两次尝试均可识别。重发沿原操作返回结果，旧目标上的新请求被拒绝且不创建第三次尝试。针对第二次失败的显式操作可以发起新尝试。重连后沿当前 Workspace 快照及事件顺序显示实际结果，Backend 和兄弟工作区保持各自代次。

#### Scenario: 多次切换回到相同绑定内容

- **WHEN** 团队开启、停用完成后再次开启，最终绑定内容与第一次开启相同，随后连接补送第一次开启的事件
- **THEN** 两次启用由各自的提交修订和运行代次区分，旧回执不会覆盖当前状态或赋予旧句柄授权。
