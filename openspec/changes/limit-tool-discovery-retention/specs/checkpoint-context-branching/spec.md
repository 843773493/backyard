## ADDED Requirements

### Requirement: 独立前缀 Fork 只为完整请求复制资源激活快照

独立前缀 Fork SHALL 按普通工具调用和结果合同选取 `search_tools` 和 `skill_load` 历史。资源激活选集 SHALL 从切点内仍可复用的最后一份完整请求及其实际依赖取得。历史工具结果 MUST NOT 额外携带原调用的资源激活快照。目标的新调用使用目标 Workspace 的本次冻结目录。

#### Scenario: 从曾经搜索工具的历史分支

- **WHEN** 源 Thread 的旧搜索目录已经回收，用户从该次搜索之后的历史创建独立分支
- **THEN** 目标按原切点发布，普通搜索结果可按历史读取；目标不复制旧激活快照，续聊使用目标的本次目录
