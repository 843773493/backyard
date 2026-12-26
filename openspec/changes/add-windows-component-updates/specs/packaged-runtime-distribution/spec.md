## ADDED Requirements

### Requirement: 组件发布使用签名固定版本清单

Windows x64 桌面安装版以及 Windows x64 和 Linux x64 GNU 的 npm 版 SHALL 由固定候选生成对应平台的不可变组件与签名版本清单。清单 MUST 绑定产品、版本、候选提交、平台、架构、必要 ABI、安装协议及组件身份、布局版本、相对安装范围、内容摘要、下载地址、归档大小与归档摘要。组件安装范围 MUST 无重叠且共同覆盖目标运行时所需程序资产。发布 SHALL 先提供组件和固定版本清单，再公布引用它们的安装入口。仍受支持的固定版本及其引用 MUST 保持可取得且内容不可覆写。

Node.js 和 Browser Manager 的 Chromium SHALL 分别作为可复用组件，签名清单 SHALL 冻结各自构建所用的版本或修订号，并绑定同一产品候选使用的兼容组件组合。相同来源版本的重构建仍 SHALL 按实际内容摘要与布局判断复用。

Linux x64 GNU 启用渠道更新时，npm 平台包 SHALL 携带渠道名称、公钥和已签名渠道索引。发布方 SHALL 在组件及固定版本清单可获取后推进 npm 主包的 `latest` 标签。Launcher MUST 核对签名、目标、适用来源、有效期和发布序号，并沿安装范围保留防回放状态。固定版本 npm 安装仍可独立从平台包锁定的清单准备。

#### Scenario: 两次构建的运行环境相同

- **WHEN** 同一发行目标的两个候选使用内容、布局和运行要求相同的 Python、Node 和 Chromium
- **THEN** 各候选引用相同的对应组件身份及内容，客户端能判定这些组件可复用

#### Scenario: 发布失败后重试

- **WHEN** 重试发布发现同名固定组件或清单已存在
- **THEN** 摘要一致时复用现有对象，发生内容冲突时停止发布并保持既有入口

#### Scenario: 运行时资产单独升级

- **WHEN** 新的产品候选只升级一种随包运行时及其必要的配套依赖
- **THEN** 新清单锁定更新后的版本或修订号，继续引用其它未变化的组件归档，已发布的清单保持原有引用

#### Scenario: npm 包版本保持不变时发布渠道新版

- **WHEN** npm registry 的 `backyard-ai@latest` 指向本目标适用的新版，且相同 Node、Python 和 Chromium 的组件已在本地
- **THEN** Launcher 使用签名索引确认精确目标，只传输变化组件并在既有安装范围发布完整运行时代，npm 包文件不参与自动更新

### Requirement: npm 只准备所选精确版本的缺失组件

Windows x64 和 Linux x64 GNU 的 npm 平台包 SHALL 携带固定的签名清单、摘要、公钥和精确组件包依赖。组件包版本 SHALL 绑定归档 SHA-256，超过 64 MiB 的归档分成多个精确依赖，完整归档仍以原签名清单验证。npm SHALL 使用其 registry 与缓存发现和获取包。运行时准备 MUST 核对该清单的签名、摘要、平台、版本、协议及本次使用的组件，并限制归档写入其声明的运行时范围。准备 SHALL 复用已验证且身份匹配的本地组件，在目标完整后原子发布。准备失败 SHALL 报告原因并保持已发布运行时代有效。npm 安装或更新 MUST NOT 停止运行中的 Backyard 实例或选择 npm 所选版本以外的版本。

#### Scenario: npm 更新只改了工作台

- **WHEN** 用户通过 npm 更新且新版本只改变工作台及必要版本元数据
- **THEN** 安装只取得改变的组件和必要元数据，无需下载、解包或重写相同的 Python、Node 或 Chromium，原实例仍使用旧运行时代

#### Scenario: npm 固定版本或不运行安装脚本

- **WHEN** 用户固定 npm 版本，且安装脚本被禁用或共享安装环境不适合准备用户安装范围
- **THEN** 首次显式启动使用同一准备入口取得所选版本，并在完整校验后启动该版本，不查询最新渠道选版

