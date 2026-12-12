## 目标

在不新增第二本版本账、不改变各数据 owner 归属的前提下，把“何时升级、谁来跑、跑到哪、失败了怎么办、用户在哪看”收敛成一套：

```text
owner 声明 UpdateUnit ──► UpdateCoordinator 调度 ──► 既有迁移原语执行
        │                        │                         │
        │ 层级/成本/依赖          │ 启动/Tier1 阻塞          │ SQLiteStateDatabase
        │ 可中断/预算             │ Tier2/3 后台静默         │ config journal
        ▼                        ▼ 暂停/续跑/重试            ▼
   update registry          status projection ──► 状态 API ──► 升级/维护面板
```

> **落地说明（与已交付内容对齐）**：注册表在本变更里只做**声明与状态投影**，`UpdateUnit` 不携带执行句柄；
> 下文示例中的 `run`／`current`／`budget` 字段是“出现可延后载体时”的目标形态。经「Tier 2/3 载体普查」核对，
> 仓库当前不存在可延后到进程内后台执行的数据形态迁移，因此 Tier 2/3 的执行语义只落在唯一真实后台作业
> （内置包清理）与 `MaintenanceCoordinator` 上；已实现的调度器语义见「调度器语义（已实现部分）」。

## 分层与触发

| 层级 | 内容 | 触发 | 阻塞启动 | 预算 |
|---|---|---|---|---|
| Tier 0 | 制品/绑定解析（内置插件跟随、配置继承） | 启动、热重载 | 否（毫秒级） | 无 |
| Tier 1 | 小库 schema、单事务秒级变更 | 启动 | 是（保持现状） | 单事务 |
| Tier 2 | 大库 schema、回填、目录布局 | 后台静默 | **否** | 每轮时间预算（默认 20s）+ 全局并发 1 |
| Tier 3 | 长会话/附件/blob/trace 内容迁移 | 后台静默 | 否 | 每轮预算 + 可暂停 | 

Tier 2/3 的“静默”指不弹确认框、不需要用户点开始；面板与日志可见，用户可暂停/重试。用户已明确允许占用 IO/CPU，因此不引入“仅空闲执行”的强限制；调度器仍按预算让出事件循环与数据库锁，避免一次升级占满。

## 升级单元声明

每个 owner 在装配点登记（代码内常量，不新增持久配置）：

```python
UpdateUnit(
    owner_id="session_catalog",          # 与原账本 owner 同名
    tier=2,
    resource="workspace",                 # gateway / workspace / session
    current=lambda: preview(...),         # 复用既有 preview_upgrade / journal 读取
    target=SCHEMA_VERSION,
    run=lambda budget: migrate(...),      # 只调用既有迁移入口
    resumable=True,
    depends_on=("gateway_state",),
    estimate=lambda: (bytes, rows),
)
```

约束：

- `run` 必须是既有迁移入口的薄包装，不得在调度器里重写迁移逻辑；不得产生第二套 schema 或账本。
- 注册表在装配时构建；新增 `migrations/` 目录却没有登记时由守卫测试失败，防止再次各写各的。
- 业务 owner 不注册后台任务、不自行决定阻塞与否；只有 Tier 1 可声明 `blocking=True`。

## 调度语义（目标形态：存在可延后载体时）

1. **启动**：先执行所有 Tier 1（必需），随后把 Tier 2/3 入队；工作区后端“可服务”判定不等待 Tier 2/3。
2. **依赖**：按 `depends_on` 拓扑排序投影；未结清的上游单元让下游保持 `pending` 并由 `blocked_by` 指名，不报错、不抢占（注册表已实现：缺失依赖与成环在登记时拒绝）。
3. **并发与预算**：全局并发 1（可配置）；每轮记录耗时并让出。跨工作区轮转不实现：每个工作区已有独立 Gateway 进程与协调器，进程间轮转没有收益。
4. **暂停**：只在事务/批次边界生效；暂停后资源保持可用（迁移未完成的那一域维持 `pending`）。
4b. **依赖阻塞不改变本单位状态**：`blocked_by` 只表达顺序事实；依赖失败/待办不会被改写成本单位版本未知，面板并列展示。
5. **单飞**：同一 `owner_id` 通过原 owner 锁/claim 保证唯一执行者；多进程或重复启动只会等待或跳过。
6. **失败**：保留原件与阶段，单元进入 `failed` 并暴露续跑入口；不自动回滚、不静默重试、不掩盖原异常。
7. **重启恢复**：调度器不持久化队列；重启后由 `current()` 重新发现待办，幂等续跑。

## Tier 2/3 载体普查（结论：暂不新增后台迁移执行路径）

设计初稿假设“大库 schema／内容迁移可以延后到进程内后台执行”。按仓库现状逐项核对后，
**当前不存在“可延后 + 可进程内后台执行”的数据形态迁移载体**：

