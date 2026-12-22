## MODIFIED Requirements

### Requirement: Session 集合与 Thread 创建目标必须有正式领域 URI

统一寻址 owner SHALL 在既有 `session` kind 登记 Workspace Session 集合根 `backyard://{gateway_authority?}/workspace/{workspace_id}/resources/session`、单 Session `.../resources/session/{session_id}` 和精确 Thread `.../resources/session/{session_id}/threads/{thread_id}`。集合根、Session和Thread均为domain_object，尾段仅按登记的领域模板校验，不允许猜测其私有文件树。集合根只表示工作区会话容器，不以虚构Session ID占位；导航父节点或parent thread以并列结构化引用传递。

URI的位置、revision/view/anchor的并列字段及ResourceIdentity职责 MUST 保持原合同。集合、Session和Thread分别从权威workspace/catalog/thread owner取得身份和允许操作；Thread ID必须属于URI中的Session。目标创建使用容器URI与 `new_session_main|new_child_thread` 意图，创建完成返回真实新Thread URI；不能将未创建对象的猜测地址作为已存在资源。对 fork 的 `new_child_thread`，目标 URI 若含已存在 Thread ID，只校验并定位该 Thread 所属 Session；它 MUST NOT 建立新 Thread 的 parent-thread 关系。来源 Thread 仍由独立 source URI 固定，source lineage 与目标导航/Thread parent 关系分离；不得从 source 或 target URI 推断 parent-thread。

Thread 通信、活动查询、等待和撤回 SHALL 消费同一正式 Thread URI。精确地址由原 Workspace 核对归属，具体操作仍由对应 owner 授权；通信授权不授予 fork、文件或目录操作。所有模板构造、解析及跨端路由 MUST 迁齐后删除fork专属URI拼接/解析，不提供旧字符串alias。

#### Scenario: 容器和已存在 Thread 定位不同

- **WHEN** 用户选择工作区新Session main、已有Session的新child或一个已存在的source child
- **THEN** 分别使用集合根、Session容器及完整Thread URI；集合根不制造Session ID，Thread必须由catalog核归属，创建后返回真实目标URI

#### Scenario: Thread URI 不开启文件导航或通信权限

- **WHEN** 对Thread URI追加猜测的SQLite路径，或拿已有通信grant请求fork
- **THEN** owner按模板/操作授权拒绝，不打开私有存储、不把地址可解析视为执行授权

#### Scenario: 规范 URI 指向授权子 Thread

- **WHEN** 工具持有远端子 Thread 的正式 URI，并取得对应发送权限
- **THEN** 接收端验证 URI 中的 Gateway／Workspace／Session／Thread 并精确定位，收到不存在或错误归属时直接拒绝，不改投 Session 的主 Thread
