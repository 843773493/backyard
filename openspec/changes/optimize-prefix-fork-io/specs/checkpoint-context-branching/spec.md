## MODIFIED Requirements

### Requirement: 前缀 Fork 的来源捕获只读所选范围及必要依赖

系统 SHALL 在一个受来源生命周期和冻结 revision 保护的读范围内，先以索引确定所选 view 的有效前缀及其精确依赖，再按 locator 读取本次校验、复制或资源处理需要的原正文。`view_prefix_fork` 和 `last_completed_turn_fork` SHALL 共用这一前缀捕获合同，并适用于新 Thread 与新子会话。系统 MUST 按逻辑成员与 typed 依赖确定读取集合，即使这些正文在物理文件中不连续或位于锚点之后。同 Session 共享前缀的捕获 SHALL 沿「同 Session 的用户子 Thread Fork 默认共享冻结前缀」保护并登记精确冻结选集和必要依赖。

前缀捕获 MUST NOT 读取、hash 或复制无关的 JSONL 正文与 detail，遍历来源 rollout 目录收集未引用文件，或全量备份、复制与审计来源 rollout SQLite 或会话控制库。系统只读取已选定的元数据及必要的 owner、revision、提交边界与完整性事实。暂存文件和跨端制品 SHALL 只包含发布与恢复所需的前缀数据、去重后的依赖和回执；不得先捕获整份来源再裁剪。

预检与捕获 SHALL 按来源身份、有效 membership、冻结 lineage、截止范围或必要依赖定位查询候选。明确指定 view 时直接校验该 view。仅提供 Item 时保留按同一 Thread 下全部已提交有效 membership 选择最新 view 的语义，再验证该 view 的截止点。checkpoint seed、可保留的历史 checkpoint、资源及控制记录查询 MUST 受各自冻结范围约束，不得利用全表枚举或展开无关分支来寻找候选。固定锚点、有效候选和依赖时，SQLite 查询工作量 MUST NOT 随无关历史线性增长。候选共享同一 view 或 channel 时，系统 SHALL 复用同一冻结选集的成员闭合结论。

#### Scenario: 从旧模型回复创建新子会话

- **WHEN** 用户选中早期的最终回复，来源已追加无引用关系的后续消息
- **THEN** 系统完成新子会话发布，回复及必要依赖保留原字节，后续消息的正文没有被读取、校验或复制，来源两个数据库均未整库复制

#### Scenario: 在同一 Turn 的工具结果处 Fork

- **WHEN** 普通模型请求 A 发出工具调用并得到结果，之后同一 Turn 的请求 B 生成回复，用户选择工具结果作为精确切点
- **THEN** 选择 A 的结果只继承截至 A 可见的来源应用及所需依赖。选择 B 的回复才包含 B 实际采用的变化。即使两份完整请求都已退役也能按切点独立续聊，无须复制整份请求、退回其他请求或读取来源当前状态
- **AND** 捕获只等待选定范围及必要依赖提交。等待期间不占用提交所需锁，恢复后核对原视图与锚点。更晚批次已经写入也不得扩展目标选集

#### Scenario: 所选消息依赖物理位置更晚的正文

- **WHEN** 选中前缀的合法 typed 引用指向锚点物理 offset 之后的正文，二者之间存在无关数据
- **THEN** 系统定点捕获该依赖并核验 owner、revision、已提交范围和 length，跳过中间无关正文，依赖不自动进入目标的可见成员或选集

#### Scenario: 跨端精简制品独立于来源完成恢复

- **WHEN** 跨端复制型前缀制品封存后来源 Thread 删除或追加，或目标持有完整冻结制品后来源服务离线，目标第一次发布中断
- **THEN** 原操作沿已捕获的回执从可达的冻结制品恢复，目标发布后可从本地读取历史。若完整制品仍在不可达的远端，仅沿原操作处理不可达状态，禁止补读现行历史或提前发布

#### Scenario: 本地子会话前缀物化时进程退出

- **WHEN** 同一存储 owner 创建子会话，进程在会话可见前退出
- **THEN** 启动恢复将原创建操作结算为中止，释放其资源预留并回收未发布目标。用户可重新发起。若退出时会话已经发布，同一创建请求返回已发布的会话与 Thread

#### Scenario: 固定前缀不随无关历史增长扩大捕获

- **WHEN** 固定锚点、有效候选及必要依赖，增长无关正文、checkpoint、分支和来源会话控制记录，再通过真实 Fork 入口预检及发布
- **THEN** 无关正文读取字节与整库备份次数均为零，SQLite 查询只承担索引定位与固定范围工作，来源暂存和跨端业务数据不包含新增无关数据；完整复制模式仍按其合同保留整个已提交快照

