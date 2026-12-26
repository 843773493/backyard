## Why

用户希望在 Composer 直接听写，也希望边说边让当前 Thread 的 Agent 查文件、运行工具和反馈进展。听写只需产生可编辑草稿，实时通话则要在同一会话持续交谈，按需将任务交给已有执行链。

## What Changes

- Web 和 Electron 共用 Composer 听写与通话入口。根据当前工作区的有效选择显示按钮，未选模型时从「+ → 配置语音」进入设置。按钮图片由外观管理。
- 增加「语音」设置，复用已有 Provider、凭据、模型引用、LiteLLM 的 `mode` 和 `supported_endpoints`。模型页可一键选择用途，设备和音色属于客户端偏好。
- 首版使用 OpenAI 文件转写和 GPT-Live 的 WebRTC、Client Delegation。语音服务保存短期转写，委派沿 Thread 通用输入、授权、工具、历史和回执交接。保持原编程模型及其执行图。
- 开发模板预选两个语音模型，显式引用本地 `.env` 的 `OPENAI_API_KEY`。发行环境保留用户选择，空白安装不预选。启动和打开设置均不发起付费调用。
- 范围不含音频附件改造、通话录制、全量语音历史、额外模型格式库或其它实时协议。

## Capabilities

### New Capabilities

- `thread-voice-session` 定义通话、短期上下文、任务交接、回传与清理。

### Modified Capabilities

- `provider-model-configuration` 增加语音模型的发现、选择、有效配置及开发模板边界。
- `responsive-session-composer` 增加听写、通话、主题和与既有执行控件的交互。

## Impact

涉及 Workspace 配置和模型元数据、Gateway 路由与凭据使用、工作台设置及 Composer、Electron 媒体权限、Thread 输入与结果观察、协议和开发模板。外部音频只在用户明确启动对应操作后传输。真实验收使用隔离开发实例和专用测试音频。
