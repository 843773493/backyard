# 目录用途

协调启动升级和显式维护，负责跨配置文件、数据库或身份资源的预检、提交与恢复。

# 可修改内容

- 可以维护跨资源迁移、只读预检、备份、提交和恢复流程。

# 不可修改内容

- 普通配置 loader 不执行迁移；受支持旧版本由启动／升级生命周期在停止原 writer 后调用本目录既有 owner。
- 不在这里复制各数据库 owner 的 SQL、schema 或业务写入实现。

# 规范

- `session_history.py` 协调 catalog／control／rollout／Trace 候选，复用原 journal、CAS、备份和 Workspace ownership；丢弃计数及来源 SHA 写入迁移报告。显式恢复用 `uv run python -m configs.maintenance.session_history --workspace <绝对路径> --restore`，并沿用原操作的选项（如 `--archive`）定位同一个 journal。已回退的记录保留原方向。
- 固定实验来源的显式离线目标为 catalog v12、control v20、rollout v28 和 Trace SQLite v3。缺少到当前结构的完整链时，显式预检报告不兼容，普通启动可保留不兼容工作区的原件并让该 Workspace 拒绝就绪。固定来源的显式离线转换及原备份恢复仍由原入口提供。
- 受支持且无需取舍的迁移由生命周期自动触发，显式命令保留预检、选择及恢复用途；两者复用原资源 owner 的写入与并发合同，不维护两套实现。
- Rollout v40／v41／v42／v43／v82／v84／v85 首次历史访问由原 owner 持 Thread 独占锁调用本模块，在单一候选上合并既有转换步骤。显式会话命名、提示和 `--rollout-storage` 沿各原计划执行；已经开始的工作区迁移由启动入口按原记录收尾。
- 从 Insiders 1.0.11／1.0.12 升级时，原 `.rollout-storage-v84-migration.json` 在原锁内按冻结目标和原恢复方向结算。确认为 v84 后再用独立的 v85 回执升级；原回执和备份保留。1.0.13 沿用旧文件名写入的 v85 候选按原回执结算。
- 缺少来源证据或发现冲突时明确失败；不猜测来源、不静默择一。
- 凭据与浏览器检查点额外支持用户指定的 `v1.0.23-insiders`（`d35ea6a012424ce71014b0a1d14e5f67af5f8fe0`）。Windows Launcher 从同一 Home 的固定清单核实来源；升级受影响的 1.0.24 时，安装事务在旧清单尚可核实时保存该来源。手动维护确认来源后执行 `uv run python -m configs.backyard migrate --credential-source 1.0.23-insiders --preview`，停写后去掉 `--preview` 提交或重入。模型、代理只从原登记和已生效快照核实用途，MCP 与插件私有输入按原绑定转换。无已生效绑定的命名凭据留在通过校验的完整加密备份中，回执报告数量。用途冲突、缺钥和无法分类的旧表单值阻断迁移并保留原件。
- `session_history --queue-dispatch` 仅处理用户明确授权的 dev control v20／rollout v34，复用本模块的 ownership、备份、候选和 CAS 发布；使用独立的原格式 journal，避免覆盖更早的历史转换回执。它不接入自动启动迁移，`--restore` 沿同一入口恢复。
- `session_history --thread-selection` 处理已核验的 dev catalog v13 和 control v22 主 Thread 来源。先生成并校验控制库候选，再发布移除 Session 选择字段后的 catalog。复用原维护入口的停写、备份、发布和恢复。
- `session_history --task-turns` 离线转换用户明确授权的 dev control v23、rollout v36 和 canonical JSONL v3。用 `--preview` 检查来源，停服务后运行同一命令发布，`--restore` 只恢复冻结原件。当前运行时不自动转换。
- 归档上线前的 catalog v14／control v24 由正常启动预检并自动升级。转换以 `e63b4f1d6ff02400c286112d99353bcab1dc9ccb` 中的结构为来源，只改会话目录和控制库；`session_history --archive` 复用同一计划和 journal，供核对及恢复。
- `session_history --fork-indexes` 用于显式维护用户授权的 dev rollout v37（来源 `9e6aad330dda223fed2fc3e678ea9b1b0deb234f`）。在停写后备份并补齐已登记 Thread 的 SQLite 派生索引，保留 canonical JSONL、版本和已冻结回执。用 `--preview` 核对候选，`--restore` 沿原 journal 恢复。正常启动仅接续已冻结的 Fork 索引维护计划。
- `configs.maintenance.model_plans` 仅转换用户授权的 dev v4 配置、catalog v12、control v21 和 rollout v35。停写后复用原配置发布原语，已结算回执和正文由其所属 owner 保留；`--preview` 检查独立候选，`--restore` 只恢复原冻结资产。
- Thread 删除升级在同一离线候选中初始化控制库 v34 目录。按已登记的 Session 和 Thread 读取本地执行元数据，不创建或升级闲置 Rollout。已提交删除的隔离库只用于原收尾流程。
