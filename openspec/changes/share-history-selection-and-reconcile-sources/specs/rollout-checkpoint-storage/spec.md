## MODIFIED Requirements

### Requirement: 缓存保持型 overlay 的引用和物化必须可恢复

存储 SHALL将缓存保持型source overlay的base、delta、supersedes/materializes relation、`source_overlay_epoch`和物化结果作为可校验的assembly/overlay引用保存，并与`history_view_revision`、`prefix_epoch`/reason及唯一`PendingPrefixEpochTransition`/applied owner分开。同一 prefix epoch 内已有合格父 assembly 时，续聊按 `context-injection-lifecycle` 复用冻结前缀并只追加。精确重试，以及 checkpoint restore 或 Fork 中需要精确读取原请求的操作，依赖仍留存的封存正文。从完整请求已退役的旧切点继续执行时，按 `itemized-rollout-context` 的保留规则使用仍可验证的历史重建新请求。 首次组装、实际压缩、有效 ToolSet 强制重建或明确获准的基准缺口可按来源合同建立完整基准。回退保留可验证的基准和增量。旧通知的消费记录只读。旧base/delta的JSONL item或request-only detail reference保持不可变并可按retention policy查询，不得物理覆盖。source diff如果需要跨checkpoint继续生效，必须有对应的canonical ambient`runtime_notice` item catalog/关系。request-only base/delta只能由sealed assembly/detail reference恢复。

overlay 的 `base_ref` 和每个 `delta_ref` 若 `included=true`，必须能从冻结 selection 解析完整 manifest。字段包括`source_revision`、`content_length`、`content_hash`、`source_overlay_epoch`、`base_delta_role`、`contribution_id`、`contribution_ordinal`、`plan_ordinal`。`contribution_id` 必须唯一解析同一 plan 的 `ContextContribution`，不得从 base/delta ref 或 ordinal 猜测。差异更新还保存 `from_revision`、`to_revision`、diff algorithm/version 和 `diff_hash`。若 optional overlay entry 为 `included=false`，冻结 selection 只保存 tagged ref、`plan_ordinal`、omission/loss 和可得 identity，不写 detail、正文 length/hash 或 `contribution_ordinal`，该项不得被恢复为可应用正文。具名清空和完整替换按原来源协议核实动作、身份和实际采用的位置，不伪造差分。`content_length` 不得复用 JSONL line length，`diff_hash` 不得替代 included delta source body hash。恢复只允许使用该 manifest 与已提交 detail/canonical source。included entry 的任何字段缺失、chain 不相接或正文校验失败都必须返回 `source-mismatch`/`detail-unavailable`，omitted entry 只恢复 omission/loss metadata，不能仅凭 ref 字符串重建。

#### Scenario: 重启恢复 base 与增量

- **WHEN** 进程退出时，source A 已封存、A→B delta 已追加，续聊所需封存仍留存
- **THEN** Saver 通过已提交 snapshot、item catalog 和 relation 恢复 A base 与 A→B delta 的顺序，不读取当前 source 猜测 B，也不把 delta 当作普通 Turn member

#### Scenario: overlay 物化后 active view 不重复应用旧 overlay

- **WHEN** 首次组装、实际 compaction 或 ToolSet hard rebase的合法新epoch判定必须将tracked source B物化为新的完整revision
- **THEN** 新active view/assembly只引用B的完整revision和新的`source_overlay_epoch`，旧A/A→B引用仍可审计但不再被projector发送。若合法边界选择复用，则精确引用A/A→B。必要来源证据缺失时明确报错。投影缓存失效只重建投影，两者均不得隐式物化来源

#### Scenario: overlay 提交失败保持旧视图

- **WHEN** delta item、assembly metadata 或新的 materialized view 在提交前失败
- **THEN** 原 active view 和上一 sealed assembly 保持可读，新 overlay 不以半成品状态可见，恢复不得根据 JSONL 尾部自行启用它

#### Scenario: 回退后恢复切点内的应用

- **WHEN** 目标切点仍有 A 与 tracked 登记，已隐藏的增量曾使其变为 B，当前 Registry 发布 C
- **THEN** 下一次准备从冻结发布快照和切点内引用取得 C 和 A。A→C 的新应用、首个新请求及待处理变化的消费一起采用并按序原子提交。旧增量不复活，snapshot 与 untracked 不自动恢复，失败不产生半份提交

## ADDED Requirements

### Requirement: 请求选集独立引用不可变视图的有序范围

Rollout 存储 MUST 通过原视图目录、共享块和必要的例外选择表达请求选集。对每个仍可用的选择，应能按原 owner、分支、视图、逻辑位置和顺序恢复实际成员、引用类型、来源应用、采用或省略依据及其原有 ordinal。不得要求上一请求记录仍存活，不得将移动中的 head、物理连续编号、首尾 ID 或时间范围当作选集证明。共享只覆盖相同的不可变事实。请求私有的 contribution、源应用、授权和例外标记按本次作用域核对，不能按共享页号直接沿用。普通追加只登记本次采用、变化范围及必要的请求专属事实，不复制未变化的成员关系。

#### Scenario: 旧请求先于新请求退役