#### Scenario: 安装时收到损坏组件

- **WHEN** 缺失组件下载后不符合签名清单的摘要，或者解包无法安全完成
- **THEN** 系统报告准备失败，残缺结果不会成为可启动版本，已运行实例继续使用原资源

### Requirement: 新组件在受控写入期间完成内容校验

Windows 完整包、桌面在线更新与 Windows / Linux npm SHALL 使用一致的归档和组件摘要规则。解包 MUST 在隔离暂存范围内检查路径、类型、重复项、链接、执行位及展开大小，并随写入计算内容摘要。完成前 MUST 确认归档摘要、规范化的组件摘要、字节数和全部写入结果。实现 MUST 限制并发文件及在途数据，不得在同一受控解包阶段再遍历整棵新目录计算相同摘要。

#### Scenario: 新包首装

- **WHEN** 空安装目录接收完整可信的组件归档
- **THEN** 每个归档内的普通文件只展开一次，解包阶段为重算内容摘要而读回的文件数为零，直接释放的安装引导文件单列
- **AND** 归档条目顺序和异步写完顺序不改变规范摘要，验收可用独立离线读取比对结果

#### Scenario: 归档或落盘失败

- **WHEN** 分片缺失、归档截断、内容摘要不符、出现越界链接或重复路径、写入失败或用户取消
- **THEN** 未验证的组件不进入可复用集合，等待在途写入结束后清理本次暂存，已提交版本及其它操作持有的组件不受影响

### Requirement: 版本按组件根复用独立目录

在同一安装归属内，Windows 桌面和两平台 npm SHALL 对身份、平台、布局、内容和运行要求匹配的独立组件复用已验证的组件根。版本装配 MUST 按清单声明的根建立引用，不得递归复制或逐文件建立硬链接。实际内容核验与目录装配分别计量。必须与原生程序相邻的文件 SHALL 在构建清单限定范围并独立计量，禁止借此重建独立组件树。

#### Scenario: 只改工作台且 Python 依赖数量增长

- **WHEN** 分别在小型和大型 Python 依赖目录上构建各自仅改变工作台的相邻两版
- **THEN** 未变的 Python 依赖与独立 Chromium 的下载、解包、文件复制及逐文件硬链接次数均为零，同样根数的装配操作数不随目录文件数增长
- **AND** 新旧实例均能从各自固定的组件组合运行，包括 Python 导入、原生模块、浏览器工具和工作台资源读取

#### Scenario: 独立目录仍在使用

- **WHEN** 准备失败、切换中断、修复损坏组件、卸载或回收旧版本时另一个受保护版本仍引用同一目录
- **THEN** 该目录保持可用且不被原地改写，移除最后一个受保护引用后才允许回收，空间预算只计算一次共享内容

### Requirement: Windows 桌面保留可独立启动的当前版和上一版

Windows 桌面安装 SHALL 在用户选定的安装目录内按版本隔离程序，以稳定入口选择已提交的完整版本，复用内容、布局和运行要求相同的不可变组件。正常升级提交后 SHALL 仅为用户保留当前版和最近一个可供回退的前版。准备中、切换中、恢复所需及仍在使用的资产 MUST 受保护。完成切换后 SHALL 清理失效缓存、已释放的更早版本及无引用组件。下载缓存生命周期独立于本机回退能力。

#### Scenario: 连续两次升级只改变桌面应用

- **WHEN** 用户从 A 升至 B 再升至 C，三版使用相同的 Electron、Node 和 Chromium
- **THEN** C 提交后，稳定入口启动 C，B 可离线试启动，A 独有且未被占用的文件被回收。共享组件没有重复下载或重写，已清理下载缓存仍可回退 B

#### Scenario: 候选失败或资源仍在使用

- **WHEN** 用户已从 A 升至 B，准备或试启动 C 失败，或有进程仍持有旧资产
- **THEN** 原有的 B 与 A 选择保持有效。回收跳过仍受引用的文件，引用释放后再次清理。程序清理保留 Home、迁移备份、工作区和用户自己的离线包

### Requirement: Linux npm 随包交付独立 Web 维护入口

