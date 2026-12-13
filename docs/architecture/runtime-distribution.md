# BoxTeam 运行时与分发架构

## 发行来源与运行模式

BoxTeam 区分“代码从哪里来”和“以什么方式运行”，不为每种安装方式维护独立的服务编排。

| 发行来源 | 运行模式 | 默认数据目录 | Web UI | Python |
|---|---|---|---|---|
| 源码 checkout | development | 当前 worktree 的 `out/development-runtime/boxteam-home/` | Vite/HMR | 仓库 `.venv` |
| 源码安装产物 | installed | `~/.boxteams/` | Gateway 静态资源 | 安装产物内置 |
| npm 安装产物 | installed | `~/.boxteams/` | Gateway 静态资源 | 平台包内置 |

`BOXTEAM_HOME` 可以显式覆盖默认数据目录。源码安装和 npm 安装必须使用相同的 staging 布局、runtime manifest 和启动逻辑；二者只允许在产物来源和升级方式上不同。

共享根、固定 dev/release 与日期实验 worktree 通过 `bun run worktree` 管理，固定源码实例通过 `bun run workspace` 选择。职责、命令与迁移支持规则见 [worktree 与发布迁移约定](worktree-and-release-policy.md)。正式发布入口检查固定来源及提交，验收证据另外显式登记。

## 源码实例运行与验证

1. 在 JS/TS 环境中使用 `bun`；使用 `bun install` 安装依赖，使用 `bun run dev` 启动本地开发环境。
2. `bun run dev` 等价于 `bun run workspace dev start`：从根 worktree 启动 Vite 与 Browser 前端，从固定 `out/worktrees/dev/` 启动 Launcher、Gateway、Workspace 与辅助后端；Terminal attach 资源由 Gateway 发布，Terminal 插件由 Gateway 管理。Home 默认属于 dev。根源码自测使用 `bun run dev:root`；显式指定后端使用 `bun run dev --backend-root <绝对源码路径>`，状态与停止命令传同一选项。启动器用 `BOXTEAM_PROJECT_ROOT` 绑定后端、`BOXTEAM_FRONTEND_ROOT` 绑定前端，展示两侧路径和实际 Home；Linux 使用 transient user-systemd unit，Windows/macOS 使用 detached 进程组。基础端口为后端 8010、Vite 8011、Gateway 8014、Browser 辅助端口 8015/8016；固定 dev 默认偏移 100，实际以管理记录为准。默认监听 `127.0.0.1`，跨机访问需显式设置 `BOXTEAM_DEV_LISTEN_HOST`。
3. `scripts/launch/dev.mjs` 启动前核对所选端口布局；默认包括 8010–8016 和调试端口 8002。发现占用直接报错，不按端口杀进程。实例启停由其已有 manager/launcher 归属管理；其他任务或开发者实例占用时选择独立布局。需要验证完整 Web 产品时统一重启本实例，不只重启后端而保留旧 Gateway 或旧前端；固定 dev 使用 `bun run workspace dev start|stop|status`。
4. `bun run dev` 在完整服务就绪后返回，`bun run dev:status` 查看状态，`bun run dev:stop` 停止并回收对应平台的服务组。只有需要前台调试整组进程时才使用 `bun run dev:foreground`；任一关键进程退出时仍会停止其余进程。
5. 验证 Web 可用性不能只检查 8010 健康接口或 8011 HTML。至少应通过 8011 实际请求 `/api/gateway/health`、`/api/gateway/workspaces` 和 `/api/v1/workspace`，确认页面初始化链路、激活工作区以及响应头/响应体 `request_id` 均正确；涉及交互时还应进行真实浏览器测试。
6. 在 Python 环境中使用 `uv`；使用 `uv sync` 安装依赖。仅调试单个工作区后端时可使用 `uv run uvicorn app.main:app --host 127.0.0.1 --port 8010`，但这不代表 Gateway 和 Web 全链路已经启动。
7. 工作区后端 API 文档位于 http://127.0.0.1:8010/api/v1/docs；Gateway API 文档位于 http://127.0.0.1:8014/api/gateway/docs。

## 进程所有权

```text
BoxTeam Launcher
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

## 远程 Gateway

远程连接的控制边界是 Gateway，不是单个 Workspace API：

```text
本地 Gateway
└── SSH loopback tunnel
    └── 远程 Gateway
        ├── 远程工作区 A
        └── 远程工作区 B