- **WHEN** A、B、C 先后选择同一逻辑顺序的前 2、4、6 项，A 先退役，其后 B 退役，重开并读取 C
- **THEN** 不回溯 A、B 的请求链即可恢复 C 的六项及其原顺序。已经退役的请求不因此恢复精确重试资格。原策略允许时无需等到压缩即可释放请求专属记录

#### Scenario: 多页选择和非连续成员

- **WHEN** 同一视图跨页、含已隐藏后缀、跨 Thread 共享范围、替换摘要、多个分组来源、请求私有项与 optional omission
- **THEN** 与原选择器逐项核对逻辑顺序、真实所属、每个 ordinal、遗漏及贡献关系。例外项独立表示，不连续区间之间没有误选，无法证明的顺序不得合并

#### Scenario: 共享页的最后一个引用

- **WHEN** 请求已经退役或摘要已采用，Fork、旧切点、未结清的审批、重试、候选、标记或恢复操作仍引用旧页或来源版本
- **THEN** 按原引用关系保留必要内容。最后用途结清后由原 owner 按保留策略释放，不因共享一个页而保留整份旧请求，不因压缩完成而删除其他分支所需证据

#### Scenario: 清理与在途写入或分支捕获竞态

- **WHEN** A 可以退役，B 的引用仍在原写入队列，或 Fork 已捕获切点但目标还未发布，清理与引用取得分别先行
- **THEN** 取得依赖的一方先完成受保护的登记时，旧内容保留到持久接管或明确取消。清理先行时按原冻结范围复核，必要证据不可用则明确拒绝该操作，不切到最新 head。不得留下悬空引用
- **AND** 目标发布和原有持久交接等待对应提交，不能因普通发送允许异步落盘就提前宣告成功。中途取消、提交失败及崩溃恢复后核对引用释放，不能泄漏永久占用

### Requirement: 普通选集采用只验证新增和受影响范围

原选择和写入 owner SHALL 复用不可变且已验证的范围。普通采用只核对所属、父位置、分支代次、页连接、实际变化的成员、例外位置、受影响工具组和来源切点。验证依据必须随写入、替换及代次变化一同失效。不得为构造、登记或验证一次增量而扫描、复制、排序、聚合或散列完整历史，也不得把等价工作转移到 SQL、后台或每轮执行的维护中。

#### Scenario: 工具组跨过已验证边界

- **WHEN** 已验证前缀之后增加一个工具组，或新增结果关联边界处已有的工具调用
- **THEN** 只复核新增和相连的工具组。孤立、错配、重复或协议不允许的缺失结果阻止派发。原有合法工具切点规则保留，其他已完成组不再逐一配对

#### Scenario: 证明无效或不可用

- **WHEN** 页被替换或篡改、旧写入迟到、错误库复用同名 ID、成员顺序有冲突或父位置不可证
- **THEN** 在采用前按独立可信依据核实受影响范围，不能证明正确时明确失败并隔离该范围。旧记录保持可排查，不把同一损坏记录自比当作通过，不影响无依赖的分支

#### Scenario: 表面位置相同但成员变更

- **WHEN** 同 ID 的成员被替换、删除后再加、视图重排，或父页有相同首尾及长度但中间成员不同
- **THEN** 失效相应的成员、工具组和投影证明。已知合法的变更按真实范围重新选择，未授权改写或证据冲突按损坏处理。校验依据须涵盖实际依赖内容与归属，不能只比较首尾、计数或同一份可变记录

### Requirement: 活动采用与持久发布分别推进

活动执行 MUST 以已提交前缀和同一执行已采用的不可变尾部继续准备，沿原写入队列先后提交依赖。选择、来源应用、必要引用与该次可见水位须原子发布。冷恢复只承认可验证的已提交范围，未提交的外部副作用仍须沿原身份核实。 原已确认输入、审批、不可重复操作准入、精确重放、持久暂停、交接、终态及正常关闭沿各自既有提交要求等待。普通内存采用不承诺精确重放，也不构成派发证明。

#### Scenario: 阻塞写入器并在提交前后退出

- **WHEN** 前一批还未提交，下一请求已具备合法输入且未触及原反压或安全边界，分别在发布事务前、事务中和事务后强退
- **THEN** 热路径无需为取得持久视图 ID 先排空队列。重开只能看到整次提交前或提交后的结果，没有悬空范围、重复应用或越过水位的历史。失败按原故障边界显式停止，不自动重放结果未知的请求

#### Scenario: 发送与入库次序交叉

- **WHEN** 在受控接收端已经收齐请求但本地尚未提交时强退，或本地先提交且可证明尚未发出时强退
- **THEN** 分别核对实际收到的次数、已提交范围和原独立回执。前者不凭缺失记录重发或补造已提交尾部。后者仅在原执行策略允许且重新核验资格后续接。无法判定时按未知处理，不能由缺失行、空队列、旧 checkpoint 或日志推断未发送
- **AND** 已承诺精确重放的操作在首次发送前已持久保存必要输入和恢复证据。原件退役后明确返回不可精确重试，按历史准备的新请求使用独立身份

#### Scenario: 持久结构切换

- **WHEN** 受支持旧库具有完整有序选择、已退役的请求或缺损的必要记录
- **THEN** 原 owner 按登记版本预检、独占复核、备份、转换并重开核对。维持真实可用性，未知版本或必要证据矛盾时明确拒绝并保留原件。中断后可重入，不保留新旧两套业务写入路径