支持在线更新的 Linux npm 运行时代 SHALL 在签名组件覆盖的 Web 资源内提供可独立加载的「软件更新」页及其全部依赖，按原 runtime manifest 定位。维护入口 MUST NOT 依赖 Electron、外部静态资源、业务配置加载、Gateway 或工作区。上一版及其维护资源 SHALL 随同一安装的回退引用保留。

#### Scenario: 断网打开已安装的维护页

- **WHEN** 使用重定位后的运行时代，断开外网并让业务配置初始化失败，以无缓存浏览器从原地址进入
- **THEN** 页面可显示当前程序、后台故障及可用动作，断网仅影响需要网络的操作。实际资源均来自该代已验证组件，业务服务未被报告为就绪

#### Scenario: 更新组件不完整或已回收下载缓存

- **WHEN** 候选缺少必要的维护页资源，或上一版的下载缓存已被清理
- **THEN** 资源不完整的候选无法通过试启动。已保留的完整上一版仍可按兼容条件离线回退

### Requirement: npm 运行时代独立存放并有界回收

Windows x64 和 Linux x64 GNU 的 npm 运行时代及可复用组件 SHALL 存放在用户安装范围内，独立于 npm 目录，发布后保持不可变。回收 MUST 保护准备中、在用、已启用、上一版回退及切换恢复所需资产，并有界回收无引用资产。安装与回收 MUST 保留用户配置、凭据及业务数据。npm 包移除后 MUST 仍有明确的停止实例和清理安装资源的方式。

#### Scenario: npm 卸载后回收

- **WHEN** 用户卸载 npm 包并按明确的维护入口停止实例、清理安装资源
- **THEN** 清理核对实际进程归属和引用，在用资产仍受保护，无引用安装资源可移除，用户配置和工作区数据仍可使用

### Requirement: 公开发布使用对应渠道与独立授权

正式公开发布 SHALL 由操作者从 `main` 手动触发。工作流 MUST 核对固定候选 SHA、版本、摘要及对应原生验收，为该提交创建 `release/v<版本>`。两个原生构建、发布分支和产品仓库的正式 Git 标签 MUST 绑定同一提交。官方手动发布及 CI/CD MUST 将完整安装包放在 `843773493/backyard` 的 Release，将 SHA-256 校验文件、签名索引、固定清单、组件归档及后台便携 ZIP 放在 `843773493/backyard-updates` 的同名 Release。普通版在两边附件和 npm 发行就绪后设为 Latest，Insiders 跨仓库均使用 Pre-release。npm 组件包、平台包及主包 SHALL 使用 npm registry 的发布身份，组件和平台包齐备后再公布主包。隔离候选 MUST NOT 推进正式 GitHub Release、正式 npm 包或稳定更新渠道。

本地受管 release checkout SHALL 能通过同一入口构建本机目标并签发独立 Backyard Insiders。另一目标 SHALL 提供同一候选的原生产物，重试可复用两个目标的产物。Insiders 的 Windows 程序目录、安装登记、快捷方式、默认 Home、默认运行端口和更新渠道 MUST 与正式版隔离。Windows 默认使用官方固定地址，本机设置可选择 Insiders 镜像或 GitHub Pre-release，并按原渠道与发行类别验签。npm 组件从配置的 registry 的 `backyard-ai-insiders` 和 `@backyard/insiders-runtime-*` 取得。

#### Scenario: 显式公开发布 Insiders

- **WHEN** 操作者指定 GitHub 仓库，并为固定候选准备指向同一提交的 `v<版本>-insiders` 标签
- **THEN** 发布入口以 Pre-release 提供 Windows 完整包及原签名组件附件。使用官方独立更新仓库时，按产品仓库的候选标签核对构建来源，更新仓库只提供原签名索引、固定清单及组件，产品仓库提供可直接安装的完整包
- **AND** 固定 GitHub 更新源只在对应预发行附件可取得后公布签名索引。过渡期的旧路径可并存一份有时限的完整组件源
- **AND** 普通版 CI/CD 继续独立发布 `v<版本>`，其 Latest Release 与 `stable` 渠道保持原归属

