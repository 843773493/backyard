# 目录用途

保存 rollout 当前结构和历史转换。当前版本以 [schema.py](../schema.py) 的 `ROLLOUT_SCHEMA_VERSION` 为准，普通读写只打开当前结构。

`reasoning_blocks` 自 SQLite31 起按 canonical `item_id` 保存单行安全视图。未验收开发数据没有自动30→31升级；支持来源与显式转换由原维护 owner 核定，不以重建表或改版本号吸收旧数据。

当前结构不创建 `item_parts`／`operation_anchors`；语义内容只使用 canonical Item locator 和原操作 owner 的冻结 view。Provider block 来源保留于原 typed projection manifest，不另存通用 Part 索引。冻结旧来源 fixture 不随当前结构改写。

```text
migrations/
├── rollout.sql       canonical 主结构
├── v19_sqlite_to_v20_sqlite.py  通道旧正文版本校验
├── v21_sqlite_to_v22_sqlite.py  assembly 共享内容转换
├── v22_sqlite_to_v23_sqlite.py  view 成员共享转换
├── v27_sqlite_to_v28_sqlite.py  团队投递 facet 回执转换
├── v29_sqlite_to_v30_sqlite.py  已授权 v29 消息活动轮廓补算
├── v41_sqlite_to_v42_sqlite.py  停写、备份后增加 Thread 提示确认表
├── v42_sqlite_to_v43_sqlite.py  合并相同上下文清单并移除 draft ref 投影
├── v42_sqlite_to_v86_sqlite.py  已登记来源到 SQLite v86 的有序转换入口
├── v65_sqlite_to_v66_sqlite.{py,sql}  已派发调用的上下文标记投影
├── v66_sqlite_to_v67_sqlite.{py,sql}  共享冻结 Turn 坐标选集
├── v67_sqlite_to_v68_sqlite.{py,sql}  复用原文范围的行坐标
├── v68_sqlite_to_v69_sqlite.{py,sql}  精简控制事件与压缩原文定位
├── v69_sqlite_to_v70_sqlite.{py,sql}  共享视图成员块坐标
├── v70_sqlite_to_v71_sqlite.{py,sql}  按页共享冻结 Turn 坐标
├── v71_sqlite_to_v72_sqlite.{py,sql}  从原字段生成 Item 默认版本并精简封存回执
├── v72_sqlite_to_v73_sqlite.{py,sql}  用 Item 整数坐标索引 canonical 关系
├── v73_sqlite_to_v74_sqlite.{py,sql}  每个 view 保存单个祖先跳点
├── v74_sqlite_to_v75_sqlite.{py,sql}  原文行范围复用本地 Item locator
├── v75_sqlite_to_v76_sqlite.{py,sql}  共享 checkpoint 冻结来源版本
├── v76_sqlite_to_v77_sqlite.{py,sql}  共享冻结视图块页
├── v77_sqlite_to_v78_sqlite.{py,sql}  共享执行模型方案
├── v78_sqlite_to_v79_sqlite.{py,sql}  分开短寿命恢复状态和历史 checkpoint
├── v79_sqlite_to_v80_sqlite.{py,sql}  独立编号检查点，精简退役请求、提交账本和来源索引
├── v80_sqlite_to_v81_sqlite.{py,sql}  分离 Item 页目录前缀与选集末页
├── v81_sqlite_to_v82_sqlite.{py,sql}  迁入冻结 Fork 工具结果、后台投递批次与 Item 时间索引
├── v82_sqlite_to_v83_sqlite.{py,sql}  从 canonical 工具结果补齐独立产物定位
├── v83_sqlite_to_v84_sqlite.{py,sql}  按登记从旧文件导入冻结 detail 原字节
├── v84_sqlite_to_v85_sqlite.{py,sql}  转换 Insiders 1.0.11／1.0.12 已结算的投递历史
├── v85_sqlite_to_v86_sqlite.{py,sql}  为普通开轮增加首次封存引用，普通协作与引导保存同一来源标记
├── v86_sqlite_to_v87_sqlite.{py,sql}  以 Item 坐标记录压缩原文和冻结来源
├── v87_sqlite_to_v88_sqlite.{py,sql}  切换 Item 目录和正文格式，更新冻结引用
├── v88_sqlite_to_v89_sqlite.{py,sql}  移除消息和工具展示的正文长度及摘要，普通请求登记采用身份，精确重放保留原摘要
├── v89_sqlite_to_v90_sqlite.{py,sql}  选集按冻结视图记录连续或等距的有序选段，正反查共用 context_assembly_range_members，实际接收结果不从旧回执推断
├── v91_sqlite_to_v92_sqlite.{py,sql}  派生结果按执行和派发有序保存，不推进历史
├── v90_sqlite_to_v91_sqlite.{py,sql}  普通采用共享不可变选段，重放与反查使用冻结目录和私有尾段
├── v4_jsonl_to_v5_jsonl.{py,sql}  核对旧正文与摘要，重定位已提交范围
├── assembly/         请求引用、共享内容、计划与工具快照
├── checkpoint/       通道值与消息版本
├── context_sources/  来源控制状态、版本与索引
├── execution/        执行队列、调度唤醒与结果定位
├── catalog/          item、工具与资源引用索引
├── history/          历史 namespace、carrier 与有界查询
└── views/            view 顺序与成员共享
```

