# Backyard

Backyard 自有代码采用 [MIT 许可证](LICENSE)。随附的第三方代码和资源适用各自的许可证。

## 常用命令

### JS/TS — Bun

Windows 可使用仓库中的 `tools/bun.exe` 执行下列 Bun 命令。

| 用途 | 命令 |
|------|------|
| 运行脚本 | `bun run <script.js>` |
| 添加依赖 | `bun add <package>` |
| 移除依赖 | `bun remove <package>` |
| 安装所有依赖 | `bun install` |
| 安装共享 React 依赖 | `bun install --cwd src/clients/web --frozen-lockfile` |
| 初始化固定 Code OSS 源码 | `git submodule update --init --recursive` |
| 安装 Workbench 依赖 | `bun install --cwd src/clients/workbench --frozen-lockfile` |
| 本地打包并安装当前 Backyard | `mask install release` |
| 安装用户级配置 | `bun run install:config` |
| 执行 package.json 脚本 | `bun run <script-name>` |
| 构建完整 Web Workbench | `bun run build:web` |
| 查看测试套件矩阵 | `bun run test:matrix -- --list` |
| 运行指定测试套件 | `bun run test:matrix -- --suite=contracts-python` |
| 按 Node/Bun 测试框架运行 Browser、Terminal 的 JS 单测 | `bun run test:matrix -- --suite=unit-workspace-services` |
| 验证 Browser 动态元素引用与点击（真实 Chromium） | `bun run test:matrix -- --suite=integration-browser-element-references` |
| 验证 Browser 表单检查点捕获与恢复（真实 Chromium） | `bun run test:matrix -- --suite=integration-browser-checkpoint-form-state` |
| 运行 Web E2E 业务流程目录（模型方式由场景配置决定） | `bun run test:matrix -- --suite=e2e-web` |
| 定向验证 Web 聊天与 Goal | `BACKYARD_E2E_SECTION8_FOCUS=basic_chat,goal_owner bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |
| 运行 Web Section 8 默认场景组（耗时数小时） | `BACKYARD_E2E_SECTION8_FOCUS=default bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |
| 聚焦附件复制 Web 场景 | `BACKYARD_E2E_SECTION8_FOCUS=copy_missing_attachment bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |

Section 8 日常验证按改动影响选择场景，完整覆盖可以由各组正式通过记录共同证明；须核对源码、构建产物及最终审计，不能把中断运行中已执行的步骤算作通过。失败先检查原始日志，仅在相关修复或环境变化后补验受影响组，不自动从头重跑。当前 pytest 集成测试受仓库级独占闸门约束，多开进程不会获得并行加速。

### Python — uv

| 用途 | 命令 |
|------|------|
| 运行脚本 | `uv run python <script.py>` |
| 添加依赖 | `uv add <package>` |
| 移除依赖 | `uv remove <package>` |
| 同步依赖（首次/拉取后） | `uv sync` |
| 运行单元测试 | `bun run test:matrix -- --suite=unit-python` |
| 运行 lint | `uv run ruff check .` |

> Web 与 Electron 复用 `src/clients/workbench/` 的完整 Code OSS 工作台及 `src/clients/web/` 的 React 会话产品。首次运行先初始化固定 Git 子模块，再分别安装根目录、Web 与 Workbench 的依赖。`bun run dev` 通过统一启动器在配置的前端端口运行 Workbench Vite；`bun run build:web` 和发行包均构建同一静态入口。React Native 及移动 parity 仍为独立的 TODO 运行面。

在已选定提交的受管 release checkout 中执行 `mask install release`；它会检查当前平台的本地打包指纹，产物缺失或过期时先重新打包，再从本地 CLI 与 runtime tarball 安装，不从公共 npm registry 获取 Backyard 包。安装完成后运行 `bkyd start`；安装版 Launcher 会启动内置 Gateway，Gateway 再启动 Workspace 后端并托管打包后的 Web UI，不会启动 Vite dev server。

日常开发优先用 `bun run dev:root` 验证根源码。`bun run dev` 启动根 Workbench 前端和固定 dev 后端。完整启停命令、Home、源码选择及发布基线见 [worktree 与发布迁移约定](docs/architecture/worktree-and-release-policy.md)。

## 产品诊断日志

在 `${BACKYARD_HOME:-~/.backyard}/config/gateway.jsonc` 的 `settings.gateway.logging.runtime` 中设置 `level`（`debug/info/warning/error/critical`）和布尔值 `pretty`，默认 `info`、`true`。Gateway 会向本机受管进程应用并核对设置；共享 Backend 只应用一次。“日志与诊断”展示各进程实际设置及日志入口，失败补偿未完成时明确报告恢复状态。Shell 原始输出、会话 Trace、LLM 请求和工具结果继续遵守原合同。

默认日志根为 `${BACKYARD_HOME:-~/.backyard}/state/logs/`；显式 `BACKYARD_SERVICE_LOG_PATH` 仍控制 Launcher 日志去向。只有打开文件时检查 64 MiB 阈值并轮转，最多保留 `.1`—`.3`；运行中的文件没有大小硬上限，Gateway 交接不会轮转存活进程的活动日志。

正常初始化会自动升级受支持且无需取舍的旧运行时配置，历史日志原地保留。核对来源、处理冲突或恢复原件时，见[启动升级与显式维护](docs/architecture/worktree-and-release-policy.md#启动升级与显式维护)。

## 工作区 API 的显式身份

页面常驻业务事件复用入口 Gateway 的 `/api/gateway/realtime` WebSocket，内部 HTTP 事件源使用 NDJSON。接入边界及专用传输见[页面实时订阅](docs/architecture/runtime-distribution.md#页面实时订阅)。

直接调用 Workspace 后端时，使用 `/api/v1/workspaces/{workspace_id}/...`，例如 `/api/v1/workspaces/{workspace_id}/sessions`。这里的 `workspace_id` 是后端已挂载工作区的稳定 UUID。也可以在 `/api/v1/...` 请求中提供等价的 `X-Backyard-Workspace-Id` 请求头；同时提供路径和请求头时，两者必须一致。

旧的无工作区路径前缀、也无身份请求头的后端调用会被拒绝；后端不再用激活工作区或 `WORKSPACE_ROOT` 补齐身份。缺少或非法身份返回 400，两载体冲突返回 400，合法但未挂载的 UUID 返回 404。客户端应在调用前固定目标，不能靠切换激活态改变已指定的工作区。

浏览器通过同源 `/api/v1/...` 携带目标身份和用户显式选择的连接，由 Gateway 选路并给后端传递工作区 UUID。Gateway 自有接口位于 `/api/gateway/*`。连接与业务身份的区别见[跨端路由与资源归属](docs/architecture/cross-end-routing.md)。

## 测试分层

测试目录、fixture 与模型模式见[测试目录规范](tests/AGENTS.md)。运行前查阅[测试与验证约定](docs/architecture/testing-and-verification.md)，包括进程外保护、工作区隔离和产物路径。
