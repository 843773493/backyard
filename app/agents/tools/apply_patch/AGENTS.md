# 目录用途

实现 Agent 的 Codex 风格 `apply_patch` 工具，声明工具协议、装配权限并接入目标文件 owner。

# 可修改内容

- `apply_patch` LangChain 工具 schema、权限装配和结果格式。

# 不可修改内容

- 不在这里实现 Agent runtime 装配、API 路由、前端展示或会话业务。
- 不另建文件发布、锁或 journal 链路；只调用显式注入的 `WorkspaceTextMutationOwner`，不得根据当前目录或可选 workspace 参数自行重建。
- V4A 解析、匹配与内容准备唯一属于 `workspace_files/text_patch/`，不得在工具层恢复旧实现或转发别名。
- `target` 默认当前工作区，也可选目标机器的外部绝对目录或已有 files URI。限制的是补丁内文件名不得越出所选根；保留工具权限、受限运行环境和附件写入能力检查。不得为访问普通目录注册工作区。

# 规范

- 工具参数和 V4A 行为以 `reference_repo/codex/codex-rs/apply-patch` 为参考。
- 所有文件操作必须先完成整批解析、路径能力和当前文件的补丁上下文匹配；preflight 失败零写入；不要求模型提供文件 hash 或预期版本。
- 单文件原子发布，多文件失败停止后续操作，逐路径如实公布部分或未知结果，禁止自动恢复旧内容。
- 异步工具必须保留所属事件循环上的生命周期回调，只把阻塞文件执行交给工作线程。
- 工具失败时抛出具体错误，不返回伪成功结果。
