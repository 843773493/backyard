## 1. 冻结调用入口与迁移边界

- [x] 1.1 盘点 `resources/plugins/` 和 `src/workspace-services/` 的运行入口、跨目录导入、attach 资产、构建清单、发布 manifest、fixture、测试矩阵、静态守卫和目录文档。记录迁移前可复用的定向验收和构建证据，协调同期 fixture 与打包改动。
  - 基线 `43f6d21e1`：主题装配与 SDK watch 测试 2/2 通过，原始输出在 `out/tests/temp/2026/12/03/converge-plugin-source-layout/artifacts/baseline-bun-pack-sdk.log`。共享 fixture 与安装／Web 用例继续留在原路径，迁移只更新源码引用和构建输入；发行归档路径保持原 Launcher 合同。
- [x] 1.2 建立 `plugins/`、`packages/ui/` 和客户端 attach 的目录说明，更新相关根级职责及包内测试产物规则。现有根 `tests/` 用例继续使用原产物布局，新包内用例经原 runner 使用镜像路径和进程外保护。

## 2. 按发行包迁移源码和构建入口

- [x] 2.1 纵向迁移 `developer-tools` 的清单、Node 锁与三个服务的运行实现。把产品发布的 attach 页面与外观适配归客户端，收敛两侧共享的协议适配；一并更新 Gateway 路由取源、生成协议消费者、发行静态资源、导入和源码相关守卫。核对宿主资源与安装制品间无重复交付的 attach 页面。
- [x] 2.2 迁移 `mcp-stdio`、`gateway-channels` 和 `alpine-lake` 的源码、锁和资源，分别验证现有构建以及包内容。四个包均能通过包内说明定位独立构建和测试入口，主仓库编排复用同一装配。保留开发与发行制品的现有安装、版本和归档流程，迁齐调用方后删除旧源码入口和清单分支。
  - `24-isolated-assembly.log` 记录仅挂载导出源码与声明工具的 Linux 容器验收。四个完整目录含各自许可证，包内测试与目标 Node 加载 TypeScript 编译入口均通过。
- [x] 2.3 统一插件目录的构建输入、缓存失效和证据输出，保持 Node workspace、Python editable、生成协议及独立包安装的原入口。给源码联调的预构建前端与插件注入路径加上来源核验，沿已有构建回执记录来源；发行验收记录指定发行物摘要。比较同版本变源码与无变化的准备，核对实际采用的源码结果和未变依赖的复用。
  - `24-isolated-assembly.log` 的同版本源码变化触发重新装配，未变原生依赖继续复用，前后 node-pty 文件摘要相同。 `31-prepared-sources-final.log` 记录原开发工具与通道制品回执通过、篡改后明确拒绝。 `39-workbench-receipt-final.log` 记录干净源码接受同源制品，生成 TypeScript 编译缓存不改变结果，单独修改公共按钮 CSS 使回执失效。

## 3. 接入公共 UI 和既有主题发布

- [x] 3.1 从现有图标文本按钮收敛出 `@backyard/ui` 的独立入口和样式。迁移一个 Workbench 使用处和一个产品 attach 使用处，保留现有命令、提示、菜单、焦点和容器溢出策略。复用已生效主题及独立入口默认配色，删掉被取代的局部样式。
- [x] 3.2 接入 Workbench dev 与生产构建，核对 Vite 在前后端不同 checkout 时解析前端源码、普通按钮改动经已有热更新或刷新生效。用独立文档导入同一 UI 包，核对主题更新和窄宽呈现，无主仓库导入。正常 IDE 操作通过真实后端活动继续进行。
  - 隔离前端源码的 Vite 页经真实 Gateway 创建会话，五轮修改和恢复按钮样式均自动刷新并使实际 Thread 按钮使用相应样式；原会话编辑器随刷新恢复。独立文档从实际 `@backyard/ui` tarball 安装，验证亮暗主题、窄宽、焦点和键盘。见 `54-hmr-stage-timings.log` 的 `development-hmr.json`、`33-standalone-ui-packed.log` 和生产构建 `37-workbench-final-receipt-build.log`。

## 4. 迁移测试与端到端验收

