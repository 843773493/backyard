# Backyard 运行时与分发架构

## 发行来源与运行模式

Backyard 区分“代码从哪里来”和“以什么方式运行”，不为每种安装方式维护独立的服务编排。

| 发行来源 | 运行模式 | 默认数据目录 | Web UI | Python |
|---|---|---|---|---|
| 源码 checkout | development | 后端 checkout 的 `out/development-runtime/backyard-home/` | Vite/HMR | 后端 checkout 的 `.venv` |
| 源码安装产物 | installed | `~/.backyard/` | Gateway 静态资源 | 安装产物内置 |
| npm 安装产物 | installed | `~/.backyard/` | Gateway 静态资源 | 平台包内置 |

`BACKYARD_HOME` 可以显式覆盖默认数据目录。源码安装和 npm 安装必须使用相同的 staging 布局、runtime manifest 和启动逻辑；二者只允许在产物来源和升级方式上不同。

共享根、固定 dev/release 与日期实验 worktree 通过 `bun run worktree` 管理，固定源码实例通过 `bun run workspace` 选择。职责、命令与迁移支持规则见 [worktree 与发布迁移约定](worktree-and-release-policy.md)。正式发布入口检查固定来源及提交，验收证据另外显式登记。

## 源码实例运行与验证

首次从根 checkout 构建 Web 或 Electron 工作台时，先初始化固定 Code OSS 子模块，再分别安装根目录、共享 React 客户端和 Workbench 的依赖。受管 checkout 由 [worktree 初始化](worktree-and-release-policy.md#worktree-脚本) 执行相应步骤。

```sh
git submodule update --init --recursive
bun install
bun install --cwd src/clients/web --frozen-lockfile
bun install --cwd src/clients/workbench --frozen-lockfile
```

1. 用 `bun run dev` 启动本地开发环境。
2. 默认开发入口以根 checkout 提供 Workbench/Vite，以固定 dev checkout 启动 Launcher、Gateway 和受管 Workspace。Terminal 与 Browser 的实例和服务端口由 Gateway 管理。dev/root/实验实例的 Home、源码选择和启停命令见 [Home 与服务实例](worktree-and-release-policy.md#home-与服务实例)。
3. [源码实例基础端口](../../scripts/launch/development/environment.mjs)为后端 8010、Vite 8011、Gateway 8014、后端调试 8002。按管理器报告的偏移和实际监听地址访问。默认监听 `127.0.0.1`，跨机访问通过 `BACKYARD_DEV_LISTEN_HOST` 显式配置。在需要验证整个 Web 产品时，通过原管理器重启同一实例的完整服务组。
4. `bun run dev` 在完整服务就绪后返回，`bun run dev:status` 查看状态，`bun run dev:stop` 停止并回收对应平台的服务组。只有需要前台调试整组进程时才使用 `bun run dev:foreground`；任一关键进程退出时仍会停止其余进程。
5. 从实例实际报告的前端地址通过同源 API 请求 `/api/gateway/health`、`/api/gateway/workspaces` 和 `/api/v1/workspace`，核对页面初始化、所选工作区以及 `request_id` 透传。交互验收走真实浏览器。
6. 在 Python 环境中使用 `uv`，使用 `uv sync` 安装依赖。单独启动 Uvicorn 调试 Backend 时，使用隔离 Home，并在 `BACKYARD_MOUNTED_WORKSPACES` 提供完整的工作区挂载清单。普通挂载包含工作区 UUID、绝对路径和三个置为 `null` 的配置交接字段，沿用开发启动器的清单格式。[开发启动器](../../scripts/launch/development/services.mjs) · [Backend 挂载合同](../../app/core/mounted_workspaces.py)
7. 工作区后端和 Gateway 的 API 文档分别在各自监听地址的 `/api/v1/docs` 与 `/api/gateway/docs`。

## 进程所有权

```text
Backyard Launcher
└── Gateway
    ├── 受管 Backend：承载明确挂载的工作区
    ├── 其他本地受管 Backend
    └── 受管插件实例：按插件绑定的 Gateway／工作区范围运行
        ├── Terminal
        ├── Browser
        └── Debug 等
```

Launcher 只监督 Gateway，负责前台进程、实例锁、信号转发和发行资源定位。Gateway 是本地受管 Backend 和插件运行实例的生命周期所有者；默认工作区同样显式挂载于 Backend。Workspace API 负责 Job、工具调用和业务状态的排空及中断对账，不创建 Terminal／Browser 插件进程。

Linux 源码开发完整启动由 worktree 专属的 transient user-systemd unit 承载。unit 使用 `Restart=no` 且停止后由 systemd 回收，不安装永久 unit，也不参与开机启动；其他平台和 focused 调试仍可直接运行底层开发管理器。

用户显式提供的外部本地后端不归 Gateway 所有，只能健康探测。Gateway 不得尝试终止无法证明所有权的进程。

## 工作区运行资源驻留

Workspace 用 `WorkspaceRuntimeResidency` 聚合实际 Thread 执行 lease、短期业务资源 lease。最后一个实际使用者释放后，以单调时钟等待 30 分钟，再向 Gateway 交接当前工作区活动修订。这个交接只改变同一代次内已启用工作区独立进程插件的驻留意图；Gateway 的插件 owner 仍按当前配置、请求数和 Terminal／Browser 实际资源核实后决定能否休眠。状态查询失败时保留实例并报告错误。旧修订和旧 Backend generation 不能覆盖新活动。

配置 watcher、持久任务调度、工作区恢复索引、外部资源账本和必须连续接收的领域事件入口属于维持工作区正确性所需的最小服务，空闲时继续运行；它们不刷新业务 idle 时钟。未来到期任务、暂停队列和恢复候选不持有 Thread 或 Workspace 运行 lease。Thread 控制库的执行连接池及 Rollout runtime 缓存随 Thread runtime unload 关闭；Git 原生变化观察由 WorkspaceGit 的订阅数控制，最后一位观察者退出时停止观察任务并清除可重建状态缓存，下次订阅先读当前文件系统状态。

Terminal、Browser、MCP 连接、Node 调试进程等跨 Turn 资源由原 owner 更新 `.bkyd/resources.sqlite`。`ExternalResourceLeaseLedger.active_kinds` 按种类汇总未停止的资源和未结 operation。工作区把持久终端、浏览器和调试进程所需的绑定与已启用 MCP 服务的精确插件依赖一起交接。空闲到期只保留这些绑定，最后一项结清时重新交接。观察者等待所属资源或工作区被真正激活。账本不替代外部 owner 判断资源是否真正停止。正常配置变化仍由配置监听入口即时处理，不等待 idle 期限。

查看插件目录、编辑断点和读取调试声明不会唤醒工作区。实际投递工作区 Hook 时由投递入口持有短期资源租约。Workbench 显式启动调试时，先向 [Node Debug 接口](../../app/api/node_debug.py) 的 `/api/v1/debug/node/debugger-contributions` 发送 POST，待目标工作区激活后选择真实注册。同路径的 GET 只返回已就绪声明。启动请求冻结了注册 ID 时，[调试服务](../../app/services/infrastructure/node_debug/service.py) 会核对原工作区和实例，拒绝已失效的注册，不把请求转交给替换后的实例。参见[工作区资源驻留合同](../../openspec/changes/recover-pending-thread-work/specs/workspace-runtime-residency/spec.md)。

## 远程 Gateway

远程连接指向来源 Gateway。入口 Gateway 通过已认证的直连或 SSH 隧道访问它：

```text
本地 Gateway
└── 已选连接（直连或 SSH 隧道）
    └── 远程 Gateway
        ├── 远程工作区 A
        └── 远程工作区 B
```

入口 Gateway 从来源 Gateway 发现其直接管理的工作区，并委托业务请求、事件流、辅助服务请求和后端重启。来源 Gateway 只导出它直接管理的工作区。目标身份及连接选择见[跨端路由与资源归属](cross-end-routing.md)。

Gateway-to-Gateway 凭据与浏览器本地凭据分离，只存放在 `${BACKYARD_HOME}/state/gateway/` 控制面目录，不进入工作区 `.bkyd/`、前端 DTO 或日志。

[连接管理器](../../app/gateway/federation/channel_owner.py)按登记合并恢复请求。[联邦发现](../../app/gateway/remote_gateway.py)收到 401 时，即使本地凭据尚未过期，也只沿原 SSH 授权核验一次。目标有有效签发记录时返回已有凭据，原授权已撤销或无法证明时停止自动恢复。用户可在「连接管理」核对目标后选择「重新配对」，沿保存的 SSH 参数和原 Gateway 身份重新授权。403 和网络故障不触发签发，业务请求不随配对重放。详见[联邦恢复合同](../../openspec/changes/unify-gateway-connection-recovery/specs/remote-gateway-federation/spec.md)。

## 页面实时订阅

同一页面到同一入口 Gateway 的常驻业务事件统一使用 `/api/gateway/realtime` WebSocket。会话、Thread、工作区和远端目标只增加逻辑订阅，不各自占用一条 HTTP SSE 连接。共享范围是当前页面与入口 URL，不跨浏览器标签页；Vite 热更新连接也不属于业务连接。

```text
业务 API／Hook
  → src/clients/web/src/api/stream/realtime.ts：凭据、逻辑订阅消费和领域错误
  → src/shared/realtime.js：页面共享 WS、订阅 ID、取消、字节额度和有界重连
  → 入口 Gateway /api/gateway/realtime
  → 原 ASGI HTTP 路由／目标代理
  → 原领域事件 owner：授权、快照、事件、游标和心跳
```

Gateway 只复用传输，不合并领域事件、不读写工作区业务数据，也不创建第二事件总线。工作区活动、导航快照、消息、Trace、文件、持久任务、留言和插件状态／命令／配置声明均走该入口。领域 HTTP 事件端点统一返回 `application/x-ndjson`（每行一个 `{type:"event",event,id,data}` 或 `{type:"heartbeat"}`），继续服务透明代理及非页面消费者；不再生成或解析常驻业务 SSE。有限搜索和模型配置测试仍是原请求的 HTTP 流，不自动重放。

- 客户端复用 `http.ts` 的凭据获取／失效机制，凭据放认证首帧，不放 URL。同一旧连接的并发认证失败只按原凭据身份发起一次刷新，不让迟到的旧 401 撤销新连接。认证完成后以 `subscribe`／`unsubscribe` 管理逻辑请求；`ack` 只确认已消费字节，不代表业务执行成功或推进领域游标。
- 逻辑请求保留原路径、方法、请求体、目标身份和游标；Gateway 仅允许已登记的事件入口及路由／游标头，并使它重新经过原 HTTP 鉴权和 Trace。每条逻辑请求有自己的 `request_id`，响应头和错误仍属于原 owner；握手身份不替代逻辑请求身份。
- 所有 WS 帧均为可读 JSON 文本：`ready`／`headers`／`event`／`heartbeat`／`end`／`error`；事件帧携带 `subscription_id`、`event`、`id`、结构化 `data`，不包裹 SSE 或 JSON 字符串。HTTP 拒绝在 headers 帧保留 status、原响应头及 error_body；订阅异常保留 request_id、path 与安全 detail。合同见 `proto/backyard/gateway/v2/realtime.proto`，实现入口见 `app/gateway/server/realtime.py`。
- 每订阅有 1 MiB 未确认文本窗口，按完整 WS 文本帧的 UTF-8 字节计数。单条超过窗口的大事件可独占窗口，确认前不再发送下一条；不拆业务事件为字节碎片。慢订阅独立反压。响应头期限、空闲判断和取消也按逻辑订阅执行，其他订阅的心跳不能掩盖某个 source 停滞。
- 每个物理连接的逻辑订阅计数上限为 128，超限的新订阅按 429 拒绝并在消息中给出上限值；内存边界仍由该连接的 48 MiB 发送预算和单条行字节上限承担，计数上限只用于挡住失控客户端。工作台每个打开的会话编辑器、面板和插件观察者各自持有一条常驻订阅，不要按较小的视图数量估算。
- 断线与常驻源 EOF 由共享客户端有界重试，请求工厂重新取得各 owner 已消费的游标。最多退避重试六次；稳定观察至少两个默认心跳周期才重置预算，不能每收到一帧就清零。有限消息流显式允许 EOF；永久拒绝、游标失效和协议错误直接交付，游标恢复仍由对应业务按原快照处理。不借共享连接重放写操作，不在业务 Hook 再叠加传输重试。可归属某订阅的协议错误只取消该订阅；无法定位订阅的非法帧、认证失败或物理连接失败才影响整个连接。独立终端页面复用同一预算，停止重试后可由用户刷新重新观察。
- 取消单个订阅须关闭其原迭代器、上游和租约；清理任务保持登记直至完成，不在控制帧循环中等待它阻塞其他订阅，连接关闭时统一等待未结清任务。迟到的已取消数据不再交付。已取消的调用不创建连接，最后订阅释放后关闭共享连接。隐藏视图按原观察生命周期释放，不能因此停止 Agent、任务或 PTY。

终端 PTY 字节、DAP、浏览器画面／输入保留专用协议连接。嵌入终端的资源通知复用宿主逻辑订阅，独立 attach 页面使用相同共享连接实现；后台 Backend 对插件的事件订阅仍属于 Backend，自身不是浏览器页面连接。

新增常驻事件须同时接入原领域 owner、Gateway 允许列表和共享客户端；不能恢复已删除的 `/workspace/observations/stream` 聚合器。验证应观察真实 WS 的订阅／响应头／数据／结束帧，覆盖多视图、跨工作区、断线游标、独立取消和慢流，并保留普通 HTTP 请求可达证据；观察工具复用 `tests/support/workbench/realtime.mjs`。

## 数据目录

```text
${BACKYARD_HOME}/
├── config/
│   ├── .env
│   ├── gateway.jsonc
│   ├── gateway_local.jsonc
│   ├── gateway_schema.jsonc
│   ├── workspace.jsonc
│   ├── workspace_local.jsonc
│   └── workspace_schema.jsonc
├── state/
│   └── gateway/
└── installations/
```

发行包内置默认值位于 `configs/gateway_inline.jsonc` 与
`configs/workspace_inline.jsonc`，不直接写入用户目录。安装器把
`inline → 用户配置 → *_local` 写成真实 `extends` 父边，工作区入口再明确继承
`user:workspace_local`；启动只跟随所选入口的单父链，不按文件名额外叠加。
上图中的 `gateway.jsonc`、`workspace.jsonc` 是用户定义节点，`.env` 仍是环境变量来源。

在用户级 `gateway.jsonc` 的 `settings.gateway.logging.runtime` 中设置诊断日志等级 `level` 和布尔值 `pretty`，默认分别为 `info` 和 `true`。默认日志目录为 `${BACKYARD_HOME}/state/logs/`，`BACKYARD_SERVICE_LOG_PATH` 可显式指定 Launcher 的日志文件。热更新与轮转见[产品诊断日志规范](../../openspec/specs/product-runtime-logging/spec.md)。

运行时 manifest 通过 `skill_resources` 声明发行包中的 Skill 资源。默认组和插件来源见 [Agent Skill 资源布局](agent-skills.md)。

工作区业务数据继续位于 `${workspace}/.bkyd/`。Launcher、Gateway 和安装器不得把会话、检查点或工具结果写入全局控制面目录。

同一个 `BACKYARD_HOME` 同一时间只允许一个 Launcher 监督的 Gateway。npm 与独立安装默认共用当前用户的 `~/.backyard/`。开发模式使用上表所示的后端 checkout Home，或使用明确选择的隔离 Home。安装路径只决定程序资源的位置。

启动和显式配置初始化通过同一实例准入：短时原生文件锁串行检查并发布生命周期锁，只有取得所有权的入口执行配置初始化和启动。第二个兼容入口通过既有本地控制通道发送带 PID/token 的连接请求；后台尚未就绪时等待同一次启动，已就绪时直接返回实际地址，不重复启动或健康探测。当前兼容规则为软件版本完全一致，且开发与安装模式不能混用同一个 Home。版本不一致时报告现有版本、安装来源和请求版本，原实例保持运行；普通 start 不自动停旧服务，用户显式 restart 才进行切换。失效锁只在确认原进程不存在后替换，损坏或无法确认的记录保留并报错。

Windows 完整桌面安装器提供自带后台的托盘入口。普通启动时，Electron 从本机资源加载 Workbench 并注册更新，同时通过随包 Launcher 启动或连接同 Home 的服务。业务代理共享这次 Gateway 就绪结果，工作台按进程启动期限等待首份本机凭据，再开始计业务请求超时。失败时返回实际错误，工作台、托盘及本机更新入口继续可用。关闭窗口后，托盘和后台继续运行。托盘「退出」保存并关闭窗口，再由原 Launcher 停止所属服务组。重复打开桌面时，由 Electron 的单实例机制唤起窗口。安装事务只验证桌面更新入口，业务就绪另行检查。启动方式见 [Electron 主进程](../../src/clients/electron/main/main.mjs)。

Windows 完整 EXE 从当前用户的 64 位安装登记读取原目录与版本。首次安装拒绝覆盖未登记的程序资产。修复与升级沿用原目录，拒绝降级。旧布局缺少可核验来源时，保留原安装和 Home，提示使用支持该来源的完整维护包。旧系统级安装需先卸载再按用户安装，选回原 Home。

Windows 的稳定入口和卸载程序位于安装根。Launcher 从 `installation.json`（协议 2）读取 Home、发行类别、已提交代、上一版及未完成操作。各代在本盘 `versions/<清单摘要>/` 组装。完整 EXE 携带离线安装资产，NSIS 只负责完整包。在线操作从安装内的[更新入口](../../packaging/installers/windows-apply-update.mjs)校验发布签名、序号、身份和组件。下载前分盘检查空间，缓存与程序同盘时合计待下载归档和新增展开内容，已占用的版本及可复用缓存不重复扣减。准备完成后再申请退出。不再下载单独的安装执行器。

Windows 切换先请求桌面保存退出，再按实例身份停止后台并核对占用。候选用随包 Node 调用目标 Launcher 的 `--trial-state` 只读入口，核对待提交版本、清单和操作。正向切换由候选运行时对安装 Home 执行 `migrate --preview`，覆盖 Gateway 和已登记本地工作区。预检失败、回执不完整或上次计划待恢复时保留旧选择。凭据转换取决于格式版本及已生效授权证据，不依赖旧安装代。隔离的 Electron 用户目录加载「软件更新」，受信页面从本机桥读取该状态，再交付与安装及进程绑定的回执。试启动不恢复标签、不请求发布源、不启动业务。提交前失败退出候选，恢复原选择。后台或迁移在提交后失败时保留更新能力和真实错误，用户可重试或安装修复版。卸载只删除程序资产，保留 Home 与工作区。

两端共享 [Launcher 版本选择](../../packages/launcher/src/configuration/installation-selection.mjs)。原子替换选择记录是提交点，中断恢复以已提交选择为准。回收保留当前、上一版和在用引用。只有用户要求回退时，才由上一版数据 owner 通过 `migrate --preview --rollback-check` 检查已有数据（含延迟升级的历史），停写后复核。需要迁移或兼容性未知时拒绝回退。回退只切程序，自动检查跳过已撤销或试启动失败的目标，显式重试和更高版本仍可用。数据备份与正向迁移沿用[配置演进规范](../../openspec/specs/configuration-evolution/spec.md#requirement-受支持旧版本自动完成停写与可恢复升级)。

## 配置生命周期

启动和 `bkyd config init` 沿同一实例准入执行适用的启动升级，然后创建缺失配置并刷新变更的 schema。正常启动与显式预检的关系见[启动升级与显式维护](worktree-and-release-policy.md#启动升级与显式维护)。

- `bkyd config init --force` 显式重建 Home 的双域用户配置及本机覆盖层。`config init` 在同 Home 服务启动或运行期间拒绝修改，须先停止服务。
- `bun run dev` 启动固定 dev 前将根工作树的 `.env` 同步到 dev checkout 和对应 Home 的 `config/.env`。运行中更换密钥后重启生效。实验实例及单独指定的后端保留各自已有的环境文件。
- 各运行模式都从 `${BACKYARD_HOME}/config/.env` 加载环境配置。Gateway 默认从用户级 `gateway_local.jsonc` 解析，Workspace 从挂载工作区的 `.bkyd/workspace.jsonc` 解析。两者沿所选入口的 `extends` 父链读取各自配置，只有有效配置变化才产生对应的 reload revision。

## Runtime manifest

每个可运行产物携带版本化 manifest。以下是 Linux npm 运行时的字段示例：

```json
{
  "schema_version": 1,
  "distribution": "npm",
  "version": "<root package.json version>",
  "python_executable": "python/bin/python3.12",
  "application_root": "application",
  "config_resources": {
    "gateway_inline": "application/configs/gateway_inline.jsonc",
    "gateway_schema": "application/configs/gateway_schema.jsonc",
    "workspace_inline": "application/configs/workspace_inline.jsonc",
    "workspace_schema": "application/configs/workspace_schema.jsonc"
  },
  "skill_resources": "application/resources/skills",
  "bundled_plugins": [
    {
      "package_id": "backyard.developer-tools",
      "package_version": "<插件清单版本>",
      "archive": "application/resources/plugins/developer-tools.zip"
    },
    {
      "package_id": "backyard.alpine-lake",
      "package_version": "<插件清单版本>",
      "archive": "application/resources/plugins/alpine-lake.zip"
    }
  ],
  "web_assets": "web",
  "node": {
    "source": "bundled",
    "executable": "node/bin/node"
  }
}
```

所有相对路径由 Launcher 按 manifest 所在的运行时根目录解析。Chromium 和桌面入口路径由对应构建器写入。[Launcher manifest 校验](../../packages/launcher/src/configuration/runtime-manifest.mjs)

npm 与独立发行版的 Node 来源均为 `bundled`，通过 manifest 中的相对路径定位（Linux `node/bin/node`，Windows `node/node.exe`），不要求加入用户 PATH。源码开发可以显式选择 `node.source=launcher` 使用启动命令的 Node。

### 随运行时交付的插件

- Developer Tools、Cua Driver、Alpine Lake、团队协作和 Gateway Channels 登记在 `bundled_plugins`，发行模式使用预装配的 ZIP，源码开发使用预装配目录。Launcher 初始化时按清单交给配置安装器发布到 Home，插件启用和主题选择由各自配置决定。[发行归档](../../packaging/runtime/bundled-plugins.mjs) · [开发装配](../../scripts/launch/development/bundled-plugins.mjs) · [安装入口](../../configs/installer.py)
- [Cua Driver](../../plugins/cua-driver/plugin.jsonc) 是默认关闭的 Gateway 插件。开发目录与发行 ZIP 都由[包内装配](../../plugins/cua-driver/assemble.mjs)按[目标锁](../../plugins/cua-driver/upstream.lock.json)准备官方 CLI、辅助程序、许可及 Skill。安装到 Home 不增加工作区绑定，前台控制默认关闭。
- 团队协作 `backyard.team` 随应用更新。Workspace 从当前发行选定且经安装 owner 核验的本地制品装配，团队贡献随 Workspace 代次释放。Gateway 读取原配置和运行状态供 Workbench 展示。团队停用经 Workspace 配置提交后，由原队列和会话账本结算，已领取执行与历史仍归原 owner。[装配入口](../../plugins/team/entrypoint.py) · [Workspace 生命周期](../../app/workspace_lifecycle.py)
- MCP stdio 的 ZIP 随后台运行时交付，通过插件安装入口安装。Gateway Channels（QQ、飞书）默认预装并停用。预装不添加绑定、不启动插件进程或连接平台，已有启用设置保持不变。用户可在目标 Gateway 插件页启用，再到「通道」添加账号并开启连接。独立打包使用 `bun run plugin:pack:gateway-channels`，须传入 `--out`、`--target-json`、`--bun` 和 `--node`。[发行归档](../../packaging/runtime/bundled-plugins.mjs) · [通道插件打包](../../scripts/plugins/pack-gateway-channels.mjs)
- Node 插件装配时由 Bun 按锁准备依赖，禁用安装脚本，Developer Tools 使用应用运行时按目标 OS 和架构交付的原生进程监督器创建 PTY。Python 插件由 uv 准备包内依赖。Gateway 安装验证完整制品，运行使用目标 Node 或 Python。[插件源码指引](../../plugins/AGENTS.md) · [Gateway 包安装指引](../../app/gateway/plugins/AGENTS.md)

## 正式 Web UI

完整工作台入口为 `src/clients/workbench/`，复用 `src/clients/web/` 的 React 会话产品；Web 与 Electron 构建同一份工作台。development 模式由 Vite 提供 HMR，并将同源 `/api`（含 WebSocket）转发到 Gateway。基础端口为 Vite 8011、Gateway 8014；固定 dev 与显式偏移以 `bun run workspace dev status` 和启动记录为准，不复制 Codex App／SSH 转发端口为服务配置。

installed 模式正常运行时由 Python Gateway 直接监听原地址。带签名渠道的 Linux npm 安装在配置初始化失败、Gateway 启动失败或意外退出后，由 Launcher 临时接管原回环地址，重试前关闭监听并交还端口。源码 development 模式仍可由 Launcher 使用稳定代理支持 Gateway generation handoff。

installed 模式下，浏览器的静态 Web 资源由 Gateway 同源托管。Electron 自带 Workbench 资源，普通桌面入口通过 `--gateway` 连接已有 Gateway。Windows 完整安装版使用上文的托盘入口。构建与打包分别使用 `bun run build:electron` 和 `bun run package:desktop`。移动客户端的验证边界见 [客户端运行面与验收](../design-decisions/cross-client-testing-architecture.md)。

静态资源和 SPA fallback 必须位于 API、实时 WebSocket 与辅助代理路由之后。未知 `/api/*` 必须返回 API 错误，不能返回 `index.html`。

## 后端安全重启

安全重启流程为：

1. Gateway 获取目标工作区重启锁。
2. Workspace API 进入 `draining` 并拒绝新 Job。
3. Gateway 等待活动 Job、工具和持久化写入，默认最多 30 秒。
4. 超时且未显式 force 时，保留旧后端并返回 blockers。
5. force 时先把受影响任务持久化为 `interrupted`。
6. 停止旧 Workspace API，保留 Terminal 和 Browser。
7. 启动新 Workspace API并通过健康和 workspace identity 校验。
8. 新进程启动时对账任何失去执行所有者的旧 `running` 状态。

不得让两个完整 Workspace API 同时操作同一工作区数据。未来若引入 standby 启动，候选进程在 promotion 前不得接受任务或启动后台调度。

## 打包入口

桌面与后台都在目标系统及架构上原生构建。省略 `--platform` 时使用当前宿主，显式目标必须与宿主一致。支持的目标见各入口的 `--help`。

| 命令 | 产物和验收 |
| --- | --- |
| `bun run package:desktop` | Linux/macOS 生成连接已有 Gateway 的 Electron 桌面归档。Windows 默认生成包含 Gateway、后端和桌面的完整 EXE，以及在线更新组件。 |
| `bun run package:runtime` | Linux x64 GNU／macOS arm64／macOS x64 生成 npm 主包、组件和待签名清单，并从另一目录执行真实 npm 安装及产品验收。Windows x64 生成后台 npm 主包、组件和待签名清单、便携 ZIP 和后台完整 EXE。 |
| `bun run release:components` | 从 `--component-source` 的固定候选组件目录读取待签名清单，以 Ed25519 私钥签署并写入 `--destination`。`--npm` 生成精确依赖的 npm 平台包和组件包。Windows 桌面输出签名索引及固定附件。 |
| `bun run release:mirror` | 从 GitHub 或本地签名产物目录提供 Windows 内网更新源和最新完整安装包。 |
| `bun run verify:runtime:windows --output-root <桌面产物目录>/runtime` | 在 Windows x64 中验证 `package:desktop --with-standalone-runtime-packages` 生成的 npm 与便携版归档，检查安装、目录迁移、Gateway、Browser 和 Debug。 |

两个打包命令的 `--help` 在 Git 检查和创建产物之前显示完整用法。`--output-root` 控制本次所有构建与验收目录；默认 runtime 为 `out/packaging/<目标>/`，desktop 为 `out/packaging/electron/`，Windows desktop 的 runtime 位于其 `runtime/` 子目录。`--project-root` 显式选择源码 checkout；`--development` 只供根/实验源码验证，正式发布仍要求选定且干净的 release worktree。

开发试装使用 `bun run package:runtime --development` 或 `bun run package:desktop --development`。制品和摘要就绪后命令返回。`[package:ready]` 输出就绪耗时及结果文件的位置。桌面便携试装包使用 gzip 级别 3，写入时同步生成完整包摘要。需验收同一份后台制品时，运行 `bun packaging/runtime/verification/verify-posix.mjs --output-root <后台产物目录>` 或已有 Windows 验收命令。正式构建保留原生验收。

Windows 通过 `--windows-artifacts` 选择交付物。`installer` 生成完整 EXE 和摘要，是试装默认值。`release` 同时生成完整 EXE 和在线更新产物，是正式构建默认值。`components` 生成在线组件及待签名清单。`portable` 生成连接已有 Gateway 的 Electron 归档。在同一输出目录先构建组件再构建完整包时，完整包直接复用内容未变的归档。离线桌面 EXE 将已压缩组件写入 NSIS 容器，随包 Node 和清单先行释放。安装器在每个归档的 `File` 指令前判断复用，只释放缺失、损坏或变化的组件。健康同版维护仍修复稳定入口、快捷方式和登记。

Windows 桌面与 npm 共用[组件装配](../../packages/launcher/src/configuration/component-roots.mjs)。布局 1 的 Python 依赖、Chromium 和工作台各占一个独立根。程序继续读取运行时清单中的相对路径。Windows 桌面以安装目录下的 `components/` 保存实际目录，npm 以 Home 下的 `installations/components/` 保存对象。Windows 用本机目录联接，Linux 用相对目录链接。解释器、启动器与 Electron 等需要相邻布局的文件仍按清单装配。修复生成新对象，回收保护已选用、上一版、已准备及仍在使用的对象。卸载保留 Home 和工作区。不要单独移动某个版本或目录联接。

检查更新时仅比对本机登记和发行元数据。准备时核对复用内容，失效项重新计入下载量和空间。归档及分片按实际消费的字节校验，展开摘要在写入时计算。跨卷直接从缓存流入安装盘的私有暂存。切换与回退在停旧前复核实际目标，普通启动无需扫描全部文件。

Windows 一体桌面包包含本机运行时。传 `--with-standalone-runtime-packages` 时再交付独立后台制品，Linux x64 也可用此选项一次生成后台和桌面制品。Windows CI 与开启公开 npm 发布的 Insiders 联合构建使用 `--skip-runtime-installer`，生成独立后台 npm、验收使用的便携 ZIP 和完整桌面 EXE。Windows 后台单独打包也支持此选项。

联合构建共享 Workbench 的入口依赖、Worker、扩展和静态资源。在同一文件系统，公共文件通过硬链接进入桌面 renderer 和 Gateway Web 目录。构建结束清理后台展开目录。Windows 一体桌面打包在同一输出目录保留一份渲染构建结果。Workbench 源码、提交和构建工具一致时，直接复用校验后的渲染文件与 Gateway Web 归档。仅打离线 EXE 时，`component-cache/` 保留可按锁定输入复用的组件，以及按实际内容复用的后台应用和 Electron 运行时归档。新归档替换上一轮缓存，其余封装中间件随构建清理。

Workbench 的内置扩展由构建入口单独复用。固定上游、依赖锁、扩展转换和构建工具一致时，Web 与桌面从同一份缓存恢复扩展及内置清单，发行版本和输出目录不参与匹配。每个 checkout 在 `out/packaging/.workbench-extensions/` 按本机平台保留最近成功的一份。修改过的上游输入直接构建，不读取或更新共享缓存。隔离验证可用 `--extension-cache` 指定私有目录。

Workbench 的主包、Worker 和压缩后的静态资源按构建输入跨发行复用。`out/packaging/.workbench-bundles/` 为每个平台和 Web、桌面或联合构建方式保留最近成功的一代。发行版本、提交与日期由构建入口写入 `version.json`，并投影到首页供关于、更新和问题报告使用。Web 与桌面共享这份身份，浏览器启动时从首页取得。隔离验证可用 `--bundle-cache` 指定私有目录。

构建日志分别记录 Windows Python 解包、后台 ZIP、Electron 壳组装、独立 ASAR 写入和 NSIS 的耗时。

内置 MCP stdio 在同一 checkout 中按目标 Python 归档摘要、SDK 和锁定输入复用已准备依赖。候选更换暂存目录时沿用同一制品，避免把生成的解释器路径差异传播到应用组件。

正式打包默认先复用当前输出目录的组件。换用新输出目录时，默认读取固定 release checkout 的 `out/packaging/.component-cache/`，按发行类别和目标平台保留上次成功构建所需的组件归档、npm 组件包和回执。显式传入的 `--reuse-components-from <component-release 目录>` 优先于这些默认来源。Windows 桌面和独立后台分别使用 `windows-x64` 和 `windows-npm-x64` 清单。联合打包时，若指定的桌面制品目录含有 `runtime/component-release` 清单，独立后台也优先从该处复用。新一代构建缓存就绪后切换并回收旧代。缓存不保存完整 EXE、ZIP 或签名发行物，按版本输出的成品由原发布流程保留。组件签发复用已通过摘要检查的 npm 组件包，包含新签名的平台包重新生成。开发试装默认使用当前输出目录。

Python 解释器、锁定的 Python 依赖、Node 和 Chromium 优先按构建输入匹配旧归档，命中时校验归档本身。Windows 桌面的 Python 依赖和 Chromium 可直接交给安装包与在线发行，无须展开到构建暂存目录。Linux 对已有体积记录的 Python 依赖和 Chromium 也直接复用归档，SQLite 探针运行在验收实例。macOS Chromium 验签和 Windows 独立后台包仍需实际文件。POSIX 后台单独构建时，源码快照、提交身份和构建工具一致的 Workbench 可直接复用已记录体积的归档。联合构建还会生成桌面 renderer。其余已有组件按构建结果的实际内容判断复用。组件归档按字节摘要命名，同卷的构建、缓存和发布目录共享物理文件，跨卷复制。构建输入只写未签名清单，各候选的版本、提交和签名独立。

Windows 安装和启动验收在实际交互用户下执行。从 `releases/` 取完整 EXE，核对 SHA-256，并从真实桌面入口检查和安装下一固定候选。记录 Gateway、工作区、会话和组件传输。后台验收可独立读取原归档。发布签名前，各平台先完成对应原生验收。

命令不自动执行 npm publish 或登记用户验收基线。公开脚本位于 `scripts/release/`，共用阶段编排位于 `scripts/release/internal/package-product.mjs`。平台实现位于 `packaging/`，其中 `packaging/runtime/windows/` 负责 Windows 后台便携包与原生启动器。共用 ZIP 实现在 `packaging/archives/`，桌面与后台共用的 NSIS 模板在 `packaging/installers/windows.nsi`。

发行文件统一使用小写产品、平台、架构和版本，区分 `backyard-desktop-windows-x64-<版本>-setup.exe`、`backyard-runtime-windows-x64-<版本>-setup.exe` 与 `backyard-runtime-windows-x64-<版本>.zip`。桌面归档同样使用 `backyard-desktop-<平台>-<架构>-<版本>.tar.gz`；npm 包名和 runtime manifest 字段保持原契约。

## npm 组件分发

```text
backyard-ai
├── @backyard/runtime-linux-x64
└── @backyard/runtime-windows-x64
```

Windows x64 和 Linux x64 GNU 的 npm 平台包携带匹配版本的签名清单、公钥和精确组件依赖。npm 使用配置的 registry 和正常缓存。组件包版本绑定 SHA-256，超过 64 MiB 的组件归档按固定分段打包并在准备时按原签名清单校验完整归档。普通 `npm install -g backyard-ai`、`npm update -g backyard-ai` 和 `npm install -g backyard-ai@<version>` 只选择和准备该版本。禁用脚本或由其他用户布置共享包时，在首次 `bkyd start` 或 `bkyd restart` 准备。运行实例使用已发布的完整代，npm 更新后由 `bkyd restart --no-open` 显式启用。使用 `bkyd doctor --json` 核对选定、已准备及实际运行版本；不同 npm prefix 分别拥有自己的运行入口。Windows npm 安装在首次启动准备后台运行时代。macOS 两种架构保留本地组件化打包入口，公开发行等待对应原生验收。

本地后台热构建在同一输出根读取上次 `build-result.json`。组件包名及归档版本匹配且外层 tarball 的 SHA-256 与回执一致时，沿用 `tarballs/` 中已有文件，跳过切片和 `npm pack`。平台包和 Launcher 继续按本次候选生成；构建完成清理本次安装集合以外的旧 tarball。

带签名渠道的 Linux npm 安装在 Launcher 启动五分钟后首次检查，随后每小时检查。`bkyd update` 立即走同一个入口。Launcher 通过运行时代内置的 npm CLI 查询 `backyard-ai@latest`，仅取本地缺失的组件，切换前验证原公钥、来源、有效期和签名序号。工作区仍有运行任务时继续使用旧版。候选维护页与带凭据的只读状态通过验证后，原子保存启用代，再启动业务，同一 Home 和 npm 入口的 `bkyd start` 和 `bkyd restart` 均使用该代。npm 提供新的精确清单后，可用 `bkyd restart` 切到新清单对应的代。`bkyd doctor --json` 的 `npm.enabled` 显示渠道启用版本。设置 `BACKYARD_AUTO_UPDATE=0` 可关闭定时检查，显式更新仍可使用。

Linux npm 的「软件更新」、定时器与 CLI 共用同一安装操作。选择记录按 Home 和 npm 入口分开，选择与操作回执随组件协议 1。正常页面通过 Gateway 实时观察，断连后有限补读。维护页使用同一更新视图，保留首页或会话链接的完整 URL，不向业务 API 返回 HTML。运行任务、在途请求和专用长流仍阻止切换；常驻实时观察在确定工作区空闲后随旧 Gateway 关闭，页面向接替的 Gateway 恢复订阅。本机部署在 systemd 用户服务中时，使用 `ExitType=cgroup` 让更新进程与接替的 Launcher 在原服务组内完成交接。

本地 Insiders 发布随同一候选 Windows 安装包提供 Linux 更新使用的 npm 元数据和组件。镜像的 `/npm/` 仅服务当前 Insiders 发布和已保留的归档。可通过 Linux Launcher 的 `npm_config_registry` 把定时与手动在线更新指向该地址。公开 npm 的发布仍需显式选择。

安装资源位于 `${BACKYARD_HOME}/installations/`。卸载前先执行 `bkyd stop`，再执行 `bkyd installations clean` 清除无引用的安装资源。npm 入口已删除时，从活跃代用内置 Node 执行 `launcher/bin/bkyd.mjs stop`，然后通过同一入口执行 `installations clean`。旧 npm 整包版应先通过旧 CLI 停止，再安装首个组件化版本。Home 配置、密钥和工作区数据沿原生命周期保留。

Windows x64 普通版和 Insiders 默认使用同一个固定地址 `https://843773493.github.io/backyard-updates/`。两版从 `updates/channels/windows-x64/` 分别读取 `stable.json` 和 `insiders.json`，验签后从 `843773493/backyard-updates` 的 `v<版本>` 或 `v<版本>-insiders` 下载清单和组件。

手动发布和 CI/CD 采用同一附件归属。产品仓库 `843773493/backyard` 的 Releases 提供完整安装包，更新仓库 `843773493/backyard-updates` 的同名 Releases 提供 SHA-256 校验文件、签名索引、固定清单、组件化更新包和后台便携 ZIP。产品发布说明链接更新附件。GitHub Pages 提供原签名索引，npm 包沿用 npm registry。

操作者从 `main` 手动运行 `publish-backyard-release`，输入已经验收的完整候选 SHA 和版本标签。工作流创建固定的 `release/v<版本>`，两平台从同一 SHA 原生构建并上传 Actions 产物。发布工作流在 `boxteam-release` 环境读取签名凭据及 `BACKYARD_UPDATES_TOKEN`。跨仓凭据只授予 `backyard-updates` 的 `Contents: write`，产品仓库则使用本次工作流的 `GITHUB_TOKEN`。工作流核验两个 Draft 的附件并发布 npm 包，再公布 Release。按工作流摘要，在更新仓库运行 `Publish Windows update feed`，选择 `stable` 和该版本标签。Pages 核对两个 Release 均已就绪后部署原索引，并保留另一渠道及有效的过渡入口。

已安装的 Windows 桌面从「设置 → 软件更新」修改本机下载地址。普通版和 Insiders 恢复默认均回到官方固定地址。隔离测试渠道通过本机设置显式选择地址。本机 Home 只保存自定义地址，检查更新继续使用同一安装的公钥、渠道和已接受记录。Windows 的已准备计划在切换地址后需重新检查，仍可复用校验通过的组件。

在固定 release 的 `out/update-mirror/.env` 设置 `BACKYARD_UPDATE_MIRROR_PORT` 和原 `BACKYARD_COMPONENT_PUBLIC_KEY`（PEM），从 release 根目录运行 `bun --env-file=out/update-mirror/.env run release:mirror`。镜像监听 `0.0.0.0`，可把内网、Tailscale 或 NetBird 的目录地址填入本机设置。完整包入口为 `/installers/latest.exe`，校验和位于 `/installers/latest.exe.sha256`。镜像在 Windows 桌面版的原签名及文件核验通过后切换，并清理上一版完整包。若刷新失败，已准备的版本继续可读。

本地签发从固定 release 目录运行 `bun --env-file=../../../.env run release:components`。根 `.env` 的 `BACKYARD_COMPONENT_SIGNING_KEY_FILE` 指定 Ed25519 私钥文件的绝对路径。显式提供的 `--signing-key` 优先。

将 `BACKYARD_UPDATE_MIRROR_LOCAL_RELEASE` 指向 `release:components` 的签名输出目录。先把对应版本的完整安装包及其 `.sha256` 放入该目录，再签发渠道索引。镜像使用同一公钥和渠道序号校验产物。镜像隔离验收产物时，在同一配置文件用 `BACKYARD_UPDATE_MIRROR_CHANNEL` 指定已签发的测试渠道。

### 本地 Insiders 发行

在固定 release checkout 对同一提交做原生构建。Insiders 使用独立的 `bkyd-insiders` CLI 和 `@backyard/insiders-runtime-*` 平台包及组件，Windows 默认安装在 `%LOCALAPPDATA%\Programs\Backyard Insiders`。Home 默认是 `~/.backyard-insiders/`，Gateway 和默认 Backend 端口分别为 8114 和 8110。版本仍取根 `package.json`，两版可独立安装和运行。

- 从固定 release 目录运行 `bun --env-file=../../../.env run release:insiders --destination <签名产物目录> --sequence <序号> --expires-at <UTC ISO 时间>`，并提供另一平台的同提交产物。本地镜像使用 Windows 桌面完整安装器和更新组件，以及 Linux npm 包。在 Linux 上提供 `--windows <桌面产物目录>`，入口会构建并验收本机后台包。在 Windows 上提供 `--linux <后台产物目录>`，入口使用根 `.env` 中的 `BACKYARD_COMPONENT_PUBLIC_KEY` 构建本机桌面产物。私钥在构建后才读取。原生产物分别放在 `out/packaging/linux-x64-insiders/` 和 `out/packaging/electron-insiders/`。
- 同时提供 `--windows` 与 `--linux` 可复用两边原生产物。签发失败时保留它们及旧渠道。全部签名完成后才可发布测试 npm 包和切换镜像来源。重复传 `--from <旧提交 SHA>` 可指定已核对兼容的 Linux 来源。显式传 `--publish-npm` 时，Windows 本机构建还会产出并验收独立后台包，复用 Windows 构建时则要求桌面产物目录含同提交的后台组件。此模式将两个平台的 npm 包发布到公开仓库，安装入口为 `npm install -g backyard-ai-insiders`，命令为 `bkyd-insiders`。
- 将 `BACKYARD_UPDATE_MIRROR_LOCAL_RELEASE` 指向签名产物目录，把 `BACKYARD_UPDATE_MIRROR_CHANNEL` 设为 `insiders`，在镜像的 `.env` 中指定固定端口和匹配的测试公钥。运行 `bun --env-file=out/update-mirror-insiders/.env run release:mirror`。镜像使用单独缓存。在「设置 → 软件更新」保存镜像目录地址。
- Windows Insiders Launcher 读取镜像的 `channels/windows-x64/insiders.json`。用 `BACKYARD_UPDATE_MIRROR_WINDOWS_FIRST_HOP` 指定独立的首跳签名产物目录后，Windows Insiders 1.0.7 继续读取原 `channels/insiders.json`，通过原更新按钮安装固定的 Launcher 候选，并继续使用已保存的镜像目录。首跳索引有效期结束后，旧地址停止提供更新。
- 官方 Windows Insiders 先在产品仓库推送与候选匹配的 `v<版本>-insiders` 标签，再用 `release:insiders --publish-github 843773493/backyard` 发布两仓库的预发行。最后从更新仓库运行 `Publish Windows update feed`，选择 `insiders` 和该版本标签。需要接续旧版时用 `bridge_tag` 选择支持固定地址的候选。Pages 的 `channels/insiders.json` 和 `channels/windows-x64/insiders.json` 共用该候选的原签名索引、固定清单和组件。工作流保留有效的过渡版本，同一序号只接受同一原件，显式更新过渡版本时递增序号。
- 自建 GitHub 预发行可用 `--publish-github <owner/repo>`，从该仓库的匹配标签发布 Windows 完整包、校验和及签名组件。Windows 软件更新设置可填入 `https://github.com/<owner>/<repo>/releases/download/v<版本>-insiders/` 以跟踪该固定版本。Insiders 的预发行、签名信任与普通版的 Latest 独立。

Windows 桌面更新访问 GitHub 与官方 Pages 时遵循进程环境中的 `HTTPS_PROXY` 和 `NO_PROXY`，GitHub 附件重定向沿用同一连接策略。

首个组件化 Windows 版本通过完整离线安装包写入安装代次及组件记录。既有安装按其版本的规则校验渠道，完整 EXE 仍可用于升级。

Windows 首装默认写入当前用户的 `%LOCALAPPDATA%\Programs\Backyard`。「安装位置」页可分别选择程序和 Home 的上级文件夹，按发行版补齐目录名并显示完整路径。选择已带对应目录名的文件夹时直接使用，也可恢复默认。升级和修复沿用已登记的两个目录。系统盘可选当前用户的个人目录或 LocalAppData，其他本机固定磁盘可选当前用户可写的位置。安装器拒绝 Windows、Program Files、其子目录和需要提权的目录。旧系统级安装须从 Windows 设置卸载旧程序，再按用户安装并通过「使用已有数据目录…」选回原 Home。桌面更新先下载、验签和组装，后台结果只更新入口状态，不主动展开浮层。帮助菜单、管理菜单、标题栏和托盘共享该状态。桌面可后台准备，也可在托盘正常退出且后台空闲时应用。设置 `BACKYARD_AUTO_UPDATE=0` 可关闭后台检查及退出时自动应用。