#### Scenario: 部署 Windows 应用更新索引

- **WHEN** 操作者将已具备清单及全部组件附件的正式 Release 或 Insiders Pre-release 部署到固定 Pages 地址
- **THEN** 工作流 SHALL 原样发布该渠道的 Windows x64 签名索引，逐渠道比较发布序号及同序号原件
- **AND** 工作流 MUST 保留另一渠道的原索引及仍有效的 Insiders 过渡目录
- **AND** 正式索引仍由产品仓库的 Latest Release 提供给既有普通版更新器

#### Scenario: 打包完成后签发失败

- **WHEN** GitHub 工作流或本地 Insiders 入口成功构建产物，但任一目标签发失败
- **THEN** 保留已构建的包用于下载或重试，报告签发失败，保持已有更新渠道和 npm 发布内容

#### Scenario: 重试固定候选

- **WHEN** 操作者对同一版本再次触发正式发布
- **THEN** 已存在的发布分支或标签只有仍指向相同候选 SHA 才可复用，冲突时停止发布

#### Scenario: 安装并更新 Insiders

- **WHEN** 已安装正式版的用户安装 Insiders，随后检查组件更新
- **THEN** 两版各用自己的默认安装与运行范围，Insiders 只接受其固定信任的测试渠道，卸载其中任一版不删除另一版的安装登记或快捷方式

#### Scenario: 下载期间 Latest 前移

- **WHEN** 客户端已经验证旧的稳定索引，发布端随后把下一版本标记为 Latest
- **THEN** 已发起的检查或下载仍从原标签取得签名版本清单及其组件，不改变来源身份和防降级规则

#### Scenario: 内网镜像发现新版

- **WHEN** 固定 release 工作区的镜像发现正式新版
- **THEN** 校验 Windows 原签名索引、清单、包含 Launcher 的应用组件、其他组件及完整包校验和，准备成功后共同切换可见入口
- **AND** 镜像继续提供旧的固定组件，清理上一份完整安装包，不生成新的渠道、序号或签名

#### Scenario: 从相同候选发布两个原生目标

- **WHEN** Windows x64 与 Linux x64 GNU 的产物已通过对应原生验收且公开发布已授权
- **THEN** 发布任务核对两端候选身份及产物摘要，按各分发入口的契约发布，核实 npm 平台包均可获得后再公布唯一同版本主包

#### Scenario: 尚未交付 Linux 独立桌面安装器

- **WHEN** Linux 桌面产物只有可解包运行的归档
- **THEN** 任何直接下载以桌面归档标注，并提供对应的解包和启动说明。独立安装器在完成原生安装、升级和卸载验收后发布。

## MODIFIED Requirements

### Requirement: 自包含 Linux Python runtime

Linux x64 GNU 的 npm 发行运行时 SHALL 提供可重定位的 Python 3.12、锁定的 Python 依赖、Backyard 应用代码、Gateway/Workspace 普通 JSONC 模板和对应 schema。准备完成后启动 MUST NOT 调用系统 Python、uv 或在线安装 Python 依赖。

#### Scenario: 隐藏系统 Python

- **WHEN** 在 PATH 中没有 Python 或 uv 的受支持平台完成 npm 安装和运行时准备
- **THEN** `bkyd` 使用 manifest 声明的 Python 和静态配置资源初始化双配置并启动 Gateway

### Requirement: 打包 Chromium

Linux x64 GNU 的 npm 运行时 SHALL 提供与对应平台及 Playwright 兼容的 Chromium，并在运行时准备完成后直接使用该浏览器。

#### Scenario: 浏览器 smoke test

- **WHEN** Browser Manager 在安装后的运行时中创建浏览器
- **THEN** Browser Manager 启动 manifest 声明的 Chromium，在不下载浏览器的情况下完成基本页面操作

### Requirement: 平台包选择

每个正式版本 SHALL 只发布一个 `backyard-ai` 主包。Insiders 使用独立的 `backyard-ai-insiders` 主包。两者均在匹配的平台包可获得后公布，首批公开发行 SHALL 只声明 Linux x64 GNU 和 Windows x64。主包 SHALL 通过 npm 平台元数据从同版本、同发行类别的依赖中选择对应平台包。两平台的 npm 包 SHALL 依照本规范的组件准备合同提供后台运行时。Launcher MUST 核对实际 OS、CPU 和适用的 ABI，对不支持目标、匹配平台包缺失和运行时准备失败给出可区分的错误。

