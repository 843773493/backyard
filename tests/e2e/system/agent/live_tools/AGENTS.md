# 目录用途

通过隔离 Workspace 的正式 Agent 执行链验证真实模型的工具使用。按工具领域增加测试文件，共用发送、调用证据和失败复盘。

# 可修改内容

- 真实模型工具场景、业务断言、隔离装具与可复查证据。

# 不可修改内容

- 不修改用户 Home、开发实例、真实外部网站或正式测试 fixture 原件。
- 不直接请求模型 Provider，不重写模型方案或 fallback，不把密钥、请求头或隐式推理复制到复盘中。

# 规范

- `bun run test:matrix -- --suite=e2e-live-tools --upstream=live` 显式运行，默认使用`live.jsonc` 的 `default` 方案（`hyf_newapi`）。单独运行 pytest 时须带 `--upstream=live` 和进程外保护，可用 `--live-tool-plan=<既有方案 ID>` 定位单方案。仅向受测进程提供所选方案的凭据。
- 提示词描述任务，不预填模型应选择的工具参数；以真实回执和业务 owner 的最终状态判定。模型复盘只提供线索，不能使原场景通过。
- Agent 会话统一通过隔离 Gateway 进入它启动的 Workspace。需要开发工具插件的用例声明 `live_gateway_plugins`，不要再启动一组 Gateway 或伪造来源身份。
- Workspace、运行进程和证据均归测试路径镜像；只使用测试产生的资源。
