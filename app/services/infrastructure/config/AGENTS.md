# 目录用途

`app/services/infrastructure/config/` 存放配置基础设施的聚焦组件，包括不可变快照、文件变化监听、状态模型、Workspace pending candidate 的待重启契约链路、配置事件消费者游标族、LLM provider/模型解析、Workspace 会话默认值持久化和配置重载状态聚合。

## 职责树

按配置从来源到应用的流程查找文件；`migrations/` 子目录的表结构和迁移由自己的 `AGENTS.md` 说明。

```text
app/services/infrastructure/config/
├── 来源与快照
│   ├── source_uri.py       配置文件与内置来源的 URI 构造
│   ├── source_owner.py     Workspace 配置来源与扇出记录
│   ├── source_document.py  JSONC 来源脱敏往返与最终叶值来源投影
│   ├── instruction_inputs.py 提示词文件句柄、稳定读取与 readiness
│   ├── watcher.py          配置文件变化监听
│   ├── snapshot.py         不可变配置快照与重载结果
│   └── store.py            快照读取、构建与发布
├── 配置语义
│   ├── derived_tasks.py    派生任务路径、可同步字段及模型选择依赖
│   ├── contracts.py        跨协作者共享的配置契约
│   ├── policy.py           配置路径策略与清单校验
│   ├── state.py            状态记录、迁移、路径差异和密钥引用
│   └── llm_resolution.py   生效配置到 Provider/模型的解析结果
├── 候选应用与重载
│   ├── apply_settlement.py 配置 apply claim 身份、续租与三态提交结算
│   ├── pending_restart.py  待重启候选的启动证明、重试和提交
│   ├── recovery.py         两个状态库共用的过期执行权与停机事务恢复规则
│   ├── reload_status.py    快照状态与 active/pending 记录聚合
│   └── shadow_scope.py     影子配置代次及应用生命周期
├── 事件消费
│   └── event_cursor.py     配置事件消费者游标协作
├── 工作区会话默认值
│   └── session_defaults.py 会话默认 Agent 和 Provider 的持久化
├── 影子生命周期适配
│   └── shadow_adapter.py   将影子配置生命周期接入宿主
└── migrations/                    Source owner 表结构与旧列迁移
```

# 可修改内容

- 配置快照、fingerprint 与来源元数据。
- 配置文件目录监听和变化筛选。
- Workspace pending candidate 的启动契约、重启失败记录、重试、健康证明与提升/丢弃。
- 配置事件的游标重放、消费者独立认领、投递确认与游标保留窗口校验。
- 从生效配置解析 LLM provider（含 api_key 环境变量展开）与默认模型。
- 读写 `${workspace_root}/.bkyd/settings/session_defaults.json` 的会话默认 Agent/provider。
- 把状态库的 active/pending 记录叠加到快照重载状态之上。

# 不可修改内容

- 不在本目录实现 Agent、MCP 或 Gateway 的业务编排。
- 不直接修改运行中的应用组件。
- 不在本目录反向持有 `ConfigService` 或通过 `self._service.xxx` 回调宿主。
- 读取 pending/active 配置状态必须直接走状态库，不得经由 `PendingRestartCoordinator`，避免 `ReloadStatus` 与 `Pending` 协作者形成环形回调。

# 规范

- Agent 派生任务统一使用 `derived_tasks.py` 的定义及配置服务的模型方案解析。任务字段沿配置父链继承，缺省方案使用该 Agent 的工作区有效默认。预览读取候选快照，不回填继承值。触发、输入组装和结果采用留在各业务。
- 监听器只报告变化，候选配置的校验与提交由调用方负责。
- 配置加载失败必须向上抛出，不能吞掉异常或伪造成功状态。
- 公开失败状态、事件与应用记录复用 `app/core/failures.py` 的阶段、类别及脱敏原因；诊断沿同一 SDK 原语限量格式化，不把原始输入、凭据或 raw exc_info 复制到日志。
- 待重启协作者的状态库和配置域必须通过构造参数显式注入，回读状态只允许通过注入的 reload status provider。
- 事件游标协作者只做逐字转发，after/limit/consumer_id 语义与越界异常必须由状态库承担，不得在本目录改写分页或吞掉 CursorGone。
- LLM 解析协作者只接收当前不可变 `ConfigGraph`、默认 Agent id 和 schema 的叶子提供者，不得注入整个 `ConfigService` 或快照存储。Provider／Model 目录只用 `config_ref` 选择节点，选项沿该节点唯一父链解析，不恢复 defaults／overrides 二次合并；inspection 及实际调用共用解析结果。命名密钥由异步执行边界经所属 Gateway 批量解析，再在构建作用域显式绑定；同步列表查询不联网、不解密，快照只保存引用。驻留模型的代身份包含所需密钥修订号，后续 Turn 不复用旧密钥实例。
- 会话默认值协作者复用宿主传入的 `workspace_root`，不得另造 `.bkyd` 根路径拼接，也不得自行向上推导工作区根目录。
- 会话默认值文件必须校验可解析、是对象且 schema 版本匹配；损坏或过期文件直接报错，不得静默回落默认值。
- 重载状态协作者只接收快照状态的叶子提供者（无参、返回不可变 `ConfigReloadStatus`），不得注入 `ConfigSnapshotStore`，以免把候选快照构建反向拖入本目录。
- 重载状态聚合不得抹掉快照基底的 `healthy`/`reason`/`last_error`，叠加 active/pending 只能补充字段。
- `migrations/` 保存 source owner 的结构和旧列迁移；连接、条件判断、事务协调留在 Python。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
