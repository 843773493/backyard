---
name: agent-capability-review
description: 核对固定发布候选中的 Agent 工具、设置、插件和产品 Skill。在正式打包或签发组件前使用。
---

# Agent 能力发布审查

1. 查阅 `AGENTS.md` 的发布约定及 `scripts/release/AGENTS.md`。取得固定候选 SHA，在已准备 Python 和 Bun 依赖的 checkout 执行 `bun run release:policy agent-capabilities <候选 SHA> --target <发行目标>`。Windows 桌面使用 `windows-x64`，Windows 独立后台使用 `windows-npm-x64`。逐目标读取报告的 `from`、`to`、`findings` 和 `fingerprint`。
2. 根据报告的来源路径查看基线到候选的业务 diff、设置入口和真实场景。按原 owner 核对生效状态、依据、调用次序、本人操作入口、授权范围和外发内容。缺少基线时按首次覆盖复查该目标的业务入口、工具目录和候选发行资源。
3. 参数一致仍要核对[默认工具循环](../../../AGENTS.md#thread-自循环与用户操作)。例如 MCP 注册要先预览、再按权限提交并核验启动次数。核对发行默认值、工具说明和 Skill 均未要求逐次批准。用无人操作的真实 Thread 验证获准、拒绝和需本人办理时均能收到后续模型请求，检查客户端无自动弹窗、无审批轮询，取消无启动、提交只启动一次。另验显式策略及旧等待恢复，不用自动点击冒充默认路径。若原说明与结果不符，在开发区更新说明并补回归，冻结新候选后再检查。
4. `ERROR` 需要修复候选或装配。`REVIEW` 逐项填写原报告 `id` 对应的决定，记录实际入口、核验场景及证据。已覆盖使用 `verified`。只允许用户操作时使用 `user-only`，写明权限来源、实际用户入口和原因。流程对当前目标不适用时使用 `not-applicable`，说明对应平台或运行形态。`INFO` 随报告保留。
5. 将证据写为 `{"reviews":{"<目标>":{"fingerprint":"<报告指纹>","decisions":{"<发现 ID>":{"status":"verified","reason":"<入口、场景及证据>"}}}}}`。本地默认路径为 checkout 的 `out/packaging/agent-capabilities/reviews.json`，也可通过 `--agent-capability-evidence <文件>` 传给报告、打包和签发入口。逐目标共用同一文件。候选、基线、目标或源码检查结果变动后重新评估。装配后的应用组件通过 `--component-source <未签名组件目录>` 读取，核对实际发行资源和包内目标。

需要改源码时回开发区修复、提交，再同步干净候选。按任务授权执行正式打包、签发和发布。技能只存放于 `.codex/skills/`。
