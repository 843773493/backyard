## ADDED Requirements

### Requirement: 浏览器画面帧使用同一个公开 SDK 协议

浏览器插件和产品附加页 SHALL 从同一个公开 SDK 协议消费画面帧，保持现有二进制布局、公开帧字段和 JPEG 内容可互读。SDK 编解码 SHALL 在目标 Node 和页面运行时可消费，页面入口不得依赖 Node 专用模块。损坏帧 SHALL 被报告为协议错误且不送入绘制。

#### Scenario: 插件与产品页面互通同一帧合同

- **WHEN** 插件使用 SDK 发布包含画面身份、分辨率和 JPEG 字节的二进制帧，产品附加页使用同一 SDK 解码
- **THEN** 页面收到同一帧身份、元数据与 JPEG 字节，并沿原绘制链显示画面。用变更前的固定字节样本验证可互读；截断、非法元数据长度或无效元数据的输入报告协议错误

### Requirement: Python 插件可独立使用基础运行管理 SDK

Python SDK SHALL 为无需具名命令的受管插件提供基础管理入口。实例身份、ready／status、关闭受理回执和已声明的诊断及观察能力 SHALL 沿既有端点、版本与认证合同交付。具名命令插件 SHALL 复用同一基础管理实现。插件自身继续完成关闭回调内的业务释放，Gateway SHALL 沿原运行生命周期确认实际退出。

#### Scenario: 仅导出 MCP 服务的 Python 包按同一合同受管

- **WHEN** Gateway 启动并停止一个使用基础管理入口、没有具名命令的 Python MCP 包
- **THEN** Gateway 能以原身份读取状态、建立支持的观察并收到同实例的关闭受理回执。实际子进程退出后停止才结算，基础入口本身不会发布虚构的命令登记

### Requirement: 独立 Python 插件复用受管请求的权威身份

Python SDK 的受管执行入口 SHALL 在认证后接收 Gateway 提供的 `X-Request-ID`，并将同一身份交付给本次命令执行上下文、流式回执和关联诊断。执行入口收到缺失或无效的请求身份 SHALL 明确拒绝，MUST NOT 补造第二个请求 ID。独立插件使用公开 SDK 即可提供具名命令及其请求上下文。该要求 SHALL 保持原管理探测端点的请求合同。

#### Scenario: 独立 Python 插件执行经过 Gateway 的命令

- **WHEN** 一个仅依赖公开 SDK 和自身运行依赖的 Python 插件作为完整制品安装，Gateway 向其已核实的命令并发转发带不同原请求 ID 的调用
- **THEN** 各命令 handler 和完整事件流使用各自原请求 ID，执行期间无需加载产品源码或插件自行注入身份。计时到首个实际有用回执及完整结果，沿原期限及适用交互预算；缺少原请求身份的执行明确失败且 handler 未运行

### Requirement: 共用 Bun 依赖准备保持插件包独立构建

Developer Tools 和 Gateway Channels SHALL 使用各自显式声明且可独立取得的共用构建期依赖，沿包内锁文件准备 SDK 及生产依赖。共用实现 SHALL 计入原制品准备的实际输入，复用正常 Bun 缓存并隔离构建凭据。准备过程 MUST NOT 执行通用安装 hook。Developer Tools SHALL 继续为目标 Node ABI 执行受控的 `node-pty` 构建。完整制品通过原 Gateway 校验后 SHALL 可独立安装运行。

#### Scenario: 两个插件分别从独立目录准备完整制品

- **WHEN** 各插件仅使用导出的源码、显式声明的构建依赖和目标工具准备制品，共用准备代码或 SDK 制品随后变化
- **THEN** 两包独立准备成功，变化使相应准备结果失效；未变化时复用完整准备结果。Developer Tools 的原生依赖匹配目标 Node，两包的安装与运行均无需源码 checkout 或 Bun
