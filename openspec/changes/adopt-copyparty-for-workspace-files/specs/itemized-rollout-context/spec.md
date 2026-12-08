## MODIFIED Requirements

### Requirement: 文件树必须精确失效与权威收敛，Gateway 导航必须接入同一意图协议

右侧文件树 MUST 保持对象级替换与精确子树失效，MUST NOT 退回全量重载；Gateway 工作区导航的集合成员mutation只有在tasks10.1判定该面需改造时，MUST接入本change已冻结的同一意图协议核心（唯一 `client_operation_id`、同分区有序 `client_sequence`、durable acceptance 不等于完成、按 ID 查询操作状态、迟到重放返回原终态、同 key 异 preimage 冲突），MUST NOT另立第二套协议语义。未有该面独立开工证据时按10.7登记不实施，不借文件树或Session catalog的判定开工。

协议核心是共享语义，**operation 记录、执行 worker、事件通道与唯一键空间由该集合的权威 owner 各自实例化**：工作区目录的 owner 是工作区后端（`NavigationMutationRecord`）；Gateway 工作区导航的 owner 是 Gateway 控制面自身（MUST NOT 被读成「Gateway 不许接管自有导航」）。文件树是否引入异步受理，**由量化前置决定**（见 tasks §10.4b）：量化证明无瓶颈时 MUST NOT 引入，MUST NOT 以「一致性更好」为由先行实现。量化结果未达到开工条件时也 MUST NOT 默认引入，SHALL 按 10.4b/10.7 具名登记本轮不实施及证据原因，不将其伪称为已验证无瓶颈；精确失效、单目录替换和权威增量义务持续有效。

Gateway 导航的幂等唯一键 SHALL 为 `(owner_scope, actor, client_operation_id)`；`owner_scope` SHALL 由认证路由所在 Gateway 的持久 `gateway_id` 与固定集合名 `workspace_navigation` 组成，不包含工作区 ID、激活目标、连接 ID 或 channel epoch，actor SHALL 单独取认证主体，不信任客户端自报归属。工作区后端的 `(gateway_id, workspace_id, actor, client_operation_id)` 是另一 owner 实例的唯一键空间，不得混用。Gateway 导航 operation 表 SHALL 与工作区 `NavigationMutationRecord` 逐项对应意图身份、preimage、client/queue 顺序、依赖、状态、receipt revision、终态结果/错误和事件提交义务；集合目标与归属字段由本 owner 实例化，MUST NOT 定义第二套状态机或复用 config 域记录代替导航 operation。此定义不代替 Gateway 导航的独立量化开工门。

文件树的影响面 MUST 用精确子树失效（丢弃该路径及其后代缓存并中止在途请求）表达，MUST NOT 以把全部已展开目录标记为过期再逐个重载的方式作为成功路径。文件变更事件流 MUST 接成权威增量修正通道，使外部变更（Agent、终端）驱动树增量更新，与本地乐观投影形成收敛闭环。

当原tasks10.4b分支①成立时，文件owner MUST按design9.2.2a统一目录索引、持久operation与恢复worker，目录观察revision由当前工作区后端发布并经目录列表、操作结果及共享实时事件携带；MUST NOT借Session catalog revision或前端自证。真实文件系统保留文件事实，目录索引 MUST NOT隐式注册逐文件长期身份或上下文快照。目录分页绑定目录revision，外部变更按同owner观察发布。create/paste/copy MUST 共用原 202 意图协议；普通上传沿同一文件 owner 的记录、依赖和发布合同，接收阶段及完成 payload 的核实按 `workspace-file-transfer` 执行，切换后退役原 multipart 接收路径。正文 PUT 的 expected_revision 合同保留；文件管理的删除、重命名和移动沿原持久 operation 与目录 revision；传输不另建这些操作的执行链。