| 迁移 | 现状 | 能否延后到后台 |
|---|---|---|
| 配置／JSONC + 会话布局（`configs/maintenance/startup.py`） | 只由 `configs/cli.py` 启动预检调用，阻塞执行 | 否：`app/core/config_migration_guard.py` 以它作为 fail-closed 修复指引，布局迁移必须先于服务启动 |
| 会话历史内容迁移（`configs/maintenance/session_history.py`） | 唯一内容级作业，但被 `startup.py` 阻塞调用，且 AGENTS 要求布局迁移在服务前完成 | 否：同上，属于启动前置条件 |
| 各状态库 schema（`SQLiteStateDatabase.preview_upgrade` / `migrate`） | 打开前单事务秒级升级 | 否：本身即 Tier 1 |
| 附件 blob catalog | 无内容迁移，仅目录结构校验 | 不适用：纯 Tier 1 |
| pending 队列 v5 旧格式（`app/services/orchestration/execution_queue.py`） | 逐 Thread 原子迁移，原件变化即中止 | 否：要求离线 + 停写备份，不能在业务进程内静默跑 |
| 会话 trace / rollout context | “打开即升级、按会话惰性”（`migrations/v1_jsonl_to_v3_sqlite.py`、`rollout_maintenance_owner.py`） | 不需要：打开该会话时即完成，无需全局后台扫描 |

结论与代价：

- **不新增 `UpdateUnit.run` 与后台执行路径**。没有真实载体时它只能是死代码，违反仓库“机制必须对应真实需求”的约束。
- Tier 2/3 的执行语义落在现在**唯一真实的后台维护作业**（内置插件包清理）与协调器上：预算回合、暂停边界、重启幂等重发现、失败保留原件并等待显式重试。
- 将来若某 owner 出现可延后单元（例如超大会话库批量回填），按本设计登记 `tier`＋执行入口，复用同一协调器语义即可，不需要改状态面与面板。
- 因此本变更交付的是：**统一状态面 + 依赖声明化 + 进程内唯一调度器（已用于 retention）**；“大数据量内容迁移正在后台静默执行”这一条在当前仓库无适用对象，需如实告知，不能当作已完成能力对外表述。

## 调度器语义（已实现部分）

- 进程内唯一循环、同一时刻只运行一个任务；暂停只阻止新的回合，运行中的任务跑到安全边界。
- 失败记录有界原因并停止该任务，不自动重试；只有显式 `retry` 清除错误并重新排队。
- 不持久化队列或完成状态，重启后由 owner 重新注册并按既有账本重新发现。
- 首个真实任务：内置插件清理（原 owner 的自动清理循环下线，`run_once` 由调度器驱动）。
- 不执行注册表单元：`UpdateUnit` 只声明与投影状态，不携带执行句柄（与上面的载体普查一致）。

## 会话级（per-session）存储的聚合边界

`session_control_*`、`rollout_context/*`、`session_trace` 的迁移目录都是**每个会话一个库**，
按工作区聚合需要遍历全部会话目录，代价随会话数增长，不适合放进每次状态读取：

- 全局 `maintenance/status` 只报告工作区级单元，不做会话扫描；
- 会话级版本状态在会话详情/诊断入口按需读取（后续单元接入时再定义），并复用该会话既有的
  catalog locator 与生命周期闸门，禁止按目录名推断；
- 如果需要“全局待升级会话数”，作为显式维护动作提供（用户主动触发，结果只作诊断，不进入普通暖读）。

这条边界不需要额外机制来维持正确性：`session_trace` 与 rollout context 都是**打开该会话即升级**，
未打开的会话保持原样且可读，因此“没扫到”不等于“漏升级”。

`configs` 下的 home 级共享库（如 `workspace-source.sqlite`）跨工作区共享，不属于任何单个工作区单元；
如需在状态面呈现，应登记为 `resource="gateway"` 的 home 级单元，而不是复制到每个工作区。

## 状态投影与面板

- Gateway 只读接口 `GET /api/gateway/maintenance/status`：返回 `{units: [...], paused}`，每个单元为
  `{owner_id, tier, resource, workspace_id, current, target, state, error, blocked_by}`；数据来自各 owner
  的只读预检与内存调度状态，**不新增持久表**。字段集合由共享 DTO 固定（`extra="forbid"`），客户端
  类型与之逐字段对齐，真实进程集成用例断言该投影形状。
- `state` 取值 `current|pending|running|paused|error|unavailable`；工作区不可达投影为 `unavailable`
  单元而不是丢弃，`blocked_by` 只表达依赖顺序，不改变本单位状态。
- Workspace 后端提供内部只读端点供 Gateway 汇总（工作区自己拥有其数据库），沿用既有内部鉴权。
- Workbench：设置页新增“升级/维护”面板，合并现有“清理旧内置插件版本”入口；展示待办、进度、暂停/继续/重试按钮与失败原因；后台执行时只在状态徽标上提示，不弹窗打断。

## 与原机制的收敛

- `app/core/config_migration_guard.py` 的“配置未结清禁止开库”改为 `depends_on` 边，保留 fail-closed 语义与既有报错文本。
- `BundledPackageRetention`、rollout maintenance、终端 v3 JSON 导入等改为注册 `UpdateUnit` 或保持为既有独立维护动作（无数据迁移的维护不强行纳入）。
- 不删除既有 CLI；后续把它们的执行体收敛为同一 `run(budget)`，入口文案与恢复语义统一（分阶段，避免一次改动 20 个 owner）。

## 验收

- 启动：含 30 个工作区、上千会话、若干超长会话的隔离数据集，记录启动耗时分布；Tier 2/3 待办不进入启动关键路径。
- 后台：验证预算轮转、暂停/继续、进程重启后续跑、同一 owner 单飞。
- 失败：注入迁移失败，验证原件保留、面板错误、续跑成功。
- 面板：真实 Workbench 设置页可操作，明暗主题/窄容器/键盘可达；按 `check:theme-contrast` 验证。
- 不做：不引入新持久账本、不做“旧格式双读兼容”、不为单个 owner 定制旁路。
