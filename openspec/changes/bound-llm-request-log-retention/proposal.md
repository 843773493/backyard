## Why

LLM 请求日志目前按 Session 共用 128 条和 64 MiB 的额度。长对话会持续写入完整诊断记录，同一 Session 内的 Thread、普通对话和派生任务还会相互挤占留存额度。

## What Changes

- 将留存配置放到 Workspace 的 `settings.workspace.logging.llm_requests.retention`。安装发行默认每组最多 1 条、1 MiB，源码开发模板默认每组最多 128 条、64 MiB。用户可在 Workbench「日志与遥测 → 产品日志与保留」修改并热应用。
- 按实际 Thread 和模型调用用途分别留存。普通对话、压缩、会话命名、持久任务检查、持久任务历史处理、记忆提取和通用派生各有额度，派生任务类型可单独覆盖额度。删除子 Thread 时由原删除流程回收可明确归属该 Thread 的请求日志。
- 轮转只读取本组的索引元数据。摘要列表支持活跃 Session 续页，正文搜索的范围预算从工作区目录发现开始计算。现有按模型调用定位只读取目标记录，日志淘汰后明确反馈原记录已无法打开。
- **BREAKING** Session 请求日志摘要接口改为有界分页响应，同次迁移 Workbench 和仓库内的接口消费者。单条详情、搜索命中和指定模型调用的定位入口保留。
- Request、Response 与 Upstream 诊断正文继续随 Session 落盘。聊天历史、最新 CSM 请求恢复与缓存前缀、崩溃恢复、压缩、Fork 使用各自现有业务存储。

## Capabilities

### New Capabilities

### Modified Capabilities

- `product-runtime-logging` 增加 Workspace 请求日志配额、配置热应用、窗口归属和旧记录接入合同，调整有界搜索及原记录定位。

## Impact

- Workspace JSONC 内置默认、开发模板、schema、配置 owner 以及 Workbench 日志设置。
- 模型调用日志写入、压缩与派生用途传递、Session 请求日志索引、搜索和查看详情。Gateway 继续沿原工作区路由转发诊断并管理自身进程日志。
- 升级后的旧日志按已知来源接入同一索引，现有日志文件名与定位合同继续适用。