```

本地 Gateway 从远程 Gateway 发现其直接管理的工作区，并把业务请求、事件流、辅助服务请求和后端重启请求委托给远程 Gateway。首个协议版本不导出远程 Gateway 从第三个 Gateway 导入的工作区，避免递归、循环和不清晰的进程所有权。

Gateway-to-Gateway 凭据与浏览器本地凭据分离，只存放在 `${BOXTEAM_HOME}/state/gateway/` 控制面目录，不进入工作区 `.boxteam/`、前端 DTO 或日志。

## 页面实时订阅

同一页面到同一入口 Gateway 的常驻业务事件统一使用 `/api/gateway/realtime` WebSocket。会话、Thread、工作区和远端目标只增加逻辑订阅，不各自占用一条 HTTP SSE 连接。共享范围是当前页面与入口 URL，不跨浏览器标签页；Vite 热更新连接也不属于业务连接。

```text
业务 API／Hook
  → api/stream/realtime.ts：凭据、逻辑订阅消费和领域错误
  → src/shared/realtime.js：页面共享 WS、订阅 ID、取消、字节额度和有界重连
  → 入口 Gateway /api/gateway/realtime
  → 原 ASGI HTTP 路由／目标代理
  → 原领域事件 owner：授权、快照、事件、游标和心跳
```

Gateway 只复用传输，不合并领域事件、不读写工作区业务数据，也不创建第二事件总线。工作区活动、导航快照、消息、Trace、文件、持续任务、留言和插件状态／命令／配置声明均走该入口。领域 HTTP 事件端点统一返回 `application/x-ndjson`（每行一个 `{type:"event",event,id,data}` 或 `{type:"heartbeat"}`），继续服务透明代理及非页面消费者；不再生成或解析常驻业务 SSE。有限搜索和模型配置测试仍是原请求的 HTTP 流，不自动重放。

- 客户端复用 `http.ts` 的凭据获取／失效机制，凭据放认证首帧，不放 URL。同一旧连接的并发认证失败只按原凭据身份发起一次刷新，不让迟到的旧 401 撤销新连接。认证完成后以 `subscribe`／`unsubscribe` 管理逻辑请求；`ack` 只确认已消费字节，不代表业务执行成功或推进领域游标。
- 逻辑请求保留原路径、方法、请求体、目标身份和游标；Gateway 仅允许已登记的事件入口及路由／游标头，并使它重新经过原 HTTP 鉴权和 Trace。每条逻辑请求有自己的 `request_id`，响应头和错误仍属于原 owner；握手身份不替代逻辑请求身份。
- 所有 WS 帧均为可读 JSON 文本：`ready`／`headers`／`event`／`heartbeat`／`end`／`error`；事件帧携带 `subscription_id`、`event`、`id`、结构化 `data`，不包裹 SSE 或 JSON 字符串。HTTP 拒绝在 headers 帧保留 status、原响应头及 error_body；订阅异常保留 request_id、path 与安全 detail。合同见 `proto/boxteam/gateway/v2/realtime.proto`，实现入口见 `app/gateway/server/realtime.py`。
- 每订阅有 1 MiB 未确认文本窗口，按完整 WS 文本帧的 UTF-8 字节计数。单条超过窗口的大事件可独占窗口，确认前不再发送下一条；不拆业务事件为字节碎片。慢订阅独立反压。响应头期限、空闲判断和取消也按逻辑订阅执行，其他订阅的心跳不能掩盖某个 source 停滞。
- 每个物理连接的逻辑订阅计数上限为 128，超限的新订阅按 429 拒绝并在消息中给出上限值；内存边界仍由该连接的 48 MiB 发送预算和单条行字节上限承担，计数上限只用于挡住失控客户端。工作台每个打开的会话编辑器、面板和插件观察者各自持有一条常驻订阅，不要按较小的视图数量估算。
- 断线与常驻源 EOF 由共享客户端有界重试，请求工厂重新取得各 owner 已消费的游标。最多退避重试六次；稳定观察至少两个默认心跳周期才重置预算，不能每收到一帧就清零。有限消息流显式允许 EOF；永久拒绝、游标失效和协议错误直接交付，游标恢复仍由对应业务按原快照处理。不借共享连接重放写操作，不在业务 Hook 再叠加传输重试。可归属某订阅的协议错误只取消该订阅；无法定位订阅的非法帧、认证失败或物理连接失败才影响整个连接。独立终端页面复用同一预算，停止重试后可由用户刷新重新观察。
- 取消单个订阅须关闭其原迭代器、上游和租约；清理任务保持登记直至完成，不在控制帧循环中等待它阻塞其他订阅，连接关闭时统一等待未结清任务。迟到的已取消数据不再交付。已取消的调用不创建连接，最后订阅释放后关闭共享连接。隐藏视图按原观察生命周期释放，不能因此停止 Agent、任务或 PTY。

终端 PTY 字节、DAP、浏览器画面／输入保留专用协议连接。嵌入终端的资源通知复用宿主逻辑订阅，独立 attach 页面使用相同共享连接实现；后台 Backend 对插件的事件订阅仍属于 Backend，自身不是浏览器页面连接。

新增常驻事件须同时接入原领域 owner、Gateway 允许列表和共享客户端；不能恢复已删除的 `/workspace/observations/stream` 聚合器。验证应观察真实 WS 的订阅／响应头／数据／结束帧，覆盖多视图、跨工作区、断线游标、独立取消和慢流，并保留普通 HTTP 请求可达证据；观察工具复用 `tests/support/workbench/realtime.mjs`。

## 数据目录

```text
${BOXTEAM_HOME}/
├── config/
│   ├── .env
│   ├── gateway.jsonc
│   ├── gateway_schema.jsonc
│   ├── workspace.jsonc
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

