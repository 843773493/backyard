## MODIFIED Requirements

### Requirement: 附件目录与历史冻结输入必须由原 owner 分工保存

上传正文 SHALL 由 `managed-attachment-directories` 定义的工作区目录 owner 保存，每次独立上传拥有稳定目录身份、冻结 UTC 日期和受检 locator；相同 digest 只证明具体文件字节一致，MUST NOT 合并可变目录或复活已明确删除的身份；释放工作副本后按原身份重建不属于复活。目录 catalog 是原件版本／来源、工作副本、预览、精确 Thread 关联、ingest/fork claim、必要保留承诺及待处理／释放／重建可用性的唯一权威；canonical item、模型、API 和跨端传输中的资源关联 MUST 使用规范 URI；正文、展示和诊断按统一 URI owner 的字段职责保留原生信息，不建立第二定位关系。文件 child、访问授权和旧历史来源解析分别消费唯一 URI owner 及原附件 owner，不从 digest 猜测消费 Thread 或跨端 alias。

上传 SHALL 先冻结消息 ID，在 topology shared → 单 Session gate 内核对 catalog、Thread 与 lifecycle generation 并建立原 durable attachment pin，再以稳定 operation identity 建立目录 ingest，冻结 pin/preimage、独立目录身份、staging 和最终 locator。正文写入与 durability 由原 holder 保护，在 Session gate 外完成；发布前重新取得短 gate，核对原 pin/fence/Thread，在同一附件 catalog 事务发布目录、文件版本、关联和 ingest。pin 与附件 catalog 是显式跨库 saga，MUST NOT 假设两个 SQLite 原子提交；同 operation 不同输入冲突，旧终态 intent 不重开，未登记文件不扫盘吸收。

正文发布 MUST NOT 提前结清 pin。普通用户或非用户任务 acceptance、Thread 引导的 canonical 接收、或有附件的纯通知来源提交后，才由相应 canonical owner 核对精确使用事实并结算原 pin。纯通知不创建对话准入。轮内引导依靠 canonical 接收及采用关系核验附件；作为新轮根消费时才产生本轮准入。普通执行列表缺项不能证明附件没有被接受。恢复先确认原上传 holder 已排空，定点核对原消息、ingest 与 fork 保活。未接受的失败消息只释放其精确关联，不释放同 Thread 其它已接受输入；已接受但 pin 未结算的窗口必须保留目录及相应已提交引用，旧 fencing token 不得再次结算。Session/Thread 删除关闭准入后，排空已有 writer，按冻结操作与 locator 收敛 pin/ingest，不能向已删除 owner 补挂引用。锁序仍为 topology → 至多一个 Session gate → 至多一个 SQLite 写事务，不能跨正文 I/O、网络或模型持有 Session gate。

fork SHALL 复用原 journal/claim/publication 与 copy operation holder：同工作区复用目录身份并建立目标关联，跨工作区只导入冻结 manifest 和已核验文件，经既有 files/chunk 传输。capture 后不得读取 live 目录补造过去版本；失败、取消与目标删除须等待原 writer 退出并只结算本次 claim/关联，迟到回执不能复活目标。旧 v2 snapshot、canonical 原始身份与 hash 保持原文，schema 3 仅作显式离线迁移输入，不保留线上 blob writer、owner-ref 双读或 digest claim 回退。

最后 Thread 关联实际解除后，原附件 owner SHALL 在无 queued 输入、有效 fork claim、经核实处理进程或其它有效占用时，对照初始可重建基线检查目录：用户新增、修改或删除的文件／处理结果存在时保留现有目录，不自动到期；未修改且目标端原件版本可靠时释放物理工作副本，保留原身份、URI、原件版本及历史依赖。自动预览和单纯读取不算修改，原有处理结果不因下次无新增写入而丢失，明确删除结果回到基线后可释放。runtime 关联包含 tracker 实例和 generation，旧代释放不能移除新代关联。关联、operation、释放与重建 SHALL 沿原目录锁及占用事实互斥结算；访问／Shell／fork 沿原 owner 按原 URI 重建，不访问当前源文件补原件。失败保留目录及原因，待处理和释放／重建中断由原 catalog 定点恢复，不增加队列、lease 或周期 GC。schema 4 和既有 schema 3 离线转换及旧明确保留承诺按附件 owner 的新版迁移合同处理。checkpoint/assembly 的精确输入版本仍归原 immutable asset/version owner，MUST 从冻结内容重建并核对 request_hash，释放工作副本不能删除其依赖或改变历史身份。

#### Scenario: 相同正文独立上传

- **WHEN** 两次独立上传的原件字节相同，或发生在 UTC 日期边界两侧
- **THEN** 两次上传分别冻结独立目录身份和自己的日期；同 operation 重试复用原目录，其它上传不共享可变派生区或合并关联

#### Scenario: 正文已发布但消息尚未接受时崩溃

- **WHEN** 目录与关联已发布，消息尚未接受，随后原上传进程退出
- **THEN** pin 保持非终态，恢复按原消息和 ingest 定点释放失败关联并结算 pin，不改变同 Thread 已接受输入或其它目录

#### Scenario: 消息已接受但 pin 尚未结算时崩溃

- **WHEN** canonical 接受事务已提交，进程在 pin active 或 settling 状态退出
- **THEN** 恢复核对原消息与附件使用事实后结算原 pin并保留 queued 目录；旧 fencing token 失效，正文/索引冲突明确拒绝

#### Scenario: 目录 durable 后、catalog 发布前崩溃