沿用 202 的文件 operation MUST 固定workspace/scope/root及规范path，以真实目标path及源/目标祖先链确定同目标冲突和因果依赖；未接受client_ref与accepted后的`created_by_operation_id + relative_child_path`不得冒充稳定文件ID。worker MUST执行时校验受影响目录版本与路径事实，外部冲突明确失败，不对无关目录做全局CAS。旧上传已受理操作按原 202 语义使用其已保存的完整 payload 与清单。新普通上传先返回有限接收回执，只有完整内容经核实且具备持久恢复证明才进入发布队列，恢复用原操作和暂存证据。原local-token认证scope和稳定actor由现有认证owner提供，传输选项不得成为免认证合同。202丢失、同ID重试和异preimage冲突遵循既有意图协议。

文件系统副作用与SQLite记录 MUST有本operation的恢复证明，MUST NOT伪称跨介质原子；多文件失败 MUST明确报告已发布部分及未知效果，不能伪报全部未执行/回滚或盲重放。terminal结果、目录revision与事件由唯一文件owner发布；成功terminal的查询和事件 MUST携带与同次目录键/revision配对的受影响父目录有界分页快照，使前端直接替换该目录，MUST NOT只给版本再要求成功路径GET目录。迟到结果 MUST NOT覆盖更新的权威版本，MUST NOT返回整树快照。恢复只核原operation的目标与暂存，不扫盘重建另一套事实。原 202 路径仍以 design9.2.2a 细化。普通上传的发布仍满足本段的目录与恢复义务，接收和控制以 `workspace-file-transfer` 的约束为准。

#### Scenario: 沿用 202 的文件集合操作受理后重开
- **WHEN** 文件操作返回原 202 后进程退出，或受理响应丢失且浏览器重开
- **THEN** 同operation ID查询或重试返回原受理/终态，worker按持久路径和payload清单恢复，前端仍显示pending直到权威terminal；不得改投当前激活工作区或重复写入

#### Scenario: 上传失败保留真实效果
- **WHEN** 多文件上传在接收回执前失败，或进入发布队列后部分文件已发布而下一发布失败
- **THEN** 前者不得回报已建立任务或 payload 已持久准备；后者报告原operation的已发布部分和待核实效果，并按原证明恢复或明确失败，不伪报完整回滚，不覆盖其它客户端新文件

#### Scenario: 新增文件只失效受影响子树
- **WHEN** 用户在已展开的目录树中新建一个文件
- **THEN** 成功结果仅替换包含该文件的目录，后续成功路径目录GET为零，其它已展开与未受影响cold目录的缓存和凭证不变；进入202分支后使用同owner terminal的配对目录快照，MUST NOT 重载全部已展开目录。意图所需目标无权威基线时可在受理前按需读取该目标，MUST NOT为了补版本重读已有权威基线

#### Scenario: 文件树无瓶颈时不引入异步受理
- **WHEN** 文件树的完整量化按tasks10.4b原顺序判定命中无瓶颈分支②的全部条件（含分支①各开工条件均不成立）
- **THEN** 文件树 MUST NOT 引入异步受理，只保留对象级替换、精确子树失效与事件增量收敛，MUST NOT 为「统一协议」而增加未证实的复杂度

#### Scenario: 外部变更经权威增量收敛
- **WHEN** Agent 或终端在树外部修改了文件，事件通道送达批量变更
- **THEN** 前端按该增量修正对应目录的投影，MUST NOT 依赖全量重载来体现该变更

#### Scenario: 已进入意图协议的集合型 mutation 不得绕开核心
- **WHEN** 为已进入意图协议的会话目录树/Gateway工作区导航新增成员写操作，或文件树按量化前置进入异步受理分支后新增成员写操作
- **THEN** 该操作 MUST 接入同一协议核心，MUST NOT 定义冲突语义；operation 记录与 worker 由该集合的权威 owner 实例化，MUST NOT 保留绕开幂等与终态语法的同步直接写入通道。文件树未进入异步受理分支时仍遵守单目录替换、精确子树失效与权威事件增量，MUST NOT 因本 Scenario 新增异步机制
