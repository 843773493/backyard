> 草稿快捷键的引导语义与队列行入口以[后继合同](../../../separate-thread-steering-from-message-queue/specs/responsive-session-composer/spec.md)为准。

## ADDED Requirements

### Requirement: Composer 快捷键明确选择当前草稿的投递方式

默认 Enter SHALL 普通发送，Shift+Enter SHALL 换行。现有用户选定的忙时 Enter 偏好仍生效，配置为补充时与补充入口提交相同方式，保持空闲时的普通 Enter。macOS Cmd+Enter、Windows／Linux Ctrl+Enter SHALL 提交当前草稿为「补充执行」而非换行、重排或打断，不因 Enter 偏好与普通发送互换。快捷键与普通消息复用输入资格，允许只带已完成的附件或有效浏览器元素引用；仅有 Skill 选择不视为消息。输入法确认和控件自有的菜单按键保持原仲裁；识别为补充快捷键后不得落入普通 Enter、继续、停止或斜杠控制；命中既有斜杠控制命令时不执行命令、不当作消息提交，保留原命令确认方式。无按键提交资格时不操作队列、不发请求，保留草稿。只在聊天发送控制层绑定，不改共享 ComposerInput 或 Replay 原位编辑的提交语义。界面提示 SHALL 反映当前 Enter 偏好、Shift+Enter 换行及本平台的补充快捷键，不继续显示旧的 Ctrl/Cmd+Enter 换行提示。

#### Scenario: 快捷方式入同一有序队列
- **WHEN** 用户以平台修饰键加 Enter 提交草稿 C，活动轮还在执行且普通消息 B 已等待
- **THEN** 仅新增队尾补充项 C，不改已有 B 的顺序、方式或内容，也不要求客户端传当前 execution ID

#### Scenario: 空草稿不能批量补充
- **WHEN** 输入框没有可提交的消息内容，普通队列有两条消息，用户按 Ctrl/Cmd+Enter
- **THEN** 不新增请求、不应用队列中的消息、不打断、不改变队列版本

#### Scenario: 共用输入控件不共用发送副作用
- **WHEN** 用户在历史原位编辑中使用共享输入框，或在聊天 Composer 有未完成附件上传时按补充快捷键
- **THEN** 不调用聊天队列入口、不触发编辑确认或回退；历史编辑仍由自己的锚定动作处理，上传中的草稿保留

#### Scenario: 换行与输入法焦点
- **WHEN** 用户使用 Shift+Enter 换行，或者使用输入法 Enter 确认候选
- **THEN** 正常得到换行或候选确认，不发送草稿；提示与可用动作一致
