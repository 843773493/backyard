## Context

`resources/plugins/developer-tools/plugin.jsonc` 的入口指向 `src/workspace-services/`，`pack-developer-tools.mjs` 维护跨目录文件清单。Gateway 的 `auxiliary_proxy.py` 另外直接发布终端与浏览器 attach 页面，发行应用也单独打入这些页面。现有 SDK 已通过 Bun workspace 和 uv editable 支撑主程序开发，独立插件则使用包内 SDK 制品。`unify-workbench-theme-surfaces` 已建立主题解析、控件呈现和跨文档外观同步规则，迁移沿用其 owner。

## Goals / Non-Goals

**Goals.** 按发布包定位源码、私有测试与依赖。使同一个包在仓库内、独立目录及 Gateway 安装后三种场景都具有明确入口。用一个可独立消费的按钮验证 UI 边界。

**Scope.** 此切片沿用现有插件清单、扩展点、主题格式、attach 地址、运行实例与持久化语义。第三方标签页的注册、授权和生命周期是后续扩展点工作。产品私有组件和业务界面继续由各自 owner 维护，首版公共 UI 范围是图标文本按钮及其所需的样式。

## Decisions

### 1. 源码目录按发布包和发布面归属

```text
plugins/
├── example-ts/                 # TypeScript 插件源码布局示例
│   ├── plugin.jsonc            # 运行入口示例为 dist/entry.js
│   ├── package.json
│   ├── bun.lock
│   ├── tsconfig.json
│   ├── src/entry.ts
│   └── tests/
├── developer-tools/           # 现有 JavaScript 服务插件包
│   ├── plugin.jsonc、package.json、bun.lock
│   ├── src/
│   │   ├── terminal/server/
│   │   ├── browser/server/
│   │   ├── debug/server/
│   │   └── shared/             # 有实际包内复用时才建立
│   └── tests/
├── gateway-channels/          # 现有 JavaScript 包，入口 src/entry.mjs
│   ├── plugin.jsonc、package.json、bun.lock
│   ├── src/、skills/
│   └── tests/
├── mcp-stdio/                  # 现有 Python 插件
│   ├── plugin.jsonc、pyproject.toml、uv.lock
│   ├── bridge.py
│   └── tests/
└── alpine-lake/                # 声明式主题插件
    ├── plugin.jsonc
    └── 图片与装饰素材

packages/ui/                    # 普通依赖包 @backyard/ui
├── package.json
├── src/action-button/          # 公共按钮结构、样式和紧凑行为
└── tests/
sdk/{node,python}/              # 公开运行能力、生成协议、真正跨宿主的协议适配
src/clients/shared/web-ui/
└── attach/{terminal,browser}/  # 由产品发布的附着页面
src/clients/{workbench,web}/    # 产品渲染、主题解析和业务接入
tests/{unit,contracts,integration,e2e}/
scripts/plugins/                # 既有装配工具和主仓库接入
out/                            # 可重建制品、缓存及测试输出
```

- `developer-tools` 继续以一个包发布三个服务。服务端、私有存储和状态、服务端协议适配一起搬。用包内根相对入口及已有打包规则代替逐个枚举其它源码目录，产物只含清单、运行代码、发布资源与已准备依赖。源码根用 `plugins/`，现有 `resources/plugins/` 的源码职责整体移走。发行内部资产路径按现有 Launcher/manifest 解析，源码路径无需与之相同。
- Gateway 继续负责现有 attach URL。终端和浏览器的产品页面从客户端目录发布，发行只为原 Gateway 路由带入一份页面。源中确实在插件进程和产品页面双向消费的编码器，收敛到现有 Node SDK 的协议导出；两侧面向同一生成源。仅跨渲染而不属于 wire 的行为留在客户端层，例如外观 DOM 适配。终端命令标记若已进入两侧消费的线协议，只有公共标记解释留在协议适配，命令匹配、执行状态和缓冲仍归终端插件。禁止按同名 `shared` 目录批量搬业务代码。
- 插件包内相对导入正常使用。跨包用声明的包名或公开子路径。独立源码目录带构建入口、锁和必要资源，可在仓库外由文档指定的版本化工具与依赖准备。主仓库已有打包器继续调用同一装配实现；独立开发入口不得隐式回到主仓库找服务源码、构建脚本或全局依赖。继续通过现有插件安装和精确目标服务入口访问。

