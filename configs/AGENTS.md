# 目录用途

`configs/` 存放 Gateway/Workspace 静态配置模板、独立 JSON Schema、安装迁移代码和测试配置样例。

# 可修改内容

- 可以维护 `configs.backyard` 配置安装入口、静态模板和配置 schema。
- 身份预检的 `--verify-remote` 仅通过冻结连接记录、已有联邦凭据及短期 SSH 隧道读取原生 manifest／工作区列表；列表显式复用原 owner 实时只读核验身份文件并检查 registry revision，旧服务没有核验确认时阻塞。不自动配对或启动目标，诊断日志沿传入 home 的共享日志合同写入。连接解析复用唯一记录合同；默认预览仍离线。
- `maintenance/workspace_identity_migration.py` 提供 `preview-workspace-identity` 只读登记身份、导航、用户视图工作区引用及旧 Generator 导入预检；用户视图主键与登记共用 SQLite 只读快照，只按原登记 key 关联。通过既有身份 owner 核验已登记根，复用导航和显式 Generator 导入 owner 的读取与校验；未结算导入阻塞切换，已退休备份和回执保留，不自动导入、重写原 hash 或访问工作区业务数据。不创建身份、同步导航或启动目标；预览映射不能用于普通请求的旧别名换算。
- 正常初始化在服务停止后自动调用 `migrate-workspace-identity` 的原 owner，迁移受支持的 registry 13／SQLite 18 与导航格式 1，复用原配置维护的进程互斥、完整备份、逐资产 CAS 和启动屏障；转换 registry／活动选择／共享组／导航／用户视图到唯一 Gateway＋工作区 UUID。远端先通过原认证联邦入口核验；显式命令保留预检、取舍及恢复用途，继续和 `--restore` 使用原冻结计划，检测新写入后拒绝回退覆盖。客户端恢复材料仅在发布完成后导出，不放普通 API、不包含凭据；生产入口不双读旧身份。
- 可以维护 `configs/tests/workspace/` 下由 E2E fixture 复制到隔离工作区的完整 Workspace 测试配置，以及 `configs/tests/model_stream/` 下的 model-stream transport 选择配置。
- 可以维护完整的 `gateway_inline.jsonc`、`workspace_inline.jsonc` 内置默认配置，及 `gateway_dev.jsonc`、`workspace_dev.jsonc` 开发模板。

# 不可修改内容

- 不要把 API key、私钥内容、用户绝对路径或运行时状态写入仓库模板。
- 不要在模型配置中擅自注入 `max_tokens`、`max_output_tokens`、采样参数或 reasoning 覆盖；用户显式配置的请求参数必须原样保留并真实发送。
- 不要让测试配置在运行时直接修改用户全局配置或 `asset/` 模板。
- 用户配置只从解析得到的产品 Home 读取。

# 规范

