# 目录用途

编排同一 Session 的团队 fanout 投递、恢复和团队来源发布。`fanout_service.py` 通过 Session control ledger 结算精确 Thread 的投递，并经 ResourceRegistry 提供 CSM 冻结来源。

# 可修改内容

- 按冻结recipient集合逐项投递、幂等恢复与Registry不可变内存snapshot发布。
- generation LifetimeScope内的订阅释放，以及原业务显式task wakeup的消费。
- 与原activation boundary、删除drain和启动恢复的调用接线。

# 不可修改内容

- 不另建board、事件、fanout或recipient数据库/JSON日志；权威记录归SessionControlStore。
- 不直接写canonical item或代替CSM/ContextSourceControlStorage事务，不为fanout物化cold runtime。
- 不在request capture读取ledger、源文件或重建当前membership，不实现跨Session团队兼容。

# 规范

- ledger mutation与fanout记录同事务冻结generation、revision、event hash和recipient集合；提交后不按当前成员重算收件人。
- fence关闭后的原member取消只结清既有ledger记录，由删除drain终结原fanout；不申请新lease、创建新fanout或写pending source。
- 各 recipient 的投递结果由原 Session control ledger 提交。重启只补未完成者，已就绪版本经公共冻结来源交给 CSM 观察与封存。投递本身不物化冷 Thread 的 rollout。
- 默认turn在active slot冻结team_state且整个tool-loop不漂移；显式model_call仅在安全call边界消费Registry最新已发布snapshot。
- 启动恢复与required snapshot就绪先于dispatch；fence关闭后的未投递者明确terminal，不晚到append。
- 原operation lease、holder token和Session删除归既有生命周期owner；本目录只协调，不建立第二状态机。
- 提交仅唤醒所属 Session；已就绪的冻结 revision 不重复核验。投递 I/O 在线程中完成，调用方持有原准入直到 worker 结算；旧 revision 的核验结果不得覆盖并发新提交。
- 异常保真实原因；测试覆盖真实投递/恢复闭包并使用进程外保护，不能用内存计数冒充持久结果。