### Requirement: 前缀 Fork 复用同次选点和冻结依赖

同一次来源预检 SHALL 共用一个 rollout 读快照和选点结果生成锚点与资源投影。快捷分支 SHALL 只取该动作需要的事实。空白处预检按其上界规则返回最近合法位置，精确选点遇到冲突时可返回同 view 的安全替代坐标供用户明确重选。实际捕获 SHALL 按原模式复核具体坐标及工具边界。按「Fork item 定位与前缀捕获保持一致」区分调用方观察 revision 与后端冻结 revision，无关尾部追加不得单独导致 Item 前缀捕获失败。已冻结操作 SHALL 核验原 revision、回执及所采用的冻结制品或持久引用。

捕获 SHALL 基于同一冻结范围确定必要依赖。共享封存内容与 checkpoint base/delta 的正文读取、解码、重建与物化 MUST 按唯一冻结对象计，身份由 owner、类型、对象 ID 和版本确定。各引用仍须按自身的身份、版本和用途验证。先作为审计证据遇到、随后被确认为必需正文的对象 SHALL 在同一选集中提升并保留原字节与历史 hash。目标 SHALL 消费已冻结的精确选集及 checkpoint 种子坐标来建立新 head，核验冻结身份、依赖和目标归属。复制型目标物化本地历史，共享前缀目标经持久引用读取历史。目标 MUST NOT 重跑来源选点与闭包计算，或先完整拷贝再裁剪回收。

复制型前缀入口发布前 MUST 核对冻结身份、所需文件、长度和已提交坐标。本地子会话前缀 SHALL 将所选正文和索引直接写入该未发布 Thread 的 `rollout/`，不得为历史建立单独的来源制品、落盘来源 marker 或复制中间 SQLite。跨端 SHALL 按冻结的已提交范围流式传输 JSONL，校验每块位置和总长度。前缀 JSONL 搬运及恢复 SHALL 复用这些边界并省去正文摘要；历史业务 hash、冻结控制及其他依赖仍沿各自合同处理。共享前缀入口在发布前核验原 owner 对冻结选集的提交和保留事实，沿现有读取合同核验所读正文。发现必要依赖缺失或范围不一致时明确失败，沿原操作处理恢复。

#### Scenario: 快捷分支预检复用已验证的截止点

- **WHEN** 用户从最终回复触发快捷分支，后端确定安全截止点并投影本动作所需资源
- **THEN** 同一次预检在同一 rollout revision 直接复用该截止点，保留其工具安全性和资源处理语义，在适用交互预算内返回完整响应

#### Scenario: 长前缀中的多个请求共用封存依赖

- **WHEN** 所选历史增长，多个历史请求和 checkpoint 复用同一封存内容节点或基础状态，目标完成发布并首次打开、续聊
- **THEN** 必要引用核验随引用数增长，共享正文的读取、重建和物化按唯一依赖计。目标直接消费并核验冻结制品或受保护的冻结引用。首屏按历史窗口、首个后续请求按输入预算读取所需正文，均不触发迁延到该阶段的全历史扫描或重算

### Requirement: 跨端 Fork 文件清单可按冻结位置分页

所有跨端 Fork 模式 SHALL 共用与当前操作及制品摘要绑定的冻结文件清单分页。每页直接定位到游标对应的记录，每个分块直接查找文件名对应的清单成员。内联和分块正文只读清单声明的文件与字节范围。每次请求 MUST NOT 重扫制品目录、从头跳过前页条目、通读整份清单或制品以重复校验，或查询当前来源。鉴权、内容校验、单页及分块内存边界和发布恢复仍按现有合同执行。

#### Scenario: 多页制品在传输中断后保持顺序

- **WHEN** 目标拉取多页清单，未发布时传输中断，并以同一捕获回执重试
- **THEN** 同次导入按游标推进，页与分块各自只访问请求范围。未发布暂存按原规则清理，重试可从首个游标重新获取同一冻结清单；目标经校验完整接收后沿原操作发布

### Requirement: 跨 Session copy 必须冻结 source 后再写 target

适用独立副本的 Fork SHALL 在来源端固定精确 thread/view/checkpoint revision、SQLite 一致读取范围、JSONL committed byte 上界、所需正文清单及必要资源引用。source read guard 覆盖来源捕获；直接写入目标的本地子会话前缀在相关历史字节和资源引用均已取得后释放，其他入口在独立制品可用后释放。后续只消费本次输出，不回读当前 source、隔离节点或磁盘扫描补齐。删除先关闭 source 准入时捕获失败；捕获先行时删除等待 guard 释放。同 Session 共享前缀的保留与发布按「同 Session 的用户子 Thread Fork 默认共享冻结前缀」执行。

