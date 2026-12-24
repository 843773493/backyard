## MODIFIED Requirements

### Requirement: Composer 快捷键明确选择当前草稿的投递方式

默认 Enter SHALL 普通发送，Shift+Enter SHALL 换行；配置为忙时引导的 Enter 使用同一 Thread 引导动作，空闲 Enter 仍按普通发送。macOS Cmd+Enter、Windows／Linux Ctrl+Enter SHALL 提交当前草稿为引导，与行按钮的原消息引用独立。保留只带已完成附件或有效浏览器元素的资格、Skill 选择规则、输入法和菜单仲裁。空草稿、未完成上传和斜杠控制输入遵循原有提交保护。历史原位编辑与 Replay 不接管聊天引导。Composer 使用统一「引导」文案和平台按键提示。

输入工具栏 SHALL NOT 显示单独的草稿「引导」按钮。

#### Scenario: 运行中普通 B 在等待时用快捷键引导 C
- **WHEN** 用户对有资格提交的草稿按平台修饰键加 Enter
- **THEN** 仅提交 C 的 Thread 引导，不改变 B 的普通队列位置，不调用停止

#### Scenario: 空输入、输入法和共享编辑框
- **WHEN** 草稿无有效内容、Enter 用于输入法确认，或焦点在历史原位编辑
- **THEN** 不发聊天引导请求、不消耗已排队输入，换行、确认或编辑继续由原控件处理
