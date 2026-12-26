## Context

[发行启动器](../../../packages/launcher/src/gateway/supervisor.mjs)为当前运行时代提供 Node 和 Python。[调试插件](../../../plugins/developer-tools/src/debug/server/entry.js)已将默认 `node` 解析为自身 Node。[Workspace 默认配置](../../../configs/workspace_inline.jsonc)虽有 Python 段，[运行配置](../../../app/services/infrastructure/node_debug/configuration/runtime_config.py)却只保留 Node 并默认选择 `node-default`。[启动入口](../../../app/services/infrastructure/node_debug/process/launch_orchestrator.py)只支持 Inspector。[Gateway 的 debugpy 用法](../../../app/gateway/runtime/workspace_process.py)针对产品后端进程，不能代替用户脚本的调试验收。

现有 [Workbench 注册](../../../src/clients/workbench/src/debug/contribution.ts)写死 Node 标签及语言，[插件清单](../../../plugins/developer-tools/plugin.jsonc)也只有 Node 类型。仅放开扩展名将使 Python 启动落入错误协议。现有依赖声明不能证明每个平台的安装包都能运行 debugpy。

## Goals / Non-Goals

- 随包即可调试两种语言的基础脚本，项目可独立选择运行时。人类和 Agent 共用精确运行、方案和断点。同一工作区可按原规则并行运行不同配置。
- 本次以文件入口启动为界。外部 PID 或任意地址附加、任意命令模板、自动扫描环境、安装项目依赖、导入 VSIX 或完整 `launch.json` 均不在范围内。已有工作区和 Thread 归属不变。

## Decisions

### 1. 配置只指定项目运行时

在 [inline](../../../configs/workspace_inline.jsonc)、[开发模板](../../../configs/workspace_dev.jsonc)、[schema](../../../configs/workspace_schema.jsonc) 和 [Workspace 读取入口](../../../app/services/infrastructure/config_service/config_runtime_accessors.py)同步增加可选 `python.executable` 与默认 Python profile。保留既有 `node.executable` 及其内置选择语义。以下是工作区 `.bkyd/workspace.jsonc` 的局部覆盖，保留该文件原有版本、父链及其他字段。

```jsonc
{
  "settings": {
    "workspace": {
      "runtime": {
        "debug": {
          "node": { "executable": "" },
          "python": { "executable": ".venv/bin/python" }
        }
      }
    }
  }
}
```

Windows 可写 `.venv/Scripts/python.exe`，自定义 Node 也可写目标机绝对路径。缺省沿父链继承，最终缺省或显式空串使用当前目标的内置值。既有 Node 的 `node` 选择仍指随包 Node。显式相对路径从目标工作区根解析，不能依赖方案工作目录、Gateway 工作目录或客户端系统。保留虚拟环境入口，不能把符号链接展开后的基础 Python 当作实际启动参数。路径作为单独参数传递，不经 shell。目标文件仍沿原工作区文件授权入口校验。读取配置、列举能力和打开工作区不执行用户指定的程序。

### 2. 在已有调试服务中集中解析

工作区对创建方案、直接启动、方案重启和能力列表使用同一份有效模板。显式选择的配置固定文件与 profile，调用方同时指定模板时必须一致。未指定模板时按入口后缀匹配 `python-default` 或 `node-default`。没有显式文件但指定模板时可使用其 program。只有缺乏更具体信息时才沿原默认偏好寻找具备合法入口的模板，不从焦点或系统 PATH 猜脚本。已保存的显式选择不得静默改写。

按现有准入冻结目标、配置来源与修订、插件绑定、有效模板、语言及本次运行时选择。提交前复核权限和版本，变化时拒绝过期请求。已有运行不热换解释器。显式重启按当前有效配置重新解析，预检失败保留原运行，核实旧运行退出后才启动新运行。附加只认原运行身份。跨工作区的同名路径与配置独立处理。

### 3. 复用原业务状态，按语言分派协议

```text
Workbench 原生调试 / Agent 固定工具信封
  → Workspace 调试服务（配置、断点、运行、暂停、权限、审计）
    → Gateway 按冻结的插件绑定路由
      → Developer Tools 调试服务
        ├─ Node Inspector → 随包或指定 Node → JavaScript
        └─ debugpy adapter / launcher → 随包或指定 Python → Python 脚本
```

