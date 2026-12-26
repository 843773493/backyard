## Context

[模型元数据](../../../app/runtime/model_metadata.py)只采纳 chat 和 responses。当前 [Composer 主操作](../../../src/clients/web/src/components/composer/ComposerActionButtons.tsx)在发送、暂停、打断和恢复之间切换。[按钮外观](../../../src/clients/web/src/theme/buttonTextures.ts)已有用途槽和边框纹理。Thread 已提供[输入及回执](../../specs/session-fifo-message-delivery/spec.md)和[引导](../../specs/execution-steering/spec.md)。本变更在这些边界接入语音。

## Goals / Non-Goals

让用户用录音编辑当前草稿，或在通话中委派当前 Thread 办事，继续使用选中的 Agent、模型方案与审批。复用 Web 和 Electron 的浏览器媒体能力。首版只接入 OpenAI 文件转写和 GPT-Live 的客户端委派，不新增派生执行、LangGraph、语音 CSM、录音库或独立的任务恢复队列。

## Decisions

### 1. 复用模型目录和配置来源

沿[模型目录刷新](../../specs/model-metadata-refresh/spec.md)读取 [LiteLLM 目录](https://github.com/BerriAI/litellm/blob/main/model_prices_and_context_window.json)的 `mode` 和 `supported_endpoints`，模型节点上的显式同名声明优先于目录，端点列表整体覆盖。元数据缺失标为未知，允许手工声明；可执行性还要核对宿主实际适配能力。端点声明只用于匹配接口能力，绝不作为任意请求目的地址。已有 `api_mode.protocol` 继续描述普通对话的线协议。转写和通话不继承聊天的推理、工具、采样和输出参数，不为通过校验而伪造聊天协议。语音用途不进入编程方案候选，允许同一个 Provider 同时声明不同用途的模型。

| 设置位置 | 所需目录声明 | 首版开发预选 |
| --- | --- | --- |
| `settings.workspace.voice.transcription.model` | `audio_transcription` 和 `/v1/audio/transcriptions` | `gpt-transcribe` |
| `settings.workspace.voice.realtime.model` | `realtime` 和 `/v1/live/sessions` | `gpt-live-1.2` |

两项均复用 `{provider_id, model_id}`，沿 Workspace 单父链继承，引用整体替换，省略继承，显式 null 关闭，恢复继承删除本层声明。沿现有配置提交、版本、来源检查与生效通知更新选择，变更只影响新操作。工作台「语音」页和模型页快捷动作修改同一配置。音色、麦克风、扬声器沿客户端偏好保存，未选择时使用服务或系统默认；设备列表按用户操作获取。音色按有效语音服务提供，失效时提示重选。使用现有外观用途槽和素材来源，补充图标图片覆盖，保留独立的边框纹理。

[开发模板](../../../configs/workspace_dev.jsonc)显式登记两模型的实际端点能力，保证随包目录未收录时也能选择。Provider 仅声明 `${OPENAI_API_KEY}` 引用，按[现有开发 Home 初始化](../../../docs/architecture/runtime-distribution.md)及[凭据归属](../../specs/gateway-model-credentials/spec.md)在目标 Workspace 解析。既有 dev Home 沿安装 owner 更新受管理模板，保留用户覆盖和凭据。不得把本机变量传向其它目标或回退到 Codex OAuth。沿用 Workspace 的 config_version；新增可选项不改旧字段含义。当前未见已登记 release 基线，不推测历史迁移。

### 2. 采集属于发起窗口

Web 安全上下文和 Electron 工作台在明确操作后请求麦克风权限。Electron 限定受信工作台源和音频采集，不扩大嵌入页面权限。窗口内听写和通话互斥，通话固定发起时的连接、Gateway、Workspace、Session、Thread 和窗口。切换标签明确显示通话归属，可返回原 Thread 或挂断，不随焦点改投。编辑器销毁、窗口退出、目标权限撤销或连接不可恢复时释放设备和会话。

听写使用 MediaRecorder 选择本机和[文件转写端点](https://developers.openai.com/api/docs/guides/speech-to-text)共同接受的 MIME，首选 WebM。录制上限取产品有效上传限制与上游 25 MB 中较小者，达到上限停止并提示，不无声截断。结束后通过原鉴权请求上传单段音频，Workspace 按当前 Provider、代理和期限调用 LiteLLM 转写。只返回文本。按编辑器身份和草稿修订提交一次插入，期间有编辑则提供显式插入或丢弃，取消和过时响应不落到别的输入框。临时音频随操作结清释放。

### 3. 实时模型负责说话，Thread 负责办事

```text
工作台 ── 建连、挂断 ── 入口 Gateway ── 目标 Workspace
  ↕ WebRTC 音频与字幕                        ↕ 同一通话的事件和命令
GPT-Live ─────────────────────────────── Workspace 语音服务
                                           ↕ 原输入、回执与公开结果
                                      Thread → Agent → 工具审批
```

按 [WebRTC](https://developers.openai.com/api/docs/guides/realtime-webrtc)、[服务端控制](https://developers.openai.com/api/docs/guides/realtime-server-controls)和 [Client Delegation](https://developers.openai.com/api/docs/guides/live-delegation) 建连。目标 Workspace 使用选中的 API 凭据创建会话并附接服务端事件连接，浏览器只拿协商必需信息。服务端独占委派处理，浏览器数据通道只处理媒体界面及字幕。外部媒体直达 OpenAI，首次启用明确说明音频目的地及网络要求。产品内部控制请求和状态仍走[原路由及共享实时订阅](../../../docs/architecture/cross-end-routing.md)，不向产品事件连接灌音频。按实际 SDK 支持使用官方客户端或公开接口，仅在语音模块内解析协议。

- 开始通话时绑定原目标。默认不向语音模型上传 Thread 全历史、工作区文件、隐藏推理或工具原文。通话内按角色和顺序收集输入及输出转写增量，处理重复和未完成片段。仅在内存保留有界的近期对话、待交接片段和在途委派，明确字节、时长与在途上限。必要上下文缺失、越界或指代不清时请求澄清，不猜测执行。
- `session.delegation.created` 仅指示需要协助。按协议及时回应，结合该时点前的有效转写、已确认任务状态构造带角色的文本。助手发言只作背景。按通话身份及 delegation ID 绑定一个稳定 operation，首次提交冻结正文与原目标，调用 `start_or_steer_turn`。保留外部语音来源，遵守 Thread 暂停、打断和审批规则。并发委派不能重复使用同一段新指令。
- 原输入确认接收后才消费对应片段。重复事件复用原回执，明确拒绝保留未交接内容，结果不明只按原 operation 查询。已受理任务由 Thread 恢复。按实际采用的 Turn／Execution 关联进展和公开结论，多个输入共用一轮时避免重复播报。用原 delegation ID 发送 `session.thinking.append` 或 `session.commentary.append`，按官方单条限制返回必要内容。接收确认、执行成功、语音服务接收和实际播放分别判定。
- 后端按原生命周期管理连接、超时与取消，观察端关闭不取消已接收任务。媒体断开、附接失败或页面意外消失时有界释放双方资源。重连不得假装恢复已经失去的语音上下文，新通话使用新身份，拒绝旧连接迟到事件。普通闲聊与未委派片段随通话结束释放。

### 4. 验证边界

目录及配置版本变化时由原 owner 更新能力。每次开始操作验证精确目标、有效选择、凭据与授权，现有权限失效通知关闭对应会话。工具执行仍走原审批。每个音频包或字幕增量不重复解析模型目录、校验完整配置、读取历史或触发全量渲染。遵守[完整交互预算](../../specs/interactive-latency-budgets/spec.md)，记录含内部排队、校验、代理、重试和序列化的总耗时，设备授权、网络和模型等待分列。原始音频、未提交转写、SDP 和秘密不进入普通日志、Trace 或测试证据。

### 5. 按协议模拟，按用户流程实测

默认离线运行，按[测试分层约定](../../../tests/AGENTS.md)只替换外部边界。语音不新增 SSE 录制器或完整通话回放服务。静态样本可手写或从专用测试响应中脱敏裁剪，保留实际协议字段并注明来源。单例错误直接参数化，共用样本放在 `tests/fixtures/voice/`，仅跨测试组复用的装具提取到 `tests/support/`。

| 边界 | 离线 fixture 与断言 |
| --- | --- |
| 文件转写 | 用 `httpx.MockTransport` 等现有 HTTP 测试入口检查模型、文件和 MIME，返回一份完整 JSON。用 `asyncio.Event` 控制返回时点，观察等待、取消和迟到响应，无需进度流或固定睡眠。 |
| 通话建连 | 返回符合协议的完整 HTTP 响应，每次生成独立测试会话身份。仅用合成协商数据，不保存真实 SDP。 |
| 服务端 WebSocket | 按测试步骤送入必要的转写、委派和断线事件，检查实际发出的确认与结果及其关联身份。以接收回执、工具完成或挂断为同步点。仅针对分片、重复、乱序与迟到增加事件，不逐字重放字幕。 |
| WebRTC | 用可控媒体轨道和连接状态验证静音、插话、断开与释放，无需逐包模拟音频。 |
| Thread 执行 | 编程模型沿[已有模型流回放](../../../tests/support/model_stream/AGENTS.md)，真实走输入、审批、工具和回执。分别核实工具调用、结果进入下一次模型请求及公开结果回传，不能只匹配预设答案。 |

真实语音验收只安排一次短句听写和一次含委派、结果播报的通话。双客户端、普通性能采样、故障和竞态用离线装具覆盖。报告分别标明真实与替换的边界，离线媒体测试不能证明实际可听。显式启用真实 E2E 后两项共用 pytest fixture。复用[真实代理验收](../../../tests/e2e/clients/web/test_configuration_live_proxy.py)的隔离 Home 与出口核验方式，语音用例固定从仓库根 `.env` 读取 `OPENAI_API_KEY` 和标准代理变量，仅将所需项写入测试 Home 的 `config/.env`，限制访问并在结束时清理。排除启动环境同名变量干扰，保持普通集成测试的代理隔离。

目标 Workspace 沿 `network.proxy.mode=environment` 和[现有代理路由](../../../app/runtime/network_proxy.py)解析出口。转写、创建通话的 HTTPS 请求及服务端 WSS 附接均须命中配置代理，WSS 按同目标 HTTPS 路由显式接入。代理缺失、目标被绕过或代理拒绝时明确报错，禁止改走直连。工作台到本机 Gateway 和后端的回环请求保持直连。浏览器和 Electron 的 WebRTC 媒体由各自网络栈协商，单独验证 ICE 连通及双向音频，不能凭代理建连成功判定通话通过。

## Risks / Trade-offs

- 语音识别可能误听路径或命令。任务不清时澄清，语音无法替代原工具审批。播报仅使用已核实的公开结果。
- 工作台和目标服务器可能网络条件不同。浏览器到媒体端、Workspace 到服务端分别报告失败阶段，不静默切换账号或协议。
- 不保存闲聊意味着崩溃后不能恢复完整通话。已交接的任务与历史可在原 Thread 查看。
