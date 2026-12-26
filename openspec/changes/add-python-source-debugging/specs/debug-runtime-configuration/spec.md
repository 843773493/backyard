## MODIFIED Requirements

### Requirement: Workspace configuration provides a debug namespace

Workspace SHALL 在 `settings.workspace.runtime.debug` 提供可选的调试模板。工作区入口为 `.bkyd/workspace.jsonc`，仅沿显式 `extends` 单父链合并。安装默认父链按内置、用户、用户本地、工作区顺序生效，允许自定义父链跳过来源。开发模板按原开发入口选用。有效 schema SHALL 校验 `enabled`、`default_adapter`、`command_timeout_seconds`、`node`、`python`、`launch_profiles` 和子字段，拒绝未知字段。新增可选字符串 `python.executable`，沿用 `node.executable`，不增加 Session 或 Thread 配置文件层。

默认提供 `node-default`（`node_inspector`、`node`）与 `python-default`（`debugpy`、`python`）。保留原 Node 端点、Python 的 `adapter`、`debugpy_host`、`debugpy_port` 和 profile 的 `program`、`working_directory`、`args`。工作区和 Thread 保存的方案独立于模板。修改模板仅影响后续新启动，不改写已保存方案、断点或运行。不得把解释器绝对路径、连接、进程或当前选择复制入可移植方案。

#### Scenario: Existing configuration without debug settings remains valid

- **WHEN** 工作区未覆盖调试字段
- **THEN** 配置通过校验，使用生效的内置模板。能力关闭时明确报告，不隐式安装或启用插件

#### Scenario: Workspace override selects a debug profile

- **WHEN** 工作区仅覆盖 Python 解释器或一个启动模板，另一工作区继承原配置
- **THEN** 仅前者后续新启动使用覆盖值，未覆盖的节点沿原父链解析，另一工作区、已有运行及保存方案不变

#### Scenario: 同Workspace方案复制与Workspace模板分离

- **WHEN** 同工作区 Fork 按原模式复制方案
- **THEN** 目标按冻结的有效模板及修订校验 profile、运行时、入口、目录与断点，发布前复核。漂移或不兼容明确失败，不复制源运行、端口和活动指针

### Requirement: Debug configuration separates logical intent from runtime endpoints

系统 SHALL 先核对明确选择的方案及显式 `configurationName`，两者同时指定时须一致。没有显式 profile 时，按入口文件选择适用的默认模板，`.py` 使用 Python，`.js`、`.mjs`、`.cjs` 使用 Node。`default_adapter` 只在没有更具体选择时表达默认偏好，不得覆盖明确文件类型。打开文件本身不启动调试。未知、缺少入口、类型冲突或未交付的能力须明确拒绝。既有工具只传业务参数，不允许提交解释器命令、调试端口、连接地址或内部协议句柄。

#### Scenario: Configuration name resolves to a launch profile

- **WHEN** Agent 显式选择有效 profile 并按原工具合同提供入口与工作目录
- **THEN** 按该 profile 及其启动默认值解析，允许调用参数补齐空白入口与工作目录，校验实际文件与运行时一致

#### Scenario: Unknown configuration name fails explicitly

- **WHEN** 请求不存在的模板、为 Python 入口选择 Node 方案，或为 Node 入口选择 Python 方案
- **THEN** 启动前报告目标、冲突字段和来源，不改投另一个模板，不创建进程

#### Scenario: 按入口选择对应默认值

- **WHEN** 工作区保留原 Node 默认偏好，分别显式启动未指定 profile 的 Python 与三种 JavaScript 文件
- **THEN** 工作台与 Agent 的选择一致，Python 进入 debugpy，JavaScript 进入 Node Inspector，未支持的文件明确拒绝

### Requirement: Python 源码调试使用目标端随包适配器与独立项目解释器

安装版 SHALL 使用目标端随包 Python 承载 debugpy，项目解释器独立解析。未覆盖或显式空字符串时，两种语言各自使用目标端随包运行时，不依赖系统 PATH。相对路径按目标工作区根目录解析，绝对路径由目标机解释，允许项目虚拟环境。程序路径按单个可执行文件传入，不作为命令行执行。显式覆盖失败必须报告具体字段及可操作原因，不换解释器。仅修改被调试进程，不改变产品服务、插件宿主或终端环境，不在用户项目或产品环境自动安装依赖。

#### Scenario: 安装版不依赖全局运行时

- **WHEN** 目标机器没有可从 PATH 找到的 Node 和 Python，Developer Tools 调试能力已就绪
- **THEN** 两种基础脚本均用对应随包运行时命中真实断点并正常结束，不下载调试工具，不要求额外 VSIX

#### Scenario: 虚拟环境含项目依赖但未安装 debugpy

- **WHEN** 目标工作区使用含空格的相对虚拟环境解释器路径，方案工作目录另指子目录，虚拟环境只安装项目所需依赖
- **THEN** 适配器来自发行包，目标脚本的解释器、环境前缀及依赖来自该虚拟环境。断点、导入和求值有效，项目无需安装 debugpy，产品依赖未写入项目

#### Scenario: 显式路径失效或运行时不兼容

- **WHEN** 自定义 Node 或 Python 不存在、不可执行、版本不受支持或调试适配器缺失
- **THEN** 对应能力报告错误并结清已启动的自有进程，不伪报成功，不回落系统命令或随包目标，另一语言可独立使用

#### Scenario: Python 调试连接隔离

- **WHEN** 多个授权运行并发使用默认端点，或显式配置非回环地址、非法端口或已占用固定端口
- **THEN** 默认使用目标机回环地址和独立动态端口，非法或冲突的显式配置明确失败，不改用其它固定端口，不干扰已有运行

## RENAMED Requirements

- FROM: `### Requirement: Python debugpy configuration is reserved without claiming support`
- TO: `### Requirement: Python 源码调试使用目标端随包适配器与独立项目解释器`
