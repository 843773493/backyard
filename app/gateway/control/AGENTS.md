# 目录用途

存放 Gateway 全局控制面扩展，负责工作区导航组织、全局控制面配置和可重建目录镜像。

## 子包索引

- [gateway_state/](gateway_state/AGENTS.md) 提供 Gateway 全局状态库的连接、配置快照、应用与重启事务，以及有序 SQLite 迁移。
- `user_data.py` 由消费端按原登记核对导入和编辑回执。自有文件走固定资源读写，个人记忆仍由原库判定导入资格和提交。
- [provider_usage/](provider_usage/AGENTS.md) 按来源修订接收工作区日汇总，负责历史账单、同步水位与关闭证明。
- `gateway_registry/`：Gateway 全局 workspace registry 与 registry apply journal 垂直链路（`GatewayRegistryMixin`）。
- `gateway_config_source/`：Gateway config source layer、source journal 与 generation 水位垂直链路（`GatewayConfigSourceMixin`）。
- `gateway_config_events/`：Gateway 全局 config event outbox 与 consumer/relay 投递账本垂直链路（`GatewayConfigEventMixin`）。
- `gateway_runtime_generation/`：Gateway runtime generation 生命周期与健康证明垂直链路（`GatewayRuntimeGenerationMixin`）。
- `catalog_search.py`：原后台目录同步、配置健康与按版本存放的派生镜像的唯一 owner。相同目标、路由代际及认证范围的请求与定时确认复用轻量版本读取，变化后在原路由引用中完成条件导出。普通目录范围可先返回明确来源与确认状态的镜像；写后数字下限或 `X-Backyard-Catalog-Revision` 已知投影 token 不满足时交原权威有界读，配置单独变化也不能回退旧镜像。离线名称查询仍复用原 catalog 纯查询。
- `workspace_discovery.py`：按原 registry／navigation 元数据提供有界工作区发现；返回完整 Gateway／工作区 UUID owner，不生成另一工作区路由身份，不探测健康、启动目标或读取工作区数据。
- `diagnostic_logs.py`：复用原 diagnostics 来源提供有界正文查询与原行定位；工作区仅筛选关联受管文件，共享进程按文件去重，Gateway 自有来源须明确选择，不成为普通资源或聊天来源。
- 日志来源的目录扫描也交给 worker，查询前后的来源版本校验仍保留；不通过省略校验或维护第二份文件目录缓存隐藏来源变化。
- `diagnostic_log_transport.py`：原诊断管理的目标路由、联邦凭据与有界响应校验；搜索队列和具名管理入口共用，不实现正文匹配或另建调度。
- 联邦搜索范围与跨目标查询编排归 `../search/`，不在目录镜像或控制面路由中另建调度器。

# 可修改内容

- `/api/gateway/*` 下的工作区导航、显式旧生成器迁移和全局目录查询接口。
- Gateway 全局状态目录中的原子配置存储与派生索引。
- 可以为上述子包补充目录索引与职责边界说明；新增垂直链路时同步在此登记。
- `navigation.py` 的 `read_nodes`／`validate_nodes` 是普通导航和身份维护预检共用的只读快照入口；预检不得调用会同步并保存节点的 `list_tree`，不得删除无法映射的原引用。

# 不可修改内容

- 不直接读写任意工作区的 `.bkyd/` 业务数据。
- 不实现 Agent、Job、消息或会话创建业务；实际执行必须代理到目标工作区后端。
- 不得改动 `gateway_state/_schema.py` 中 `_GATEWAY_MIGRATIONS` 的条目顺序或内容。

# 规范

- 权威配置和可重建索引必须明确分离。
- 跨工作区会话引用必须同时包含 `workspace_id` 和 `session_id`。
- 写入失败必须抛出明确错误，配置文件使用原子替换。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

`generator_import.py` 在显式管理请求中读取旧文件快照、备份并通过目标工作区 API 移交；`read_session_generator_inputs` 是显式导入与身份维护预检共用的只读校验入口，核验原 bytes、冻结 `source_hash`、精确回执及运行源退休状态。身份预检不得自动导入或改写历史备份；正常启动不读取旧生成器，不保存新任务或调度状态。离线目标保留源文件并明确报告，不能改绑默认工作区。

迁移安装前须核验完整备份与原件，目标接受后再核验全部文件才能开始退休。快照与回执复用文件及目录同步的原子写；删除原件后同步对应目录，断点重试不得重新发布已有回执。
