# 目录用途

`app/gateway/registry/` 是 Gateway 工作区注册表的同名子包（facade + 七个垂直 mixin），
由原单文件 `app/gateway/registry.py` 物理下线后拆入，导入路径 `app.gateway.registry` 保持不变。

- `core.py`：顶层常量/数据类（`WorkspaceTarget`/`WorkspaceRouteLease`/
  `GatewayRegistryBatchHandle` 等）与 `RegistryCoreMixin`（`__init__` 与核心属性）。
- `persistence.py`：registry 快照读取、提交与 commit observer。受管 Gateway 使用 [状态库](../control/gateway_state/AGENTS.md)的 registry 事务，`workspaces.json` 可作为既有导入来源。
- `crud.py`：目标增删改、排序、激活、重命名与父子关系。
- `routes.py`：路由租约、引用计数与代理目标解析。
- `owners.py`：资源导航、控制面发现与联邦搜索共用的稳定 Gateway／workspace 归属；不把 route 别名当 owner。
- `runtime.py`：托管运行时生命周期与 runtime/workspace/remote generation。
- `remote.py`：远端 Gateway 连接与 retired runtime 清理。
- `projection.py`：remote projection cursor、snapshot 与 batch。
- `dtos.py`：`list_dtos` 工作区列表投影。
- `__init__.py`：facade，组装 `GatewayWorkspaceRegistry` 并再导出全部原顶层符号。

# 可修改内容

- 各垂直 mixin 的实现模块与 facade 的再导出清单。
- 新增子目录时必须补充自己的 `AGENTS.md`。

# 不可修改内容

- 修改公开契约或下线符号前，必须全仓迁齐直接、间接调用方与测试；不能保留悬空导入，
  也不能为旧聚合入口新增再导出兼容层。已有合法契约保持一致，已授权的新合同按对应 OpenSpec 实施。
- 不得把注册表写入默认工作区或任意工作区的 `.boxteam/`。
- 不得引入 `__file__`/`parents` 向上推导仓库根的路径解析；路径一律基于显式传入的
  存储路径。

# 规范

- 允许已授权的注册表与受管 runtime 生命周期闭包改动；旧“只做纯搬迁”的阶段限制不适用于后续实施。
- 注册表保有控制面身份、成员关系与路由；受管 Backend 进程 handle 和 generation 只归唯一 runtime owner，成员不复制 handle，不能按 URL 猜共享关系。
- 声称纯搬迁时仍须逐行核验语义；实际合同变更要迁齐调用方，不能以搬迁名义夹带行为变化。
- 新增模块必须保持每文件 ≤800 行。
- 注册表提交沿用原持久化事务和本机文件访问权限。
- 远端管理引用沿用请求／流两类计数。停用保护正在进行的普通请求，但必须使已有工作区及管理观察失效；观察结清前保留 retired 隧道。原 registry 不向远端发送停止业务任务的命令。
- 失败直接抛出明确错误，不得静默切换到其它工作区。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
