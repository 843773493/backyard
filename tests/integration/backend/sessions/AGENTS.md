# 目录用途

存放 Session、Job、模型协议和配置迁移之间的集成测试。

`tool_discovery/` 验证目录发布、调用冻结和搜索结果物化；`test_tool_definition_recovery.py` 通过真实 Runner 验证压缩、旧目录回收、分支和回退。

## 可修改内容

- 真实后端进程配合本地模型协议桩的 Session 流程测试。
- Session 创建、重试和上下文迁移的跨模块测试。
- 基于固定 model_stream cassette 的真实摘要候选采用场景。

## 不可修改内容

- 单个 Session service 的单元测试。
- 使用真实外部 Provider 的验收 E2E。

## 规范

- 每个测试文件使用独立模型端口、后端端口和工作区。
- 模型桩必须校验请求协议和认证信息，并保留可审计请求状态。
- 只验证会话目录、catalog 或生命周期 owner 的测试用 `prepare_test_workspace(..., template_items=())` 创建独立空工作区；确实读取工作区文件或配置时才通过 `template_items` 复制所需 fixture 项，避免无关文件 I/O。
