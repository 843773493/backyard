# 通用指令

BoxTeam 自有代码采用 [MIT 许可证](LICENSE)。随附的第三方代码和资源适用各自的许可证。

## 常用命令

### JS/TS — Bun

仓库内优先使用本地 `tools/bun.exe`，避免依赖全局 bun。

| 用途 | 命令 |
|------|------|
| 运行脚本 | `bun run <script.js>` |
| 添加依赖 | `bun add <package>` |
| 移除依赖 | `bun remove <package>` |
| 安装所有依赖 | `bun install` |
| 安装共享 React 依赖 | `bun install --cwd src/clients/web --frozen-lockfile` |
| 初始化固定 Code OSS 源码 | `git submodule update --init --recursive` |
| 安装 Workbench 依赖 | `bun install --cwd src/clients/workbench --frozen-lockfile` |
| 本地打包并安装当前 BoxTeam | `mask install release` |
| 安装用户级配置 | `bun run install:config` |
| 执行 package.json 脚本 | `bun run <script-name>` |
| 构建完整 Web Workbench | `bun run build:web` |
| 查看测试套件矩阵 | `bun run test:matrix -- --list` |
| 运行指定测试套件 | `bun run test:matrix -- --suite=contracts-python` |
| 按 Node/Bun 测试框架运行 Browser、Terminal 的 JS 单测 | `bun run test:matrix -- --suite=unit-workspace-services` |
| 验证 Browser 动态元素引用与点击（真实 Chromium） | `bun run test:matrix -- --suite=integration-browser-element-references` |
| 验证 Browser 表单检查点捕获与恢复（真实 Chromium） | `bun run test:matrix -- --suite=integration-browser-checkpoint-form-state` |
| 运行 Web E2E 业务流程目录（模型方式由场景配置决定） | `bun run test:matrix -- --suite=e2e-web` |
| 定向验证 Web 聊天与 Goal | `BOXTEAM_E2E_SECTION8_FOCUS=basic_chat,goal_owner bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |
| 显式运行 Web Section 8 全部场景（耗时数小时） | `BOXTEAM_E2E_SECTION8_FOCUS=default bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |
| 聚焦附件复制 Web 场景 | `BOXTEAM_E2E_SECTION8_FOCUS=copy_missing_attachment bun run test:matrix -- --suite=integration-web-conversation-lifecycle` |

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

在已选定提交的受管 release checkout 中执行 `mask install release`；它会检查当前平台的本地打包指纹，产物缺失或过期时先重新打包，再从本地 CLI 与 runtime tarball 安装，不从公共 npm registry 获取 BoxTeam 包。安装完成后运行 `boxteam start`；安装版 Launcher 会启动内置 Gateway，Gateway 再启动 Workspace 后端并托管打包后的 Web UI，不会启动 Vite dev server。

日常多 Agent 开发默认共享根 worktree，优先用 `bun run dev:root` 验证根源码，再按需同步到固定 dev，最后才选择实验 worktree。使用 `bun run worktree create dev <base-ref> --scopes=python,root` 创建后端集成树，`bun run worktree sync dev <完整切片的文件...>` 同步。`bun run dev`（等价于 `bun run workspace dev start`）从根启动 Vite、从 dev 启动 Gateway 和后端；`bun run dev:status` / `bun run dev:stop` 管理同一实例。指定其他后端时使用 `bun run dev --backend-root /absolute/backend-checkout`，状态和停止命令传相同选项；启动日志展示两侧源码与实际 Home。正式发布来源固定为 `out/worktrees/release/` 的明确提交或标签；package 与 release 安装入口会检查来源，从根做定向构建须显式加 `--development`。角色、配置复制、归档和 release 迁移基线见 [worktree 与发布迁移约定](docs/architecture/worktree-and-release-policy.md)。

## 产品诊断日志

在 `${BOXTEAM_HOME:-~/.boxteams}/config/gateway.jsonc` 中设置 `logging.runtime.level`（`debug/info/warning/error/critical`）与严格布尔值 `logging.runtime.pretty`，默认 `info`、`true`。Gateway 会向本机受管进程应用并核对设置；共享 Backend 只应用一次。“日志与诊断”展示各进程实际设置及日志入口，失败补偿未完成时明确报告恢复状态。Shell 原始输出、会话 Trace、LLM 请求和工具结果继续遵守原合同。

