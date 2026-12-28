## Why

同一个人在几台电脑上工作时，希望个人记忆、技能和指令能共用一个来源，也要知道切换来源会影响哪些数据。数据归属决定谁保存和管理原件，来源策略决定当前 Gateway 的工作区默认使用哪一份。把两者分开，才能让用户在切换前判断影响，并让新增业务明确自己的读取和写入边界。

## What Changes

- 保留 Workbench「设置 → 用户数据」。在「记忆、技能与指令」组以统一 Gateway 下拉菜单选择共享来源，默认使用自身。个人记忆、用户级 Skill 和用户级 AGENTS.md 分别启停，共用一个目标。将 Gateway 配置键从 `user_data.source` 改为 `user_data.shared_source`，明确切换范围。
- 「其他数据」组标明模型与 Provider、模型方案、凭据的实际设置范围，仅跳转到原设置页。新增数据由所属模块明确归属与来源策略，不增加逐项选源或策略配置。
- 展示当前生效的选择、实际连接、各类资源的可用性、管理入口和切回本机操作。切换不搬数据，也不授予写权限。获准的记忆工具操作默认不逐次审批。用户可单独预览并确认把选中的本机数据导入当前来源，重开后逐项核验，已提交的条目不重复创建。
- 来源端只提供自己持有的用户数据。消费偏好仅存于各自 Gateway，跨端访问只解析一层。用户能看到修改会影响哪些数据，失联和撤权不改投其他连接。验证第三端访问、观察有效期和模型派发前的来源资格。
- [记忆拆库](../add-history-backed-agent-memory/proposal.md)首先接入。随后让用户 Skill 接入已有 Gateway 层，保留来源端和消费端各自的更新策略，用户指令作为独立 CSM 来源。保持工作区私有数据、插件、网络 Skill、凭据、模型配置和执行目标的原归属。

## Capabilities

### New Capabilities

- `user-data-source` 规定数据归属与来源策略、分组设置、共享来源解析、管理与显式导入、视图交付和跨端验收。

### Modified Capabilities

- `context-injection-lifecycle` 明确 Gateway 层用户 Skill 使用选定来源，用户指令与项目指令独立跟踪。个人记忆消费由 `add-history-backed-agent-memory` 的 `agent-memory` 增量规定。

## Impact

涉及 Gateway 配置及 schema、连接目录、用户资源读写、变更观察、Workspace 资源装配、Workbench 设置与用户操作。复用现有配置提交、联邦和资源发布链路，无新服务、全库同步或分资源来源配置。