#### Scenario: 安装已发布的平台包

- **WHEN** npm 在 Linux x64 GNU 或 Windows x64 上安装一个精确版本的 `backyard-ai`
- **THEN** Launcher 解析本次安装选中的同版本平台包，并按对应发行合同取得运行时

#### Scenario: 运行环境或平台包不匹配

- **WHEN** 当前平台不受支持或匹配的平台依赖被跳过
- **THEN** `bkyd` 报告平台或缺包原因后退出，不搜索系统 Python

#### Scenario: macOS 发行暂缓

- **WHEN** 构建首批 Windows x64 和 Linux x64 GNU 的公开候选
- **THEN** 构建与发布矩阵、主包的平台声明和同版本依赖均只列这两个目标。macOS 通过对应架构的原生验收后，由后续版本显式启用。

### Requirement: 可重定位且经过验证的产物

构建流程 SHALL 在无需复制仓库 `.venv` 的情况下创建独立 runtime staging，保留目标平台的原生布局、执行权限和必要签名。发布前 MUST 在支持组件化 npm 安装的各原生目标上，从不同于构建路径的位置验证运行时准备、双配置初始化、加载、适用的配置迁移及服务生命周期。工作台和浏览器运行时验证 SHALL 使用实际打包资源。

#### Scenario: 重定位 smoke test

- **WHEN** 把构建产物经 npm 安装并准备到不同于构建路径的用户安装范围
- **THEN** Gateway/Workspace 配置初始化、Gateway 健康检查、工作区路由、工作台加载、浏览器启动、后端重启和关闭成功，且运行时不访问源码配置

### Requirement: 可复现的本地与 CI 打包

本地打包和 CI 打包 SHALL 调用同一构建入口。正式 Windows x64 和 Linux x64 GNU 产物 SHALL 在匹配目标的原生构建主机上生成，随包交付的 MCP stdio 插件也以该目标的 Python 和 ABI 构建。Windows x64 生成桌面完整离线 EXE、桌面增量组件、后台 npm 组件包和平台包。Linux x64 GNU 生成 npm 组件和平台包。CI 跨平台构建 SHALL 使用相同的固定候选 SHA 和版本。本地构建 MUST 能独立完成，产物发布 MUST 由显式发布步骤触发。

#### Scenario: 本地构建包

- **WHEN** 开发者运行文档指定的目标打包命令
- **THEN** 在原生主机上生成该平台的完整发行产物，其中 npm tarball 可经真实 npm 安装，全部产物可在不公开发布的情况下验证

#### Scenario: 仅 SDK 或插件宿主合同发生变化
- **WHEN** 两个候选的第三方依赖相同，随附服务实际使用的 SDK 内容或所需宿主合同发生变化
- **THEN** 构建 SHALL 按对应 SDK 制品和目标重新核对受影响的插件，拒绝不匹配的组合，未变化的独立依赖仍可复用
- **AND** 在允许版本切换和回退时，每一代均从自身已验证的组合启动，不能借用开发目录、另一代运行实例或在线补装依赖


### Requirement: 未来独立 Node 扩展点

独立安装产物及 Linux x64 GNU 的 npm 运行时代 SHALL 随包提供 Node 可执行文件，并使用同一 manifest 字段声明其相对路径。Node 的实际解析遵循 `runtime-launcher`。

#### Scenario: 启动 npm 安装的服务

- **WHEN** 用户通过由 npm 安装的 CLI 启动 Backyard
- **THEN** CLI 使用目标运行时代提供的 Node 启动 Node 服务，Linux 常驻 Launcher 同样使用该代的 Node，诊断显示该代 Node 版本

#### Scenario: 独立安装程序组装运行时

- **WHEN** 独立安装程序使用 runtime manifest
- **THEN** 同一 schema 定位内置 Node，Gateway 和工作区服务沿原所有权运行