- Workspace 语音沿 `settings.workspace.voice.transcription.model` 和 `settings.workspace.voice.realtime.model` 独立选择 `provider_id` 与 `model_id`。在工作台「语音」设置中选择、关闭或清除当前层覆盖。麦克风设备和音色只保留在当前客户端。开发默认值见 [workspace_dev.jsonc](workspace_dev.jsonc)，发行模板不携带开发模型。真实上游验证见[测试与验证约定](../docs/architecture/testing-and-verification.md#语音工作台验收)。

- 新增迁移和兼容代码前，先核实根 `AGENTS.md` 定义的 `R_previous`、`R_current` 两个已验收 release 提交；准备下一版时比较 `R_current` 与明确候选 SHA。根/dev/实验 Home 的临时配置与半成品库不构成旧版契约，不自动为它们实现迁移、修复或旧字段回退。
- 数据不匹配时明确报告并优先使用新的隔离 Home/工作区；未确认可丢弃的数据不得覆盖或清理。缺少 release 基线不等于可删除既有迁移，移除前核对全部调用方与支持链。
- JSONC 文档和 SQLite 配置快照的语义转换放在 `migrations/<domain>/`。跨文件、数据库的预检、提交与恢复放在 `maintenance/`。数据库 schema 的有序迁移归各数据库 owner 的 `migrations/`。详见[迁移目录与边界](../docs/architecture/worktree-and-release-policy.md#迁移目录与边界)。
- 内置默认配置为仓库/发行包中的 `gateway_inline.jsonc` 与 `workspace_inline.jsonc`；用户级来源仍输出到 `${BACKYARD_HOME:-~/.backyard}/config/gateway.jsonc` 与 `workspace.jsonc`，各自 schema 与配置文件放在同一目录；同目录的 `gateway_local.jsonc` 是默认必需入口，`workspace_local.jsonc` 也是默认必需父节点，两者均为机器私有文件，必须被 Git 忽略。
- 工作区级配置固定为 `${workspace_abs_path}/.bkyd/workspace.jsonc`；初始化时写入默认父链，运行时只沿该入口文档显式声明的 `extends` 解析，不按层级自动叠加；Gateway 不读取工作区配置。
- Gateway v6 来源使用 `settings.gateway`／`settings.network` 节点信封，仅沿明确入口的 `extends` 父链解析。安装器生成 inline → user → local 默认链，默认入口 local 必须存在，不根据缺文件改投其它来源；自定义父链可以跳过原来源。Workspace v5 使用 `settings.workspace`／`settings.network`／`settings.model_options`，默认工作区入口明确继承 user_local → user → inline，只有显式初始化写入默认父链；普通读取不补缺失节点。Provider／Model 目录只保留 `config_ref`，共同选项与连接选项由同一节点解析。对象递归合并，标量和数组替换，schema 标记的原子块整体替换。模型方案按 ID 合并，首选模型引用整体替换，备用列表随数组覆盖。
- 配置来源必须记录实际可达的文件、父边、字段定义来源和存在状态，并通过原配置诊断入口暴露；不得把固定文件顺序当成父链，也不得只返回最终值。
- `logging.retention.inactive_max_bytes` 是 Gateway 旧实例日志预算的可选覆盖，缺省值来自共享日志合同；允许用户层覆盖，当前配置在下一轮后台维护生效。新增配置路径须同时维护 schema 与 `gateway_config_policy()` 策略清单。
- `workspace_inline.jsonc` 的 `settings.workspace.resources.skill_sources.bundled_groups` 只声明发行包内置 Skill 组 ID；Skill 源码统一维护在 `resources/skills/`，不要把说明正文嵌入配置。
- 插件版本解析唯一入口是 `configs/plugin_versions.py` 的 `resolve_plugin_version`：`pinned: true` 的绑定保持原版本；清单声明的内置包中**所有未固定绑定**（含 `@bundled` 与旧确切版本）一律解析为清单当前版本，由 `follows_bundled()` 判定；清单未声明该包时未固定绑定保持原版本、`@bundled` 直接报错，`pinned` 与 `@bundled` 同时出现一律拒绝。消费方（Gateway 运行时、绑定冻结、面板文案）不得自行推断“是否跟随内置”，也不得在清单缺失时猜测版本。
- 使用 `uv run python -m configs.backyard` 调用配置安装器，不从源码文件位置向上推导项目根目录。
- 默认生成的模型配置只包含协议必需字段，不补齐可省略的请求参数；只有用户明确要求或官方接口验证为必需时才添加请求参数覆盖。
- 发行输入 `gateway.jsonc` 和 `workspace.jsonc` 是可编辑的默认补丁。新包预检使用包内文档，提交时整份替换目标 Home 同名文件。日常设置写入 `*_local.jsonc` 或项目工作区入口。
- 初始化先执行适用的启动迁移，再补缺失配置并刷新变更的 schema。`--force` 显式重建 Home 的 Gateway／Workspace 用户层及机器私有配置，工作区级入口仍仅在缺失时创建。写入用原子替换，失败时说明源、目标和处理建议。