`full_rollout_copy` 的完整快照 MUST 使用 SQLite 一致快照及分块文件复制。来源持有共享前缀时，捕获 owner 按来源的已提交历史索引和冻结引用读取选中的原字节，写入独立制品及其实际 locator，不能复制祖先整库。两个前缀模式 MUST 按「前缀 Fork 的来源捕获只读所选范围及必要依赖」冻结所需事实和正文。三种模式均不得全量解析历史 JSON、累计全部 item、relations 或 identity mapping，或逐项重算业务 hash。允许分块字节完整性校验。正文内存 MUST 由固定缓冲区和有界批次控制，不随历史正文大小增长；target 第一次历史读取和发送也必须先按索引与输入预算选择，再读取所需正文，不能把全量加载推迟到首次发送。

target 创建/发布与 source gate/guard 阶段 MUST 分离。本地子会话前缀在 source guard 内只写入已经创建且尚未公开的目标 Thread 文件。同 Session 两个 thread 复用同一 Session gate 并按阶段使用，不递归取得两个 gate。跨端由 source owner 导出冻结 artifact、target owner 流式接收并 staging/发布，复用统一 Gateway 路由，不把远端业务库真实路径或数据库连接交给调用端。跨端失败按原 operation 和回执恢复，禁止双端同时持锁或事务。

workspace managed attachment 目录及其原件版本 MUST NOT 进入 source/thread staging 重复复制。仅当统一资源目标处理结果要求 target 保活或导入时，才由附件 owner 建立精确 operation 绑定的 claim/预留；已有独立 workspace 生命周期的可读引用不建立多余 copy claim。claim 在释放 source guard 前完成必要保活，target catalog 发布前不提前授权预留引用。

资源保留/导入必须继续兑现原目录 owner 的 attachment claim/settlement、精确关联及工作副本释放合同：需要 claim 的操作预登记 claim ID/hash 与 publication preimage，状态为非终态 `preparing|published_pending_attachment_commit` 或终态 `committed|aborted|target_deleted`；finalizer 与 target 删除竞争目标 gate。finalizer 先行则完成保留并进入 committed，删除按正常引用释放；删除先行则释放 reserved 或已 committed 的精确 target 引用并进入 target_deleted。未发布失败只释放本 operation 预留。无 claim 的复用不创建 settlement record；不扫描 digest 补 claim，不按 digest 合并目录身份、不复用其它操作 claim、不在非终态 record 下隔离目标、不让恢复复活 target。

#### Scenario: source capture 与删除双顺序

- **WHEN** capture 先取得 source read guard，或删除先关闭 source fence
- **THEN** 前者完成冻结后释放 guard，source 可删除而 target 只读 snapshot；后者明确失败且零可见目标，不从隔离节点补读

#### Scenario: 源并发追加不污染快照

- **WHEN** source 在冻结 SQLite revision 和 committed offsets 后新增 item 或切换 view
- **THEN** target 只消费原冻结范围；数据库、JSONL 和 detail 不混用不同修订，旧 bytes/hash 不变

#### Scenario: 磁盘快照复制与后继读取有界

- **WHEN** 对已提交历史进行完整复制、删除独立 source 并在 target 读取历史及发送新消息
- **THEN** 复制使用固定缓冲和有界批次，无全量 JSON 解析、item/relations 累积或逐项 remap；历史字节/hash 保持，后继读取和首次请求按索引与输入预算选择正文，失败 staging 可定点删除；验收不设固定数据体积或专门的大数据峰值内存门

#### Scenario: 复用附件不复制字节且不留保活空窗

- **WHEN** 同工作区 target 复用已有 managed attachment 目录，source 的精确 Thread 关联随后释放，工作副本释放与 target 发布并发
- **THEN** 原目录 owner 复用稳定目录身份，按其锁、占用及 claim 事实建立精确目标关联或必要保活；预留不提前授权，删除/恢复仅结算本操作关联与 claim，不按 digest 合并目录或从 live 内容补造过去版本

#### Scenario: 跨端中断与目标删除按原回执收敛

- **WHEN** 远端传输中断、发布响应丢失，或资源 finalizer 与 target 删除竞争
- **THEN** 未发布 staging 清理；已发布目标按既有 operation 查询真实结果，删除先行时释放精确预留且不得复活；无双端 gate/事务，无本地同名目标回退