- [x] 4.1 按断言迁移纯包内用例及固定素材，先核对设计中的终端内部、插件生命周期和聊天工具链示例。根安装、联邦、生命周期和前后端联调用例沿用原测试层，由统一 fixture 准备确切制品和隔离 Home。迁移套件选择器、辅助脚本及证据路径，去掉为旧目录、旧制品路径和隐式默认绑定保留的旁路。
- [x] 4.2 在仓库外用同一装配入口准备现有 JavaScript 与 Python 插件，运行包内测试，并以一个临时 TypeScript 入口核对编译后的 Node 清单入口。用真实 Gateway 验证已准备制品的安装和服务调用，通过发行维护流程归档完整目录，从隔离 Home 用实际 Launcher 做冷启动。继续保持既有平台验收门槛和制品来源证据。
  - 独立装配、包内测试和 TypeScript 入口见 `24-isolated-assembly.log`。Linux 隔离 Home 的真实 Launcher 断网安装、重定位、文件传输、Browser 建立和 Backend 重启恢复通过，见 `20-linux-launcher-offline.log`、`13-linux-component-sha256.log`。发行物早于静态 WebSocket 拒绝和许可证装配位置的后续调整。Windows 本轮验证打包接线，原生发行验收入口继续保留。
- [x] 4.3 复用现有 Web 集成场景，经过真实浏览器、Gateway 和目标 Workspace 验证会话或资源操作。覆盖终端／浏览器附着页面的内嵌与独立入口、会话保持、主题切换、宽窄与键盘可操作。素材或按钮变更验证实际显示，再检查后端数据链路；完成受影响前端类型检查和生产构建。
  - `64-isolated-management-attachment-state.log` 与 `65-management-open.json` 记录真实 Chromium、Gateway 和 Workspace 的 `management-open` 通过。两种资源均验证内嵌与独立入口的亮暗主题、刷新后重新附着与主题投影；真实 PTY 在重载后仍接受输入，Browser 完成创建、解除附着和删除。
  - 真实 Chromium 的组合热更新通过。会话在五轮按钮样式更新和恢复中保持可用，随后完成 React 导航模块、共享 HTTP 模块和 NLS 补译更新。浏览器请求了新清单与语言资源，原语言选择器显示新文案，实际 Markdown Webview 显示中文提示。原件见 `out/tests/integration/clients/web/quick_access/test_development_hmr/runs/run-cddc8ed5338a/nodes/node-4e9d88f3118e/artifacts/development-hmr.json`。独立入口的窄宽与键盘见 `33-standalone-ui-packed.log`，类型检查与生产构建见 `26-workbench-final-typecheck.log` 和 `37-workbench-final-receipt-build.log`。
  - `unload-restart` 通过。真实 Chromium、Gateway、Workspace 和显式模型回放验证了真实 PTY、Browser 附着、Backend PID 更换后恢复、跨 Thread 关联与解除、版本冲突后的状态重读，以及源会话删除后保留资源仍可操作。删除期间的预期 409 以精确 Gateway、工作区、会话和已完成的目录操作回执关联。原件见 `out/tests/integration/clients/web/test_persistent_resource_lifecycle/runs/run-45d87a83f58f/nodes/node-d2747e4724c4/artifacts/` 下的 `before-unload.json`、`backend-restart.json` 和 `after-unload.json`。
- [x] 4.4 记录首次构建、暖复用和仅按钮样式修改三个阶段的样本、输入规模、耗时及适用请求 ID。真实交互按既有预算计时到可操作或完整响应，保留 p95、最大值和未验证范围。核查旧路径仅存于归档与历史，检查重复源码、双路径接入及无关迁移，保留原始证据。
  - Linux 独立容器以约 1.18 MB 开发工具源码形成约 91.34 MB 运行目录，首次装配 22.709 s，5 次暖复用 p95／最大 2.814 s，业务源码修改后重新装配 2.664 s，原生依赖摘要相同。见 `24-isolated-assembly.log`。
  - Workbench 首次生产构建 64.15 s，78 个扩展，制品约 318.30 MB；5 次同源制品核验 p95／最大 1.85 s。见 `37-workbench-final-receipt-build.log` 与 `39-workbench-receipt-final.log`。
  - 中文真实工作台 32 个会话、128 个文件。20 次暖导航组合 p95／最大 206／214 ms，三条 API p95 最高 112 ms；普通文件和会话各打开 6 次，最慢分别为 510／753 ms，均通过原预算。请求 ID 和全部样本见 `50-interactive-latency.json`，本轮未复验英文和原生 Electron。
  - 仅修改 1,249 字节按钮 CSS 后到会话中实际按钮生效，首轮五次 5.56–6.13 s，p95／最大 6.13 s。组合热更新复验为 5.42–7.54 s，p95／最大 7.54 s。两个开发样本均包含 Vite 整页重载及会话视图恢复。真实初始化的 Gateway 健康、工作区列表和目标 Workspace 请求 ID 分别见 `54-button-css-and-development.json` 与上述 `development-hmr.json`。
  - Git 跟踪的旧源码目录为空。有效脚本、测试和主规范已迁齐；保留迁移背景和历史记录中对旧位置的描述，以及现有发行物内部归档地址。