# 可修改内容

- 所属 owner 的静态 SQL 资产，以及按两端版本和格式命名的显式转换协调。

# 不可修改内容

- 不新增第二套 schema、动态生成 DDL 或静默回退。
- 不改动已登记迁移的文本 checksum、版本与业务约束。

# 规范

- Python 显式加载并协调执行顺序、事务、条件和参数，不扫描目录执行。
- Python 转换由 `rollout_maintenance_owner.py` 在原迁移事务中显式调用；固定来源的 `v26_sqlite_to_v28_sqlite.py` 由停写维护入口转换独立候选，复用该 owner 的同一迁移核心及现行查询索引；复用现行正文与索引 owner，不复制运行时写入、hash 或 schema 定义。
- `assembly/assembly_refs_018_019.sql` 保持原始 UTF-8 字节（含无末尾换行），以保留迁移 checksum。
- 按职责归组仅改变资源路径，不改变既有 SQL 名称、schema 版本、加载后的语句文本或有序迁移登记。
- 修改后验证建库、冷重开、失败回滚及对应 fork/activation 入口。
- v41→v42 沿原维护入口验证提交边界和候选完整性，确认表只保存对应 Thread 中已确认的发生身份。业务写入不改动原执行正文和消息流。
- `ROLLOUT_STORAGE_UPGRADES` 统一登记 v42／v43／v82／v84／v85／v86／v91 的来源提交与转换。Rollout owner 在首次实际访问时于同一候选合并适用步骤，v40／v41 先复用命名及提示转换。显式 `--rollout-storage` 保持 v42／v43／v82／v84／v85／v86／v91 的离线处理，复用会话维护入口的备份与发布。恢复已冻结的 Fork 时，只在未发布的私有副本转换。v82 及更早的版本使旧游标失效并执行一次 `VACUUM`。历史标记投影从原派发和封存 view 补出，普通翻页直接定位已冻结序号。新建空库也复用这些 DDL，由 `initialize_rollout_schema` 在一次事务内建立当前结构。
- v86 的独立来源为已明确支持的 1.0.23 Insiders。v87 仅用于转换中间步骤。早期候选由 `finish_rollout_upgrade` 转至当前 SQLite／JSONL v5，保留来源显式版本、受保护通知摘要和原请求签名。迁移计划备份原库和完整原文，按已提交前缀生成新正文，先发布正文再发布索引，中断沿同一份回执继续。
- v29→v30 仅通过显式维护入口执行，复用原 owner 的停写锁、备份、事务与 codec；正常读取不自动转换开发数据，不能只更改版本号或填空轮廓。
- v34→v35 仅供用户授权的固定 dev 来源：队列已终结、无唤醒记录；DDL 固定为原 v35 定义。可编辑调度列和冻结输入的投递字段分别转换，核验原 hash 后重算目标 hash，完整旧输入由原库备份保留，canonical JSONL 不改写。显式入口仍为 `configs.maintenance.session_history --queue-dispatch`。
- v36 SQLite 和 v3 canonical JSONL 的固定 dev 来源由 `configs.maintenance.session_history --task-turns` 一起转换。复用 `execution/task_turns.sql` 初始化现行表，保留旧 Turn、execution、Item 和模型调用身份及 JSONL 定位。保留无待派发的历史唤醒；缺失的执行开始时间保持为空。

- v91 来自 1.0.34 Insiders。v91→v92 只发布和备份索引，JSONL v5 原件保持原位。未结算的 v91 发布先沿该版本的冻结计划完成。
