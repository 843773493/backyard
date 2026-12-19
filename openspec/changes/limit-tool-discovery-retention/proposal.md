## Why

搜索工具的历史结果目前会让旧资源激活快照一直保留，并使普通续聊、压缩和独立 Fork 重新读取旧目录。扩展执行已经能按本次调用绑定直接定位工具，持久保留这批旧目录不是执行的必要条件。

## What Changes

- 工具搜索沿普通工具路径交付正文或大输出引用。移除按历史搜索结果恢复、校验及复制旧定义的特殊路径。
- Skill 当前版本及待封存版本由原上下文来源协调。普通历史调用回执不延长激活快照寿命。
- 同一 Thread 的资源激活快照复用相同正文，保留各 Turn 的版本和引用。
- 独立前缀 Fork 不追溯搜索结果对应的旧目录，目标继续使用已选择的历史与自身目录。

## Capabilities

### New Capabilities

### Modified Capabilities

- `task-oriented-tool-discovery` 定义搜索的冻结调用范围与普通历史语义。
- `agent-capability-preparation` 移除特殊的发现定义冷恢复。
- `context-injection-lifecycle` 限定 Skill 加载对资源激活的持久保留范围。
- `checkpoint-context-branching` 去掉独立 Fork 对历史搜索目录的物化依赖。

## Impact

Workspace 请求组装、资源激活维护和前缀 Fork 选集。工具输入、输出结构和在途调用绑定继续沿原公开合同。