目录树中的 `example-ts` 用来说明源码和入口的对应关系。TypeScript 插件在装配阶段生成 `dist/entry.js`，其清单继续声明 Node 运行时。纯 JavaScript 包可以直接装配现有 `.js` 或 `.mjs` 入口。Python 包保留自己的 `.py` 入口并装配 wheel 依赖；多模块包可用自己的 Python 包目录。三种运行型包都向 Gateway 交付同一种完整目录。`packages/ui/` 随使用方的构建交付，通过依赖声明提供控件，`plugin.jsonc` 由需要独立安装的插件持有。

### 2. UI 包只公开共用控件与已生效主题的消费边界

- 先从 `panelShared.css` 及现有图标文本按钮使用处迁出一套框架中立的按钮结构、样式和按容器宽度收起标签的行为。只需要 CSS 时直接共享 CSS。按钮负责最小点击宽度、焦点及收起后的无障碍名称；容器负责排序与溢出策略。已有工具栏、菜单、tooltip 与命令系统继续负责外层交互。首版覆盖一个 Workbench 使用处与一个产品 attach 使用处，删除这两个接入点原有重复样式，避免全量重写控件。
- Workbench 依既有顺序解析选择、覆盖及高对比，沿同一外观发布源传递有效主题。独立文档通过现有 attach 握手消费当前代际的外观变量，继承主题和阅读底面，独立打开沿用平台配色。UI 包以语义变量和控件契约为输入，主题状态、品牌资产、用户设置及私有按钮纹理位置由宿主保有。首版不额外增加主题请求、自有消息总线或第三方任意页面加载。
- `@backyard/ui` 的源码入口和打包入口使用同一份实现与公开子路径。Workbench 开发时由 Vite 在**前端 worktree** 解析这些源码，框架无关 CSS 和可编译源码均纳入原监听。工作台生产构建复用同一个公开入口，独立插件的页面将依赖随制品组装。目录外的前端组件验收使用安装后的 UI 包和已有主题接口，不借用 Workbench 源目录。后续插件页可沿这个依赖边界渲染独立布局，宿主仍拥有其视图登记及授权。

### 3. 开发源码和运行制品使用各自的正常入口

| 消费者 | 依赖与导入 | 生效方式 |
| --- | --- | --- |
| Workbench 源码 dev／联调 | 包名经 Vite 或现有前端构建解析当前 UI 源码 | 原 HMR 或页面刷新，普通按钮改动不重启 Backend，也无需另打 UI 归档 |
| 仓库内 Python Gateway／Backend | `uv` editable 指向当前后端 checkout，通过 `backyard_plugin_sdk` 或 `backyard.*` 正常导入 | 启动或原 reload 入口重新导入。协议生成仍输出到 `sdk/python/src/backyard/` |
| 仓库内普通 Node 进程 | Bun workspace 链接到 `sdk/node` 包根，`exports` 指向 JS `dist` | 复用原 `sdk:node:build` 和显式 `sdk:node:watch`；加载模块的进程按其原生命周期重启 |
| 独立插件 dev／release | 包构建携带 SDK tarball／wheel 或正确打包的前端依赖，准备完整目录后加载 | 源码改动重新组装受影响制品，发布新开发版本并显式刷新视图或重启相应实例；release 归档同一目录 |

Bun 安装管理 workspace 链接。运行制品内的包解析必须可重定位。保持现有 SDK 安装目标、Python 生成位置和公开导入，避免增加 `sys.path`、动态别名和跨 worktree 搜索。源码测试调起完整插件时走最后一行，不借用主仓库 workspace 解析或 editable Python 环境。

```text
联调运行所用输入
├── 当前前端 checkout → Workbench 构建（包含当前 UI）→ 隔离静态资源目录
├── 当前后端 checkout → Python 进程（editable SDK）→ Gateway / Backend
└── 插件源码 + 已声明依赖 → 完整插件目录
    ├── 本地开发、源码集成 → 相应隔离 Home 安装并运行
    └── release → 原目录归档 → Launcher 冷启动／安装验收
```

