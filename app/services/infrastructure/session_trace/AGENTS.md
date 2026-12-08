# 目录用途

`session_trace/` 实现会话节点内的 Session Trace 事件持久化、查询、实时交付和恢复。
对话 Turn 的 rollout 历史读取和游标异常由同层 `rollout_history/` 负责；展示预算由
`app/services/mapping/itemized/history_turns/projection.py` 负责。

```text
session_trace/
├── recorder.py        JobEventBus 的持久监听与会话路由回收
├── store.py           TraceEventStore，统一追加、查询和订阅入口
├── trace_database.py  SQLite 事务、事件与 Thread 索引
├── trace_cursor.py    游标绑定、校验与 TraceCursorGoneError
├── trace_page.py      有界诊断分页及事件解析
├── trace_stream.py    历史补读、实时交付与恢复解析
├── trace_search.py    正文搜索、预算与精确定位
└── migrations/        按版本有序的 SQL 升级
```

## 可修改内容

- 可以修改事件录制、存储入口、Trace SQLite、事件分页、传输游标、正文搜索和补读实现。
- 可以增加针对崩溃恢复、分页稳定性和会话路径边界的聚焦模块。

## 不可修改内容

- 不要在这里编排 Job、迁移后台任务或前端展示流程。
- 不要绕过统一会话路径解析器拼接固定 sessions 路径。
- 不要用 Turn 派生数据反向覆盖 checkpoint、消息历史或会话目录索引。

## 规范

- Trace 正文唯一存于会话节点 `logs/traces/trace.sqlite`，`trace_database.py` 负责事务与结构化索引，SQL 迁移位于 `migrations/`。生成列及 Thread 索引由正文和 Job owner 事实在同一事务中自动维护，不另写 JSONL、消息副本或 compact 索引。
- Trace 写连接归 Store 的固定分片槽位，同槽位沿原追加锁串行使用，切换会话先关闭旧连接；逐事件独立事务、FULL 同步和提交后广播保持。Job 终态释放连接，会话删除的原 drain 在目录隔离前关闭对应连接；后端停止录制后关闭 Store，拒绝后续追加。读取仍使用独立、有界生命周期的事务，不驻留历史正文。
- `trace_page.py` 负责有界分页和事件解析，`trace_stream.py` 按 Thread 索引分批补读、实时交付与完整恢复解析，`trace_search.py` 保留 JSON 展示文本的字面匹配与预算。普通查询只消费命中事件及目标 Job 的 owner 事实；启动恢复必须耗尽完整快照，所有校验通过后才能发布恢复结果。
- 消息重试沿消息 ID 和 Job 生命周期索引只读取关联 Job 的创建与终态事件，不为判断失败读取其他消息输入、文本或工具输出；索引是正文的事务内派生结构，不保存第二套状态。
- 损坏、越界或不一致必须快速失败，禁止扫描磁盘后猜测修复。
- 单个实现文件尽量控制在 400 行以内。
- 搜索续页绑定 SQLite 提交版本；追加或改写后明确失效。传输游标绑定事件逻辑字节边界和采样摘要，搜索引用校验完整正文 SHA256；正文只存一份。
- 普通运行不为开发中间 JSONL 自动导入、修复或双读；存在旧数据而无 SQLite 时明确报错，保留原件。唯一已授权例外是固定实验来源 `bf0f2e1d9d037efcb0210c458fa157fb4d54a27a` 经停写维护入口转换；无法补齐新事实的旧 job_started／goal_cleared 丢弃并报告数量，原文留在完整备份，不增加历史运行时兼容。

- Trace schema 升级必须停写后显式运行 `uv run python -m app.services.infrastructure.session_trace.trace_database <trace.sqlite>`；普通请求只核版本，不回填旧库。实时通道不保存历史；追平后直接交付已提交事件，缺口有界补读，溢出断流后按最后游标重连，空闲不扫描数据库。
- 工作区容器是 TraceStore 的唯一生产创建入口，向它注入原 JobEventBus 的事件服务；所有订阅共用该 Store，不维护按路径隐式选择事件 owner 的全局表。同进程多写入句柄必须显式注入同一事件服务；不支持其它进程绕过 owner 直接写库后自动通知。测试自行管理容器生命周期时也必须停止 recorder 并关闭 Store。