默认日志根为 `${BOXTEAM_HOME:-~/.boxteams}/state/logs/`；显式 `BOXTEAM_SERVICE_LOG_PATH` 仍控制 Launcher 日志去向。只有打开文件时检查 64 MiB 阈值并轮转，最多保留 `.1`—`.3`；运行中的文件没有大小硬上限，Gateway 交接不会轮转存活进程的活动日志。

以下是已实现的显式维护入口，是否使用须先核对真实来源和 release 支持基线；未验收开发 Home 中的旧结构不自动构成迁移需求，优先使用新的隔离 Home，不据此扩展兼容代码。

需要保留的受支持旧运行时配置（包括 Workspace `logger`、Gateway 生成器轮询字段及持久化配置版本）必须在服务停止后显式迁移。先运行 `uv run python -m configs.boxteam migrate-runtime-config --preview --migration-workspace /absolute/workspace`；可重复提供 `--migration-workspace` 检查多个明确工作区，再移除 `--preview` 执行迁移。有冲突时先核对预览，使用 `--level info --pretty true` 等参数明确选值。迁移同时处理配置文件、SQLite 来源与 active 快照，保存可恢复备份，不会顺便激活待生效业务配置；未结算候选须先由原 owner 处理。中断后重跑同一迁移，或用 `--restore` 恢复原件；回退旧软件前先恢复配置，后续已产生新配置事实时恢复 CAS 会拒绝覆盖。历史日志原地保留，运行期不双读旧字段。

## 工作区 API 的显式身份

页面常驻业务事件统一复用到入口 Gateway 的 `/api/gateway/realtime` WebSocket；各领域仍拥有自己的 SSE 格式、鉴权、心跳和恢复游标，不为每个会话或业务创建独立长连接。有限搜索／模型测试及 PTY、DAP、浏览器画面等专用协议保留各自传输。接入边界见[页面实时订阅](docs/architecture/runtime-distribution.md#页面实时订阅)。

直接调用 Workspace 后端时，使用 `/api/v1/workspaces/{workspace_id}/...`，例如 `/api/v1/workspaces/{workspace_id}/sessions`。这里的 `workspace_id` 是后端已挂载工作区的稳定 UUID。也可以在 `/api/v1/...` 请求中提供等价的 `X-BoxTeam-Workspace-Id` 请求头；同时提供路径和请求头时，两者必须一致。

旧的无工作区路径前缀、也无身份请求头的后端调用会被拒绝；后端不再用激活工作区或 `WORKSPACE_ROOT` 补齐身份。缺少或非法身份返回 400，两载体冲突返回 400，合法但未挂载的 UUID 返回 404。客户端应在调用前固定目标，不能靠切换激活态改变已指定的工作区。

浏览器经过 Gateway 的同源 `/api/v1/...` 调用继续由 Gateway 选路并显式注入后端 UUID。Gateway 注册表中的 target ID 用于控制面选路，不能替代直接后端请求的 UUID。Gateway 自有接口仍为 `/api/gateway/*`。当前接口合同以相应服务的 OpenAPI 为准。

## 测试分层

- `tests/unit/`：单模块或纯函数测试。
- `tests/contracts/`：HTTP、共享实时 WebSocket／SSE、生成类型和辅助服务公开协议契约。
- `tests/integration/`：生产组件之间的协作、协议与故障边界测试，可以使用真实依赖或明确的外部替身。
- `tests/e2e/`：用户主动说明的完整业务流程验收，用例注明入口、步骤和可观察结果；允许真实模型、上游录制重放或手工 SSE。

目录按验证目标归属，模型参数不改变分类。同一场景复用现有 fixture、transport 与驱动，不为真实／回放复制测试。运行产物注明实际模型模式、响应资产来源及被替换边界；实时录制仍调用真实模型，重放和手工 SSE 不证明真实 Provider 可用。缺少已选模式的前置条件时必须明确失败、跳过或报告 `UNMET_PREREQUISITE`，不得静默切换模式。现有归属不明确的测试暂留原位，不批量搬迁。
