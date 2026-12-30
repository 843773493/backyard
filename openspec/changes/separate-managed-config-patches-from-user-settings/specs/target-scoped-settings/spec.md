## MODIFIED Requirements

### Requirement: 有效设置必须揭示完整来源及遮蔽关系

项目业务设置 SHALL 展示字段所属域、source layer、原来源资源、revision／digest、最终有效值、遮蔽关系、active／pending 和实际生效分类；Workbench 展示设置沿原配置模型；插件设置消费原业务 owner 的实际候选，不伪造 inspect 字段。合并顺序、对象合并及数组替换 SHALL 沿各自原配置合同，不由前端另算一套有效值。API 只物化来源层而未回写文件时必须如实表达；秘密值不得包含在普通诊断中。

Workbench SHALL 在日常编辑时按「当前 Gateway」「所有工作区」「当前工作区」分别默认选择目标 Home 的 `config/gateway_local.jsonc`、`config/workspace_local.jsonc` 和目标项目的 `.bkyd/workspace.jsonc`。用户和模型 SHALL 均可明确选择现有的无后缀配置进行修改。沿用原读写权限和业务校验，不因文件用作默认补丁而限制编辑。

#### Scenario: 用户默认值被工作区覆盖
- **WHEN** 同字段在 inline、user、user_local 与 B1 workspace 层分别存在
- **THEN** 显示每层来源及 B1 最终有效层，修改被遮蔽的 user 值不伪报 B1 active 已改变；不丢失 user_local 的独立 revision

#### Scenario: 编辑临时默认值
- **WHEN** 用户在设置页选择 `config/gateway.jsonc` 或模型通过设置工具明确选择 `config/workspace.jsonc`
- **THEN** 来源说明标明安装新包会覆盖，按所选来源直接编辑，不改投本地层，不增加额外审批。手动修改相同文件同样沿正常流程生效

#### Scenario: 编辑需要保留的共享设置
- **WHEN** 用户在远端 Gateway 选择「所有工作区」且未另选来源
- **THEN** 默认指向该目标 Home 的 `config/workspace_local.jsonc`，说明仅影响实际继承的工作区。选择当前工作区则写项目文件，来源详情仍可查看各层和遮蔽关系