沿原调试服务提取确有两种语言使用的配置、会话、断点、进程和审计逻辑，语言差异集中在各自适配器。现有 Node Inspector 保留，Python 复用随包 debugpy 的 DAP 实现。Workbench、Agent 与插件之间继续经已有授权和运行控制入口，禁止直接暴露调试端口或把原始 DAP 请求无条件透传。内部模块改名须全量迁移调用和测试，保留现有公开 URL 与已支持数据位置，不复制一套 Python 调试服务。

- 由目标宿主经现有插件启动交接提供当前代的解释器及受信 debugpy 位置，不让工作区配置替换适配器宿主。debugpy 的适配器和启动器用内部 Python，目标启动参数中的 `python` 单独指向项目解释器。显式指定 `debugLauncherPython` 或采用随包版本提供的等价能力。通过真实断点与导入验证这一组合，不依赖项目安装调试器。
- 只给目标传递所需启动环境，避免继承产品控制令牌、应用导入路径或插件私有环境。项目使用自己的依赖，不写产品依赖目录。宿主不能从项目同名模块装载适配器。禁止为解决兼容性自动安装包。调试服务的本地适配器通道优先使用标准输入输出，实际使用的网络端点仅限目标端回环。明确兑现配置的固定端口或在启动前报告不支持，不静默忽略。
- 插件负责受管进程树及协议交互，复用原操作回执和退出核验。运行绑定、进程实例和暂停代际分开。断点按文件从已确认修订投影，握手、断点安装与启动完成按适配器时序执行一次，附加只读当前状态。Python 多线程停止事件须选用真实暂停线程和帧，DAP 的线程 ID 与产品 Thread ID 不混用。恢复或继续后旧帧、变量与源码句柄失效。未支持的条件断点、日志点、重启等逐项标明，不以模拟成功代替。

### 4. 两个入口共享能力与反馈

Workbench 根据实际插件贡献显示名称、适用语言和能力，迁齐选文件、配置、启动、附加、跨文件断点与源码定位中的 Node 假设。右栏沿[面板快照规则](../clarify-shared-infrastructure-entrypoints/design.md#71-可见观察与快照保留分别结束)复用摘要，列表与首帧不读取变量或建立调试运行。Agent 沿[现有 Skill](../../../plugins/developer-tools/skills/debugging/SKILL.md)和原调试工具操作，求值、权限、审计与结果脱敏沿同一入口。适配器实际错误按目标、字段及阶段展示，不记录凭据或无关环境变量。

## Risks / Trade-offs

- 发行 Python 的隔离路径、平台扩展以及项目虚拟环境版本可能不兼容。先用实际打包布局验证，区分适配器缺失、项目依赖缺失和解释器不兼容。不得根据开发机可导入推断发行能力。
- 在插件装配或目标绑定换代时核对随包能力，用户指定解释器在明确启动时核验。常规暖读不启动探测进程，不扫描环境或全量校验源码。测量配置列表完整响应、选择至断点可操作、附加至真实状态可操作、启动至首个有效暂停，计入排队、校验、内部调用、重试与序列化。遵守[现有交互预算](../../specs/interactive-latency-budgets/spec.md)，实际进程启动与外部等待另列。记录新增包体、同时运行的进程数、峰值内存和结束后残留。
- 同名解释器和端口冲突不能跨目标处理。Windows 与 Linux 分别验证运行树、端口、临时文件及独立实例。控制请求结果未知时按原运行对账，不能用重启替代核实。

## Migration Plan

归档依次为[工作区调试配置](../unify-workspace-debug-configurations/proposal.md)、[原生调试](../unify-native-workbench-debugging/proposal.md)、本变更。前两份的 Node 验收不覆盖 Python。本变更接续前者的 Workspace 配置命名空间及后者的唯一调试服务条款，归档时复核两条同名要求的合并结果，并同步去掉主规范 Purpose 中的“未来 debugpy”。不改写前序验收记录。

可选字段沿现有 Workspace 配置版本规则处理，不为路径另设持久存储。优先沿现有方案的入口和 profile 解析语言，若实际需改变持久格式，先核对发布基线与原迁移合同。发布前验证配套宿主与插件。回退时停用不匹配的能力，明确提示旧版本无法读取的新字段或 Python 方案，不自动删除用户配置。