产品级 Agent Skill 源码位于 `resources/skills/`，不属于 `asset/` 测试模板。运行时发行包将其复制到 `application/resources/skills/`；manifest 通过 `skill_resources` 声明该目录。Gateway 根据 `runtime.workspace.default_skill_groups` 把默认 Skill 组传给受管 Workspace，Workspace 以只读虚拟路径加载它们。

工作区业务数据继续位于 `${workspace}/.boxteam/`。Launcher、Gateway 和安装器不得把会话、检查点或工具结果写入全局控制面目录。

同一个 `BOXTEAM_HOME` 同一时间只允许一个 Launcher 监督的 Gateway。npm 与独立安装默认共用当前用户的 `~/.boxteams`，开发环境默认使用隔离的 `~/.boxteams-dev`。安装位置只决定程序资源，不另建一套用户配置或密钥。

启动和显式配置初始化通过同一实例准入：短时原生文件锁串行检查并发布生命周期锁，只有取得所有权的入口执行配置初始化和启动。第二个兼容入口通过既有本地控制通道发送带 PID/token 的连接请求；后台尚未就绪时等待同一次启动，已就绪时直接返回实际地址，不重复启动或健康探测。当前兼容规则为软件版本完全一致，且开发与安装模式不能混用同一个 Home。版本不一致时报告现有版本、安装来源和请求版本，原实例保持运行；普通 start 不自动停旧服务，用户显式 restart 才进行切换。失效锁只在确认原进程不存在后替换，损坏或无法确认的记录保留并报错。

关闭窗口后，托盘和后台继续运行。托盘「退出」保存并关闭窗口，再由原 Launcher 停止所属服务组。重复打开桌面仍由 Electron 自己的单实例机制唤起窗口。当前 Launcher 在 Gateway 就绪后打开桌面，启动服务前的加载窗口和分阶段动画尚未实现。Windows 安装器目前仍自带后台运行时，没有改为在线 npm 安装器。

Windows 安装器从 64 位系统安装记录读取原目录和版本：新版替换原目录，同版本允许修复，较旧版本拒绝覆盖；首次安装不会覆盖未登记的同名程序资产。交互升级在确认后解包新资产，通过交互桌面请求旧客户端保存退出，再调用原 Launcher 停止当前 Home 的后台。退出失败时可在安装器重试或取消。替换前由 Restart Manager 核对文件占用；其它安装（含 npm）占用同一 Home，或其它 Home 仍占用该安装的文件时，保留旧程序并报告原因。

程序替换只处理固定程序资产，先改名备份到 `.boxteam-previous`，再从 `.boxteam-incoming` 安装。跨版本升级按安装组件摘要复用仍在原目录的 Python 解释器和独立依赖、Node、Chromium 等组件。相同组件跳过解包，停旧后通过目录内重命名进入新版。无组件摘要的旧安装和同版本修复完整解包。安装包仍各自包含完整程序资产，可离线首次安装。

普通安装失败将复用组件归还后恢复旧资产，成功清除旧文件。断电等进程外中断留下的目录保留并明确报错，不猜测恢复方向。配置、密钥、会话及工作区数据不参与程序替换；`BOXTEAM_HOME` 位于 `runtime/` 或 `launcher/` 内时拒绝升级或卸载。持久化格式转换继续由各数据 owner 执行，安装器不增加数据迁移。

安装结束默认勾选“启动 BoxTeam”，通过交互桌面 Shell 启动，避免继承管理员身份；静默安装不自动启动。卸载也先正常关闭桌面并停止所属后台，只删除程序资产，保留 Home、工作区和安装目录中的其它文件。安装或卸载错误显示原因，并追加到 `%TEMP%\BoxTeam-install.log`。NSIS 事务的 Wine 测试使用明确的 OS API 替身；真实 Restart Manager、UAC 和后台停机仍需 Windows 产品验收。

