# 目录用途

工作区配置服务统一从 `ConfigService` 进入。`__init__.py` 负责依赖装配和发布锁，各 mixin 共用同一工作区实例。

- `config_source_layers.py` 解析实际父链和来源身份。`config_source_edit.py` 读取来源、预检和提交。只读设置工具使用 `get_source_document(values_only=True)`，编辑与回执使用完整文档。两者均区分磁盘保存态和当前发布态。
- `config_snapshot.py` 构建、恢复快照和处理待重启候选。执行阶段用 `get_snapshot()` 读取本次固定版本，设置回读用 `get_active_snapshot()`。联合读取发布状态时持有 `publication_lock`。
- `config_reload.py` 管理配置代次、热重载和监听。每次挂载先由容器调用 `prepare_installed_defaults()`，让插件、工具和 Skill 使用同一份候选。首次初始化由 `validate_workspace_config()` 建立生效记录。恢复时只替换冻结父链中可验证的发行输入，`start_watching()` 在资源就绪后提交、再开始监听。旧用户候选保留原回执并按新基线重新预检。
- `config_public.py` 提供公开配置、模型方案与凭据入口。`config_llm_probe.py` 处理模型探测。`config_runtime_accessors.py` 读取运行参数和事件游标。
- `config_agents.py` 解析 Agent 与默认方案，`config_agent_tools.py` 解析工具策略与 MCP，`config_workspace_plugins.py` 处理工作区插件绑定和私有输入。

# 可修改内容

- 可以维护本包 facade `__init__.py` 中的 `ConfigService` 类声明、`__init__`、直通
  访问器、类常量与 `__all__`。
- 可以维护各方法族 mixin 文件中的方法体与族内私有静态方法。
- 可以维护 `config_service_common.py` 中的日志与内置来源键。
- 可以维护随本包落地的四段式 `AGENTS.md`。
- 可以维护对应的单元测试；测试仍放在 `tests/unit/services/infrastructure/` 下。

# 不可修改内容

- 保持 `ConfigService` 的公开配置语义和唯一 owner；按已授权的多工作区挂载合同，
  可以迁移内部构造参数及全部调用方，为每个 mount 显式绑定自己的辅助服务地址与
  candidate/generation/fencing token。不得让 sibling 消费进程级同一候选，也不得恢复
  旧签名兼容。配置 CAS、promotion proof 与补偿仍由原配置 owner 执行。
- 不得为兼容旧调用点保留转发方法、旧模块 shim 或双套实现；跨族协作必须走同一 `self`。
- 候选提交契约从 `../config/contracts.py` 导入，发行内置来源 URI 从 `../config/source_uri.py` 取得，不在服务包重复定义。
- 纯结构搬迁不得夹带语义变更；已授权的 per-mount 合同调整须迁齐真实调用闭包，
  验证目标成员与 sibling 的配置隔离及原成功语义。
- 不得在本目录实现 `config/` 子包已承载的聚焦组件（快照模型、文件监听器、状态模型、
  事件游标族等），本包只组合并消费它们。

# 规范

- 一次性配置导入由 `config_source_edit.py` 读取已保存父链目录、按修订导出选中项和预检目标草稿。字段可携带性与同批合并在 `../config/definition_sync.py`，来源和目标分别核验。禁止用来源文档整份传输代替目录或定义。最终保存沿原来源写入和回执路径。

- 方法族 mixin 之间只通过宿主 `self` 协作；跨 mixin 引用静态方法时使用
  具体 mixin 类名限定（例如 `ConfigAgentToolsMixin._preflight_custom_tool_factories`），
  每个方法在 `ConfigService.__mro__` 中只允许定义一处。
- 来源键与归属由原 owner 登记，precedence 来自当前实际父链；禁止恢复固定层优先级表。active／pending 必须固定来源正文，不能读取当前文件补齐旧配置。
- 保持模块级符号的唯一定义点：新增共享符号时落在 `config_service_common.py`，不在各族复制。
- 修改本目录后运行 `uv run ruff check app/services/infrastructure/config_service/`，并跑
  `tests/unit/services/infrastructure/test_config_service.py` 等配置相关用例
  （带进程外 `ulimit`/`timeout` 保护）。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
