# app/agents/providers/

## 目录用途

`app/agents/providers/` 存放 LangChain `BaseChatModel` 包装层。OpenAI Chat Completions 走 LiteLLM `completion/acompletion`，Anthropic Messages 直发封存正文并复用 LiteLLM 传输与响应解析，OpenAI Responses API 走 LiteLLM `responses/aresponses`；本目录负责把各模型输出统一成经过 `message_content_schema.py` 校验的 **LangChain 有序 content blocks**，供 `app/services/orchestration/agent_execution_service` 通过 SSE 推送给前端、并写入 LangGraph checkpoint 用于多轮对话。

本目录是"接入新模型"的入口：所有 provider 实现 + 它们的格式自检工具都在这里。

## 可修改内容

- **新增 provider 行为**：优先扩展 `litellm_chat.py` 中的配置映射或 content block 规范化逻辑；只有 LiteLLM 无法覆盖时，才新增 `BaseChatModel` 包装类。
- **新增 fixture / check 项**：在 `_format_check.py` 中追加 StreamFixture 子类或 `check_*` 纯函数；`ALL_CHECKS` 列表里登记新的检查项。
- **修正 `_format_check.py` 的判定逻辑**：当发现新场景下现有规则误判时，可调整检查函数；调整时必须同时更新 `tests/unit/agents/providers/test_provider_format_check.py` 的正反例。
- **`__init__.py`**：可加入 provider 类的 re-export 方便外部 import。

## 不可修改内容

- **统一格式契约的语义**（见 `_format_check.py`）：
  - `ChatGenerationChunk.message` 必须是 `AIMessageChunk`，**不允许**是裸字符串。
  - 最终可持久化的 `AIMessage.content` 是有序 block 数组。LiteLLM 的 `reasoning_content` 和 `reasoning_items` 分别放在同名 carrier block 中；`text`、`thinking`、`redacted_thinking` 和 provider 支持的媒体块直接整体复制。Responses reasoning item 保留在 `reasoning_items` carrier 内（包括未知 provider 扩展），不再套 `litellm_payload` 或 `extras.response_item`。
  - 流式合并阶段可以临时使用 `part_*`、`index` 和 `extras` 保存增量身份；消息进入 checkpoint 前必须由 canonicalizer 删除这些运行时字段，并恢复有序 carrier/provider blocks。
  - 不允许把流式分类写入 `additional_kwargs["kind"]` / `additional_kwargs["phase"]`；工具调用必须放入 `AIMessage.tool_calls`。
  - `tool_call_chunks` 必须含 `name` / `args` / `id` 至少一项。
  - 任何变更必须同步更新 `_format_check.py` 和 provider 测试，不能通过放宽检查掩盖格式错误。
- **`agent_execution_service` 的事件名 / payload schema**（依赖上述契约反推）。
- **现有 fixture 的预期行为**（`ReasoningOnlyFixture` 等）：如果发现 fixture 自身有 bug，应同时修复 provider 实现和 fixture，**不**通过修改 fixture 跳过检查来掩盖问题。

## 规范

### 1. 每个 provider 必须实现 `self_check()`

参考 `litellm_chat.py` 的实现模式：构造若干 `build_stream(scenario)` fixture 模拟后端输出，跑 `validate_provider_format(self)` 拿 `FormatCheckResult`。在测试里写：

```python
def test_xxx_provider_format():
    provider = BackyardLiteLLMChatModel(...)
    result = provider.self_check()
    assert result.all_passed, result.report()
```

### 2. 失败时必须可读

`_format_check.py` 中每条 `check_*` 的 `remediation` 字段必须给出**可执行的修复提示**（具体到改哪个字段、什么值），失败时新人 30 秒内能定位。

### 3. 不要 hardcode 模型名 / API key

`api_key` / `api_base` / `model` 都走构造参数；测试里用 `example.com` 之类占位即可。

### 4. 历史消息只在所属请求生成边界投影

最终正文由 `wire_finalize.py` 组装，Chat 历史消息的 role、媒体和 reasoning 映射统一由 `chat_history_projection.py` 实现。正式 Agent 直接消费本次封存的最终正文；封存作用域完整核对正文和引用，发送时只核对当前参数、profile 与执行归属，不重建历史或重复计算全文摘要。Anthropic Messages 正文经 `runtime/anthropic_messages.py` 直接进入 LiteLLM 的 HTTP 传输与响应解析，不再交回 Chat 输入转换。显式非 Agent 模型测试在发送前生成一次正文，也使用同一发送入口；`_convert_messages_to_dicts` 供历史格式自检复用。`_format_check.check_history_messages_accepted` 覆盖消息转换合同。

### 5. 工具结果媒体必须经过 `project_tool_message_content`

`read_file` 等工具会按扩展名把图片以 `image`/`image_url` block 返回。工具结果进入请求前，**必须**经过 `project_tool_message_content`，按目标 provider 的 `image_input` 能力决定透传还是降级为文本占位符；不要把媒体 block 直接交给 ChatLiteLLM 的 `_convert_message_to_dict`，它会无条件转成 `image_url`，部分兼容后端会直接拒绝请求。

- Chat Completions 路径：图片按能力决定是否采用占位符；保留的标准媒体经官方编码，在连续工具结果组之后按原调用 ID 投影为明确标注的数据消息，工具结果只含文本。封存和发送必须共用这一转换，不让 LiteLLM 再移动图片后改变请求 hash。
- Responses 路径复用 mapping 的 `project_responses_tool_content`。目标声明 `image_input` 时，`function_call_output.output` 支持带 `input_image` 的内容块。其它媒体使用文本占位符，保留资源 URI。封存 native request 与 `_portable_tool_result_message` 共用同一投影。
- 两条路径必须共用 `tool_media_placeholder_text` 构造占位符文案，不要各写一份。

### 6. 测试位置

- provider 自身行为（reasoning 剥离、历史 content 归一化、role 映射）：`tests/unit/agents/providers/test_<provider>.py`
- 通用格式契约 / 跨 provider 共享的检查项：`tests/unit/agents/providers/test_provider_format_check.py`

新增 provider 时两类测试都要写。