启用在线更新的 Windows 完整安装包预置渠道地址和 Ed25519 公钥，并登记来源提交、协议及安装代次。没有这些记录或选择自定义安装位置时，使用同版或新版完整 EXE 维护。系统默认位置的用户可以在托盘菜单选择「检查更新」，确认下载及退出安装。下载期间原实例仍可使用。安装器在原程序关闭前核对签名、安装代次、数据兼容性及磁盘空间。新版经实际 Gateway、工作区和桌面工作台就绪确认后提交，失败时先确认新版退出，再恢复旧程序。若诊断显示存在未结清的事务，保留日志及备份目录并按维护入口核对原安装。

## 配置生命周期

配置生成属于安装或显式初始化动作：

- `boxteam config init` 只创建缺失配置。
- `boxteam config init --force` 才允许整文件重建。
- `config init`（包括 `--force`）在同 Home 服务启动或运行期间拒绝修改，须先停止服务。
- 普通 `boxteam start` 只初始化缺失配置，不覆盖已有用户配置。
- `bun run dev` 在启动进程前把源码 `.env`、完整 Gateway 开发配置和完整 Workspace 开发配置安装到 development home。
- development、源码安装和 npm 安装在运行期都只读取 `${BOXTEAM_HOME}/config/.env`、`gateway.jsonc`、`workspace.jsonc` 和显式工作区的 `.boxteam/workspace.jsonc`，不直接读取源码配置。
- Gateway 只读取用户级 Gateway 配置；Workspace 只沿入口文档显式声明的 `extends` 父链解析，只有最终有效配置发生变化才触发 reload revision。

## Runtime manifest

每个可运行产物携带版本化 manifest，至少声明：

```json
{
  "schema_version": 1,
  "distribution": "npm",
  "version": "<root package.json version>",
  "python_executable": "python/bin/python",
  "application_root": "application",
  "skill_resources": "application/resources/skills",
  "web_assets": "web/dist",
  "chromium_executable": "chromium/chrome",
  "node": {
    "source": "bundled",
    "executable": "node/bin/node"
  }
}
```

所有相对路径以 manifest 所在运行时根目录解析。Launcher 不通过当前目录、`.git`、`pyproject.toml` 或自身父目录猜测安装形态。

npm 与独立发行版的 Node 来源均为 `bundled`，通过 manifest 中的相对路径定位（Linux `node/bin/node`，Windows `node/node.exe`），不要求加入用户 PATH。源码开发可以显式选择 `node.source=launcher` 使用启动命令的 Node。

## 正式 Web UI

完整工作台入口为 `src/clients/workbench/`，复用 `src/clients/web/` 的 React 会话产品；Web 与 Electron 构建同一份工作台。development 模式由 Vite 提供 HMR，并将同源 `/api`（含 WebSocket）转发到 Gateway。基础端口为 Vite 8011、Gateway 8014；固定 dev 与显式偏移以 `bun run workspace dev status` 和启动记录为准，不复制 Codex App／SSH 转发端口为服务配置。

installed 模式下由 Python Gateway 直接监听 8014；Launcher 只负责启动、信号转发和进程生命周期，不再占用 8014 做反向代理。源码 development 模式仍可由 Launcher 使用稳定代理支持 Gateway generation handoff。

installed 模式不启动 Vite，由 Gateway 同源托管静态 Web 资源。Electron 是现有工作台的桌面容器，自带静态资源并连接已有 Gateway，宿主只负责窗口、生命周期和固定存储；使用 `bun run build:electron`／`bun run package:desktop` 构建打包。React Native 和 Mobile Web parity 仍是独立 TODO，不能替代原生验收。

静态资源和 SPA fallback 必须位于 API、SSE、WebSocket 与辅助代理路由之后。未知 `/api/*` 必须返回 API 错误，不能返回 `index.html`。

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

省略 `--platform` 时，打包目标是执行命令的机器的系统和架构。`--platform` 选择产物的平台，以下是桌面和后台共用的构建约定。

| 执行环境 | 目标 | 构建方式 |
| --- | --- | --- |
| 入口支持的宿主 | 省略 `--platform` 或指定与宿主一致的目标 | 在当前机器原生构建 |
| Windows x64 | `--platform windows-x64` | 在当前 Windows 机器原生构建 |

