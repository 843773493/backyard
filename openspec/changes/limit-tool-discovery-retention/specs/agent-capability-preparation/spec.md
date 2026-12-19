## MODIFIED Requirements

### Requirement: 来源定义与 Thread 上下文状态必须沿原权威读取

当前配置／工具／Skill 定义 SHALL 读取原来源 owner；精确 Thread 的 tracking、观察版本、已应用版本和选择次序 SHALL 读取原持久控制状态；实际发送过的上下文 SHALL 读取原封存请求／历史投影。CSM SHALL 保持原来源生命周期协调职责，不承担全项目目录、文件发现或第二持久化 owner。读取 MUST NOT 因查看状态构造新的 CSM、重算待提交 delta、注册来源或推进 applied；内存中尚未被原 owner 发布的状态不得被查询层猜测为已持久事实。

#### Scenario: Skill 当前版本新于 Thread 已应用版本
- **WHEN** 来源目录已有新版本而某 Thread 尚未封存应用
- **THEN** 来源查询返回当前版本，Thread 状态／历史查询返回原观察或已应用事实，二者不互相覆盖；不能因内容 revision 相同就忽略尚未应用的来源选择次序

#### Scenario: 读取旧工具搜索结果
- **WHEN** 管理目录已更新而 Thread 历史中仍有先前的搜索结果
- **THEN** 旧搜索结果按原 canonical 工具历史读取，不重新注入定义。新搜索读取本次调用的冻结目录，不登记单独的 CSM 来源

#### Scenario: 显式停止 Skill 追踪
- **WHEN** 用户通过已有受信控制入口停止一个真实 Thread 的 Skill 追踪
- **THEN** 原控制准入后仍复用同一 CSM mutation 和原持久端口，允许必要的轻量状态恢复，不 acquire Agent 或编译图，也不在查询层实现另一套修改逻辑
