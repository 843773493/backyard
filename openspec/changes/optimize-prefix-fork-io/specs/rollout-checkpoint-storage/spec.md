## MODIFIED Requirements

### Requirement: 大型正文只保存在 JSONL

系统 SHALL 将大型 canonical assistant output、工具参数、工具结果和 encrypted reasoning 正文完整保存在对应 Thread 的 rollout JSONL。SQLite 保存其类型、状态、长度、有界投影和 offset/length。普通 Item 不保存正文 hash，独立资源校验仍按对应合同执行。

封存的请求依赖正文 SHALL 与 manifest 同行持久化在已解析 Thread 的 `rollout/index.sqlite` 的 `context_plan_details.payload`。写入和回收分别与登记及可用性状态在同一事务内完成。typed `detail_ref` 由 `session_id`、`thread_id`、`assembly_id`、`detail_id` 唯一定位，在目标只读快照中验证范围后按身份读取。未封存计划不得创建已登记的 assembly detail。保留 visibility/protection、retention/GC、显式 detail capability 和正文完整性验证。凭据、附件和 canonical Item 正文继续归其各自 owner，detail 不得建立以上正文的第二事实源。

#### Scenario: 默认工具摘要

- **WHEN** 调用方只请求 tool_summary
- **THEN** 系统只访问 SQLite tool projection，不解析大型工具参数和结果正文

#### Scenario: 显式读取大型正文

- **WHEN** 调用方明确请求大型 tool_call 或 tool_result
- **THEN** 系统通过 SQLite offset 读取 JSONL，并在超过预算时返回明确的 truncated 状态

### Requirement: rollout 定位必须收敛为 thread-qualified 的单一落点

系统 SHALL 把上一条「(session_id, thread_id) 为物理 owner」落到唯一一组可机械核对的落点上，禁止 session 级 `rollout/` 与 thread 级落点双轨并存：

- rollout 物理节点、`index.sqlite`、`rollout.jsonl` 与 thread 级 control state MUST 位于 `(session_id, thread_id)` 解析出的 thread node 下，相对 session node 的 locator 对 main thread 恰为 `threads/{main_thread_id}`、对非 main durable thread 恰为 `threads/YYYY/MM/DD/{thread_id}`；`RolloutStorage` 的 `root()`/`index_path()`/`jsonl_path()` MUST 接受 `(session_id, thread_id)` 并解析到 `<thread_node>/rollout`，MUST NOT 继续解析到 `<session_node>/rollout`，也 MUST NOT 把裸 `session_id` 或 `checkpoint_ns` 当作 thread identity 使用。
- 每个 thread MUST 拥有各自的 `index.sqlite` 与 `rollout.jsonl`；`database_meta` 的单行 `singleton_id=1` 语义只在该 thread 自己的 DB 内成立。不同 thread MUST NOT 共享同一 rollout DB、`committed_jsonl_offset`、`last_item_sequence`、`source_overlay_epoch` 或 `last_control_sequence`；线程级隔离 MUST 由「每 thread 独立数据库文件」实现，MUST NOT 退化为在单一 Session 级 DB 内用 `thread_id` 列区分同一份 control 状态的第二套形态；同一 Session 的 main/child 之间任一 control 状态的变化都不得被另一方观察到。
- detail 与 context source control 均归唯一已解析 Thread。生产 detail 以 typed identity 查询 `index.sqlite`，每个 detail 的 manifest 和精确正文在同一事务内提交。历史 sidecar 只由既有升级入口读取。
- `ThreadExecutionQueue` 的调度控制 MUST 位于精确 Thread 的 `<thread_node>/rollout/index.sqlite`。待发或引导输入按 `composer_received` 在同一事务保存冻结输入与附件引用，调度记录只持有输入引用和调度信息。开轮或恢复时执行队列与实际 acceptance 或恢复准入同事务关联，补充到当前轮时与首次采用事实一并结清待采用项。Session pending API 只聚合各 Thread 的权威投影，不维护第二份队列或正文，不建立 Session 全局执行 FIFO。
- Session 级物理存储（message stream、trace、LLM request log）MUST 继续由 Session node 作为唯一物理 owner 并按 session 定位，MUST NOT 移动、拆分或复制为 thread node 下的独立物理存储。message stream 与 trace 为暴露和校验实际 thread 身份所需的 API/SSE/cursor/cache/index 逻辑引用 MUST 携带 `thread_id`；这类逻辑身份隔离不改变其 Session 物理路径和 owner。Trace 的 Job 归属复用已提交创建/启动索引事实，不新增可变归属表；缺失、冲突或跨 Session 的归属明确失败，不能默认分配给 main。thread 化物理范围以本条落点清单为界。

#### Scenario: 接收后尚未采用的输入

- **WHEN** 消息已接收，尚未开轮或补入当前轮，随后重启或 Fork
- **THEN** 原 Thread 按接收身份恢复待发内容及顺序，无需预先存在任务根或执行。目标不得领取来源的待发项。已经采用的输入按原提交核对，不重新排队

#### Scenario: 执行输入与待执行控制在同一 Thread 事务发布

- **WHEN** 真实用户或内部消息入口接受一个需要新 execution 的请求，或在 acceptance 提交、领取、创建 task、执行终态的任一边界进程退出
- **THEN** 未提交的输入和队列控制共同不可见，已准入的执行按原 admission commit cursor/Job identity 恢复；领取尚未启动不能永久丢失，旧 generation 不得重复执行或误结算新 holder，且没有 Session pending JSON 正常读写

#### Scenario: main 与 child thread 的 rollout 落点互不重叠

- **WHEN** 同一 Session 的 main thread 与一个 delegated child thread 各自首次写入 rollout
- **THEN** 两者分别解析到 `threads/{main_thread_id}/rollout` 与 `threads/YYYY/MM/DD/{thread_id}/rollout`，持有各自的 `index.sqlite`/`rollout.jsonl` 与单行 `database_meta`；任一方推进 offset 或 reset 均不改变另一方的 `committed_jsonl_offset`、item sequence 或 control sequence

#### Scenario: session-only 定位不得冒充 thread 定位

- **WHEN** 调用方只提供 session_id 而要求 rollout/index/JSONL 落点，或提供 canonical `thr_` thread id / 裸 `main` 别名充当 session_id
- **THEN** resolver 显式失败并指明缺少或错误的 owner 维度，不得回退到 session 级 `rollout/`、不得以 session node 冒充 main thread node、也不得把 `checkpoint_ns` 升级为 owner

#### Scenario: 单份 detail 归入 thread node

- **WHEN** 为某个 assembly 写入或读取 request-only detail
- **THEN** 唯一生产正文写入该 Thread 的 `rollout/index.sqlite`，manifest 与正文一同可见。其他 Thread 只有具备已登记的冻结历史绑定才可在绑定的读取范围内访问。新写及新 Fork 均不铺设逐 detail 文件。

#### Scenario: 升级移动旧 detail 目录

- **WHEN** 已登记 Thread 的受支持旧 rollout 迁入 SQLite detail 正文
- **THEN** 先校验并发布 SQLite，再沿原迁移 journal 将旧 `context-plan-details/` 原子移入备份，完成后活动 rollout 中无旧目录。中断沿原计划重入。显式回退按相反顺序移回原目录并恢复旧库。
