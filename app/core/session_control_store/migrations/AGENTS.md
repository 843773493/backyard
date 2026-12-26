# 目录用途

保存 Session control owner 的静态 SQLite 定义与有明确来源的离线版本转换。

# 可修改内容

- 该 owner 显式登记的结构与迁移 SQL，以及按两端版本和格式命名的 Python 转换。

# 不可修改内容

- SQL 不自行连接数据库或提交事务；Python 转换仅协调本 owner 的停写候选，不复制运行时业务逻辑。
- 不保留同一 DDL 的 Python 内联副本。

# 规范

- UTF-8 编码，由所属 Python 模块显式加载，执行方式及顺序保持原合同。
- 本目录不设 `__init__.py`；同包 `sql.py` 仍是原共享查询模块，资源目录不得遮蔽它。
- `v18_sqlite_to_v20_sqlite.py` 仅支持固定来源 `bf0f2e1d9d037efcb0210c458fa157fb4d54a27a`，非空旧后台任务、消费及协作成员在首写前拒绝。
- 修改既有结构须遵守所属数据库的版本/拒绝策略，本目录不提供隐式升级。
- `v20_sqlite_to_v21_sqlite.py` 仅供用户明确授权的 dev 来源离线转换；通信账本必须为空，其余会话记录保持不变。正常读取不自动转换。
- `v23_sqlite_to_v24_sqlite.py` 为已核验的 dev 旧会话增加当前成员资格表。含旧团队任务、通信或初始派发的控制库须另行核实，原件保留。
- `v25_sqlite_to_v26_sqlite.py` 为明确的 v25 协作来源增加冻结投递方式和撤回记录，保留原通信身份、摘要、租约与回执。正常运行只打开当前版本。
- `v28_sqlite_to_v29_sqlite.py` 为会话控制库增加 Thread 级思考强度列；消息、检查点与其它会话数据保持原样。
- `v29_sqlite_to_v33_sqlite.py` 承接固定来源 `20b8a459125d71f836cf74f7844ef8ce8176f08a` 的子 Thread 删除升级。使用当前删除回执和 Fork 引用索引。统一信箱保留消息 ID、顺序、来源和正文。有旧团队记录或既有邮箱消费回执时，预检保留原件并报告未定义的转换。
- `v30_sqlite_to_v33_sqlite.py` 承接固定来源 `1fc779962ab5c42223cb4572e068a35924602632`，保留旧精确删除回执及收尾进度，复用 v33 的信箱与 Fork 索引转换。
- 上述 v29、v30 转换在同一候选继续调用 [Thread 目录 v34 初始化](../../session_control_thread_catalog/migrations/v33_sqlite_to_v34_sqlite.py)，不单独发布中间库。