制品准备入口记录构建输入和制品摘要。只覆盖包的实际打包源码、素材、依赖锁、构建配置、SDK 摘要及适用平台或 ABI。沿现有工具在组织制品时判断是否失效，Gateway 普通请求、静态资源响应和启动后的调用继续使用冻结清单及原校验。一轮用例复用不可变制品，不复用其它用例的可变 Home。仅更新业务源码时，已有依赖缓存可直接复用；依赖、SDK 或目标变化才重新准备相应部分。构建使用包目录，压缩仅属归档步骤。显式传入制品作发行验收时记录摘要、平台和来源；要求当前源码的测试只复用可核对为当前输入的制品，避免相同包版本掩盖旧代码。

现有预构建前端与插件注入接口复用各自的构建回执。源码模式核对对应 checkout 内容和制品来源；选择发行物或显式对照制品时按实际来源记录。单有版本文件、版本号或目录存在不足以证明当前源码已进入联调，检查失败在准备阶段交给原测试入口报告。

### 4. 测试按被验证的边界放置

- 单包内部行为留在 `plugins/<package>/tests/`，可从独立目录运行。公共 UI 测试归 `packages/ui/tests/`。涉及 Gateway、Workspace、Workbench、外部协议或真实发行物的场景沿用根 `tests/` 分层，包括真实安装、远端目标、生命周期及前后端联调。插件测试不能依赖主工程的 `conftest` 才能启动。
- 沿用统一测试环境准备入口。仅验证产品本身时，使用无默认插件的隔离源码测试 Home；涉及具体插件时明确声明包、目标、版本和所需状态。验证安装的用例走原安装入口，运行场景复用经验证准备好的完整目录。发行冷启动由真实 Launcher 和空 Home 证明。测试矩阵收集新包内位置，继续使用进程外超时和内存上限。
- 仓库内正式包测试的可变工作区及产物由原 runner 指定 `out/tests/plugins/<package>/<用例路径>/` 或 `out/tests/packages/ui/<用例路径>/`，镜像相对文件路径。根 `tests/` 的既有路径继续沿现规范。插件在仓库外运行自身测试时使用其测试工具管理的临时目录。仓库源码、安装快照和测试结果各自保留明确边界。

| 现有或代表性用例 | 迁移判定 |
| --- | --- |
| `src/workspace-services/terminal/server/terminalManager.test.js` | 验证终端服务内部行为，迁到 `plugins/developer-tools/tests/terminal/`，测试支持代码和固定素材按实际使用者一同归包。 |
| `tests/integration/gateway/test_terminal_plugin_lifecycle.py` | 断言产品的绑定、启停和精确实例路由，留在根 Gateway 集成套件。 |
| `tests/integration/clients/web/test_basic_chat_tool_loop.py` | 断言浏览器、Gateway、Backend 和工具调用协作，留在根 Web 集成套件。依赖的插件由该用例的 fixture 显式准备。 |
| 公共按钮的最小宽度、收起标签和键盘焦点 | 纯控件行为归 `packages/ui/tests/`；经过真实工作台的主题切换与资源操作留在根 Web 集成套件。 |

测试位置以其业务断言为准。启动插件属于依赖准备；现有用例为迁移服务实现目录而更改导入时，仍由原跨组件套件运行。

## Risks / Trade-offs

- attach 与插件协议发生偏移 → 同步迁移所有调用者，复用生成协议及准确的原路由；以运行中的终端和浏览器验证，覆盖独立直开与嵌入两种入口。
- 已安装版本同号异内容 → 继续沿用版本冻结及更新语义。开发使用现有带摘要的制品身份，发行按原版本流程发布；迁移不原地覆盖旧安装。
- 本地链接掩盖了缺少依赖或 SDK 内部引用 → 在宿主 checkout 之外构建和安装代表插件，从 Gateway 完成一次实际操作，并运行包自身测试。
- 构建或热更新变慢 → 复用原 Vite 和现有制品缓存；用冷构建、暖复用、仅按钮样式改动对照，计时到真实可交互 UI。原有普通交互预算依旧适用，源码扫描和制品哈希限定在测试或装配阶段。

## Migration Plan

先登记所有运行与构建消费者并冻结当前测试入口，再按包做纵向迁移。每次一起更新包入口、开发／发行装配、宿主静态读取、相关测试及最近的 `AGENTS.md`，在同一切片移除旧目录。独立完成 UI 接入和制品复验后核查四个包的目录边界。保持外部契约和原数据格式，源码切片可按提交回退，已安装版本沿原版本流程选择；无需迁移用户数据或保留旧源码路径。
