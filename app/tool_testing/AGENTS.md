# 目录用途

`app/tool_testing/` 是模型工具能力测试的独立功能模块，负责测试用例协议、注册、异步运行和可读结果持久化。

## 职责树

```text
app/tool_testing/
├── definitions.py       用例协议、模型调用输入和评估结果
├── registry.py          按工具名登记和查询用例
├── sandbox.py           attempt 内文件访问边界与安全发布
├── service.py           provider/用例调度、运行状态和并发控制
├── model_invocation.py  单次工具调用探测、交换记录和短暂错误重试
├── store.py             run 摘要与按尝试身份保存的 JSON 证据
└── cases/
    ├── apply_patch_case.py  apply_patch 场景准备与结果评估
    └── edit_file_case.py    edit_file 场景准备与结果评估
```

主链路由 `service.py` 取得 `registry.py` 中的用例，调用用例准备独立 attempt，交给
`model_invocation.py` 驱动模型发起真实工具调用，再由用例评估并通过 `store.py` 保存结果。
新增工具场景放在 `cases/` 并实现 `definitions.py` 中的协议；模型调度与持久化仍由各自 owner
负责，避免每个场景复制一套 provider 或结果写入逻辑。

# 可修改内容

- 可以新增工具测试用例、注册规则、运行编排和结果存储实现。
- 可以扩展模型并发策略、指标和测试工作区准备流程。

# 不可修改内容

- 不在这里实现 FastAPI 路由或前端展示。
- 不把正常 Agent 会话执行流程复刻到测试运行器中。
- 不把 API key 或工作区绝对路径硬编码到测试用例。

# 规范

- 每个模型的测试必须串行，不同模型可以并发。
- 测试产物必须写入当前工作区 `.boxteam/tool_tests/`。
- 运行详情继续读取原 `run.json` 摘要。工作目录和请求、响应、结果证据位于 `<tool>/<run_id>/<attempt_id>/`，跟随该工具原运行的保留周期。
- `sandbox.py` 仅向本次 attempt 的普通文件授予能力，复用正式文件解析和文本发布；父目录、兄弟 attempt、越界符号链接和 attempt 内 `.boxteam` 不公开，普通文件入口的私有树保护不变。
- 用例失败必须记录明确原因，不得把异常转换成成功。
- 失败状态与持久结果共用阶段、异常类别及系统错误码合同；原异常及原因链只进关联请求 ID 的诊断，不复制到模型交换错误或普通 API。保持调用计数、既有重试策略与成功结果正文，失败工具回执不能再通过 `tool_result` 旁路落盘。
- 存储访问失败沿同一合同报告原操作阶段，保留原生异常类别、系统错误码与直接 cause；读写、清理与格式损坏不伪报成功。JSON 默认转换不得把 Path 隐式保存为真实路径引用。