| 命令 | 产物和验收 |
| --- | --- |
| `bun run package:desktop` | 当前平台 Electron 桌面归档与 SHA-256。Windows 还生成包含 Gateway、后端和桌面的完整安装器。Linux/macOS 桌面连接已有 Gateway。 |
| `bun run package:runtime` | Linux x64 GNU／macOS arm64／macOS x64 生成 npm 主包、组件和待签名清单，并从另一目录执行真实 npm 安装及产品验收。Windows x64 生成后台 npm 包、便携 ZIP 和后台完整 EXE。 |
| `bun run release:components` | 从固定候选打包结果以显式 Ed25519 私钥签署组件版本清单。可按目标生成精确版本 npm 平台包，或原子切换 Windows 更新渠道。 |
| `bun run verify:runtime:windows --output-root <桌面产物目录>/runtime` | 在 Windows x64 中使用已经构建的 npm 与便携版归档，独立检查安装、目录迁移、Gateway、Browser 和 Debug。 |

两个打包命令的 `--help` 在 Git 检查和创建产物之前显示完整用法。`--output-root` 控制本次所有构建与验收目录；默认 runtime 为 `out/packaging/<目标>/`，desktop 为 `out/packaging/electron/`，Windows desktop 的 runtime 位于其 `runtime/` 子目录。`--project-root` 显式选择源码 checkout；`--development` 只供根/实验源码验证，正式发布仍要求选定且干净的 release worktree。

Windows 安装和启动验收在实际交互用户下执行。从 `releases/` 取完整 EXE，核对 SHA-256，并从真实桌面入口检查和安装下一固定候选。记录 Gateway、工作区、会话和组件传输。后台验收可独立读取原归档。发布签名前，各平台先完成对应原生验收。

命令不自动执行 npm publish 或登记用户验收基线。公开脚本位于 `scripts/release/`，共用阶段编排位于 `scripts/release/internal/package-product.mjs`。平台实现位于 `packaging/`，其中 `packaging/runtime/windows/` 负责 Windows 后台便携包与原生启动器。共用 ZIP 实现在 `packaging/archives/`，桌面与后台共用的 NSIS 模板在 `packaging/installers/windows.nsi`。

发行文件统一使用小写产品、平台、架构和版本，区分 `boxteam-desktop-windows-x64-<版本>-setup.exe`、`boxteam-runtime-windows-x64-<版本>-setup.exe` 与 `boxteam-runtime-windows-x64-<版本>.zip`。桌面归档同样使用 `boxteam-desktop-<平台>-<架构>-<版本>.tar.gz`；npm 包名和 runtime manifest 字段保持原契约。

## npm 组件分发

```text
boxteam
├── @boxteam/runtime-linux-x64
└── @boxteam/runtime-windows-x64
```

Linux x64 GNU 的 npm 平台包固定匹配版本的签名清单、公钥和组件源。普通 `npm install -g boxteam`、`npm update -g boxteam` 和 `npm install -g boxteam@<version>` 只选择和准备该版本。禁用脚本或由其他用户布置共享包时，在首次 `boxteam start` 或 `boxteam restart` 准备。运行实例使用已发布的完整代，npm 更新后由 `boxteam restart --no-open` 显式启用。使用 `boxteam doctor --json` 核对选定、已准备及实际运行版本；不同 npm prefix 分别拥有自己的运行入口。Windows x64 沿用 npm 后台运行时。macOS 两种架构保留本地组件化打包入口，公开发行等待对应原生验收。

安装资源位于 `${BOXTEAM_HOME}/installations/`。卸载前先执行 `boxteam stop`，再执行 `boxteam installations clean` 清除无引用的安装资源。npm 入口已删除时，从活跃代运行 `node/bin/node launcher/bin/boxteam.mjs stop`，然后通过同一入口执行 `installations clean`。旧 Linux 整包版应先通过旧 CLI 停止，再安装首个组件化版本。Home 配置、密钥和工作区数据沿原生命周期保留。

签名发布使用可原子写入的静态文件根。Windows 打包通过 `--windows-channel-url`、`--windows-channel-name` 和 `--windows-channel-public-key` 嵌入渠道信任根。签名发布先写固定组件与清单，再公布依赖入口或渠道。稳定渠道只允许明确验收且无需转换持久数据的来源提交。隔离验收单独使用测试公钥、测试渠道和回环地址，通过 `--isolated-channel` 指定。公开 CI 发布由受控的 `boxteam-release` 环境显式触发，使用其静态存储和签名权限，先核对所有匹配平台包可用，再公布同版本的唯一 npm 主包。

首个组件化 Windows 版本通过完整离线安装包写入安装代次及组件记录。发布这个版本时留空在线来源、序号和有效期，保留现有渠道。后续在线发布填写已验收来源，发布前先核对其持久化格式与目标版本兼容。
