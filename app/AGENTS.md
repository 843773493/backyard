# 目录用途

`app/` 是后端应用代码根目录，负责 FastAPI 应用、核心基础设施、领域协议、业务服务、Agent 运行时与 API 边界的组织。

当前推荐的目录语义如下：

- `app/core/`：不承担业务编排的基础能力，如事件总线、路径契约、环境加载、异常、会话存储原语和一次性存储迁移等。
- `app/domain/`：不依赖 I/O 的领域数据与规则；后台任务和邮箱的纯数据合同位于 `background_work.py`。
- `app/abstractions/`：应用内部协议与抽象接口，只放 `Protocol`、轻量类型约束和稳定边界定义。
- `app/services/`：业务服务实现，承载实际业务行为，但不负责应用启动装配。
  后台工具任务的执行、恢复和持久邮箱归 `services/orchestration/background_work/`，工作区持久任务编排归同层 `persistent_tasks/`。
- `app/runtime/`：运行时组装、依赖提供、Agent 运行上下文与编排入口。
- `app/agents/`：Agent 构建、工具、middleware 与相关运行增强逻辑。
- `app/api/`：HTTP 接口层，只处理请求、响应、鉴权和依赖注入，不放业务核心逻辑。
- `app/schemas/`：数据结构、DTO、事件模型和公共传输类型。
- `app/container.py`：按挂载工作区装配业务服务及基础设施。
- `app/main.py`：Workspace Backend 的 FastAPI 入口，挂载路由、中间件和进程生命周期。
- `app/backend_lifecycle.py`：协调工作区挂载、卸载及 Backend 全批排空和共享依赖关闭。
- `app/workspace_lifecycle.py`：持有单个工作区的启动、周期任务和依赖关闭。
- `app/gateway/`：独立 Gateway，其进程依赖由 `gateway/lifespan.py` 装配。

## 请求与错误

- Workspace 与 Gateway 分别沿 [main.py](main.py) 和 [gateway/main.py](gateway/main.py) 的 FastAPI 依赖、中间件及异常处理器接入。鉴权和请求身份用已有提供者，透传原 `request_id`，不要在业务层生成第二个追踪 ID。
- 已知领域错误在原边界映射，沿用 [公开错误与诊断](core/failures.py) 的脱敏和长度限制。例如 Workspace 的 `WorkspaceError` 由既有处理器输出，路由不重复捕获和拼装。保留 HTTP 状态与必要协议头，已开始发送的流按原流协议报告失败。
- 请求身份只关联一次请求。写入是否已接收、能否重试由领域按原操作身份判断，超时或调用方取消不能证明未提交。

## 可修改内容

- 可以新增、修改或删除 `app/` 下的业务代码、协议、运行时逻辑和 API 实现。
- 可以继续细化目录，但必须保持职责单一，避免再次出现“抽象大杂烩”或“服务目录过度臃肿”。
- 可以补充新的子目录说明文件，但新增子目录时也必须同步提供对应 `AGENTS.md`。

## 不可修改内容

- 不要把业务实现塞回 `app/core/` 或 `app/abstractions/`。
- 不要让工作区后端通过初始化路径工具创建默认工作区、用户级配置或 Gateway 全局状态。
- 不要让 `app/api/` 直接承载复杂业务规则或流程编排。
- 不要把 `app/services/` 再继续切成语义混乱的二级目录，例如 `services/core/` 这种容易和 `app/core/` 混淆的命名。

## 规范

- 优先使用中文命名说明与注释，专业术语除外。
- 遵守“快速失败、不要默默失败”的原则，出现问题应直接抛出明确错误。
- 跨层调用使用 owner 的公开操作。业务服务与后台任务的装配沿用[依赖注入分层](../AGENTS.md#测试与依赖注入分层)。
- 新增子目录前先明确职责，并补齐对应 `AGENTS.md`。
- 新增 `migrations/` 目录或改变数据形态时在 [UpdateRegistry](core/update_units.py) 登记升级单元，由 owner 提供迁移入口。可延后的升级作业和无需迁移的内置包清理走[按需维护](gateway/server/AGENTS.md#按需维护)，状态经统一状态面投影。不得另起维护循环、自行决定阻塞启动或在普通业务入口执行迁移。工作区日常裁剪走[周期维护](core/AGENTS.md#任务归属与周期维护)。
- 工作区活动和配置事件复用每小时后台裁剪任务，默认保留 30 天；配置状态仍引用最新候选事件时保留该事件起的连续窗口。SQLite DELETE 只释放逻辑记录供空闲页复用，不等于文件缩小；不得把 VACUUM 放进普通请求或周期事件裁剪。