- **WHEN** 进程完成原 ingest 指定目录的原子发布和 durability，但尚未提交 catalog 可见性
- **THEN** reader 与 canonical writer 不得看见半成品；恢复确认 holder 已排空后沿冻结 locator 终止未发布 ingest，不扫描或改写其它上传

#### Scenario: 上传与 Session 删除竞态

- **WHEN** 上传取得原 pin 后，与 Session deleting 竞争同一短 gate
- **THEN** 删除先行则目录关联发布明确拒绝；上传先行则删除排空该操作并结算精确关联、ingest 与 pin后才隔离 Session，旧 writer 不能补挂关联

#### Scenario: 工作副本释放后重开与历史请求均保持原身份

- **WHEN** 无修改且无有效占用的附件工作副本已释放，用户按原 URI 重开，保留的 assembly/checkpoint 仍引用过去输入
- **THEN** 原附件 owner 从可靠原件版本重建相同目录身份和原字节；历史请求独立从当时冻结正文重建且 request_hash 不变。原件真实缺失或损坏明确失败，不读当前文件补洞，不将工作副本释放当成身份删除

#### Scenario: 引导已接受但附件 pin 尚未结算

- **WHEN** 带附件的引导已由原 canonical 接收事务提交，进程在结算上传 pin 前退出
- **THEN** 原恢复入口按精确消息和接收引用认定已接受并结算原 pin，保留历史及封存依赖；即使该输入随后为 not_applied，也仍按原输入的接受事实保留附件，不把结算 pin 当成创建普通 acceptance 或附件副本的入口

## ADDED Requirements

### Requirement: 引导输入按实际采用关系留存

同轮采用的用户引导 SHALL 各自成为目标 Turn／execution 的非 root `user_input`，保留原消息／操作、真实作用域、有序附件和应用关系；作为新轮启动时则沿同一输入身份成为该轮 root，不复制正文或伪造旧轮成员。旧版已核实的首次采用证据保留原来源、目标、封存字节和历史权限。Turn 原 root、原已封存 assembly、历史 item 和 hash 不因后来输入改变。

候选准备不得把未应用输入提前发布进有效选集；尚未应用、撤回或失败的引导不得泄漏到后续请求、显式恢复或 fork。成功封存 SHALL 对实际使用的每条引导保存精确关系、独立 Item 和消费次序；校验目标、选中前缀及有效选集，不以物理写入顺序、仅历史可见、预算省略或 backing-only 冒充应用。多个有序输入可关联同一次模型请求，但不能用拼接后的单条指针替代。首次应用和队列结算沿同一原持久事实对账；只有权威 seal 提交后才具有应用关系。应用已提交但外部派发未知或失败时，单独保留真实模型结果，不回滚队列、不重复创建 Item，也不改投后继执行。

#### Scenario: 首次封存保存多条独立应用关系
- **WHEN** B 开启新轮，独立引导 C/D 在合法边界进入第一次封存
- **THEN** B 仍是唯一 root，C/D 为独立用户 Item 并各指向首次采用它们的同一个 assembly；有序选集与历史均为 B/C/D

#### Scenario: 接收或封存后立即重启
- **WHEN** 重启前 C 已作为独立引导受理但未采用，或 C 已在封存中成功采用但客户端尚未看到回执
- **THEN** 前者按原引导顺序恢复并按真实边界消费；后者按原封存关系对账，不重新入队、不生成重复 Item、不改绑下一轮

#### Scenario: 原请求被废弃后重取候选
- **WHEN** 引导候选 C 在封存前被撤回，合法的其它成员仍匹配
- **THEN** 未发候选计划失效，重新准备只使用仍合法且顺序正确的输入；C 不进入新 Provider 请求或后续 fork

#### Scenario: 请求已封存未派发，或用户从此前历史派生
- **WHEN** C 首次采用后后端在 Provider 派发前退出，或另一客户端从 C 生效前的历史切点 fork／replay
- **THEN** 恢复只按原封存事实和派发状态对账，同一输入不再作为待采用。较早切点不会带入尚未采用的引导；包含 C 的历史可继承原 Item 和采用证据，不复制源 Thread 活动队列或 claim

### Requirement: 引导及历史部分输出遵守已记录的工具边界

引导 MUST 保持已准入的工具批次。模型调用被显式用户引导结束时，未采用的截断输出 SHALL 保留 partial item、权限、状态、载荷和 hash，后续 Provider 请求、显式恢复和 Fork 沿原 view／assembly 只排除未采用部分。已采用声明、必要协议上下文和配对按原选集保留，Fork 不继承源执行待办。真正的停止、取消和请求失败按各自规则结算；未完成的工具参数不能成为可执行调用或伪造结果，已准入的批次按原规则结算成对记录。

#### Scenario: 模型流进行中接收 Thread 引导
- **WHEN** 用户引导被受理，而当前请求仍在流式输出
- **THEN** 显式用户引导结束原调用，并在当前 Turn 的替换请求中按合法前缀采用；未采用的部分输出只供历史展示，已经采用的工具沿原身份结清后再交付配对

#### Scenario: 历史含旧版截断或真实停止
- **WHEN** 读取已核实的旧版已提交截断输出，或现行独立停止终止一个未闭合的模型调用
- **THEN** 按原边界保留真实历史结果，后续发送不复用被排除的部分输出或未完成调用

## REMOVED Requirements

### Requirement: Steer 输入必须作为原执行的非 root 用户输入留存

**Reason** 旧条款名称指向已退役的投递行为。

**Migration** 采用「引导输入按实际采用关系留存」的合同。

### Requirement: Steer 截断输出不得破坏后续工具协议

**Reason** 旧条款名称指向已退役的投递行为。

**Migration** 采用「引导及历史部分输出遵守已记录的工具边界」的合同。
