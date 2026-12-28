# 目录用途

`app/gateway/config/` 是 Gateway 配置加载与热重载的同名子包（facade + 按垂直链路拆分的模块），
由原单文件 `app/gateway/config.py` 物理下线后拆入，导入路径 `app.gateway.config` 保持不变。

```text
app/gateway/config/
├── __init__.py                 facade：组装 ReloadService，并维护原公开导入出口
├── values.py                   配置值对象与无副作用的值解析
├── loader.py                   沿显式父链解析、校验配置、生成 GatewayConfig
├── sources.py                  固定来源明细恢复及启动失败记录
├── connection_ids.py           connection_id 规范化与当前配置新连接登记
├── reload_lifecycle.py         ReloadLifecycleMixin：watcher、事件游标与 reload
├── source_edit.py              GatewaySourceEditMixin：来源正文、纯预检与原 pending 保存
└── reload_pending_restart.py   ReloadPendingRestartMixin：pending restart 与 health proof
```

配置读取链：`sources.py` 提供持久来源，`connection_ids.py` 规范化当前配置，`loader.py`
完成合并与校验，`values.py` 定义返回的配置值。热重载链：`__init__.py` 组装公开服务，
`reload_lifecycle.py` 在唯一 reload 锁内管理 watcher 和 reload 状态，`source_edit.py` 将文件 CAS
与来源提交绑定到同一 pending/claim 链，`reload_pending_restart.py` 管理重启提交与健康证明。
受支持的旧 `connection_id` 记录由启动维护转换，显式预检及恢复复用
`configs.backyard migrate-runtime-config`。普通 Gateway loader 校验当前配置；允许生成
ID 的调用可以为当前格式的新连接登记稳定 ID，配置来源编辑要求显式填写新连接 ID。
新增职责先归入对应的垂直模块；只有出现独立 owner 和调用边界时才继续下沉目录。

# 可修改内容

- 各垂直链路的实现模块与 facade 的再导出清单。
- 新增子目录时必须补充自己的 `AGENTS.md`。

# 不可修改内容

- 不得回退 `load_gateway_config` 的 schema 解析与校验逻辑（含 `schema_path` 兜底）。
- 不得改变 `load_gateway_config`、`GatewayConfig` 等对外配置契约。旧数据升级与回退归 [configs/maintenance/](../../../configs/maintenance)。
- 来源类别只描述归属，优先级来自实际父链，不恢复固定来源权威表。
- 不得引入 `__file__`/`parents` 向上推导仓库根的路径解析；路径一律基于显式传入的
  绝对路径或 `get_user_config_root()` 等既有解析器。

# 规范

- v6 仅接受节点信封；源文档编辑沿原 writer，active／pending 固定当时定义，实际磁盘 CAS 单独核验。不在普通 loader 迁移旧格式或按缺文件回退。
- 安装升级由 `lifespan` 在启动前识别。只用 active 冻结图和当前发行文件组装，沿原重启意图与健康证明发布。有效值不变时只刷新来源。用户待重启候选与磁盘变化独立核对，不能在首次监听时顺带发布。
- 新增模块必须保持每文件 ≤800 行。
- 失败直接抛出明确错误，不得静默降级；不得返回虚假默认值。
- watcher 的单次 reload 失败须保留原失败状态并记录异常，继续观察后续文件修复；显式 reload 仍抛错，取消继续向上传播，不增加第二套重试链。
- 配置事件沿既有 30 天窗口每小时在 worker 中裁剪；任务由 reload service 的 start/stop 持有，关闭须等待正在执行的 SQLite 清理结算。清理只删除 outbox 和级联的投递记录，不修改 active/pending 配置，不在请求路径执行 VACUUM；过期游标沿原 CursorGone 契约重新同步。
- 失败事实与完整异常诊断复用 `app/core/failures.py`，不另存原生异常正文。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

