## MODIFIED Requirements

### Requirement: checkpoint/history loading 必须显式选择 product thread

checkpoint restore、history loading、detail lookup 和 ContextRequestPlan materialization SHALL 以 `(session_id, thread_id)` 解析 owner。未指定 thread 的 Session-facing 产品入口只可从 Session catalog 解析 main thread。内部 API、subagent、retry、rewind 和 compaction 不得依赖该默认。LangGraph `checkpoint_ns` 只在已选定 thread 内继续限定 framework checkpoint，不得改变 owner selection。

同 Session 引用型 Fork SHALL 在目标 Thread 的选择、权限和读占用下，由原 Rollout owner 解析冻结引用。历史与 checkpoint 按目标游标、实际选集或既有依赖定位读取。持久引用只提供登记范围内的底层数据，不能通过原 owner 身份打开来源 Thread 的当前视图，也不能代替对任意来源资源的授权。复制型目标继续读取自己的独立快照。

#### Scenario: 相同 namespace 的不同 thread 恢复隔离

- **WHEN** 两个 SessionThread 均请求相同 `checkpoint_ns` 的 checkpoint
- **THEN** loader 分别核验各自目标的 checkpoint 和 context view，只在目标 view 有有效冻结引用时读取其中指定的历史成员。相同 namespace 不能使另一个 Thread 的 messages、ToolSet 或 source state 混入结果

#### Scenario: 子 Thread 的游标只遍历冻结引用和本地增量

- **WHEN** 子 Thread 已有新 Turn，用户从目标历史页跨过继承前缀与新增 Turn 的边界继续分页，同时来源切换 view 或追加正文
- **THEN** 结果沿同一目标游标有序推进，各成员仅出现一次。按需读取登记为继承成员或必要依赖的数据，来源的新 view 和后缀均不影响目标结果
