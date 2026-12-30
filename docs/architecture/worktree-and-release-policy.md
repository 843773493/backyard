# 共享 worktree 与发布迁移约定

## 状态与适用范围

本文确定共享开发、验证选择和迁移支持规则；根 `AGENTS.md` 是 Agent 的日常入口。脚本实现创建、同步、初始化、实例路由、归档和发布来源检查；规则不等于授权移动其他任务的 worktree、停止服务、清理真实数据、安装或发布。

`bun run worktree` 管理 Git checkout，`bun run workspace` 显式选择源码实例，`bun run release:policy` 管理发布证据。`bun run dev` 等价于 `bun run workspace dev start`，默认启动根前端与固定 dev 后端；`bun run dev:root` 用于根源码自测。脚本不会自动创建或移动真实 dev/release，创建时必须指定已提交 base ref。

## 开发与验证归属

| 位置 | 职责 | 默认验证方式 |
| --- | --- | --- |
| 主 Git worktree | 多 Agent 共享源码与未提交改动 | 第一选择，直接验证本次完整修改 |
| `out/worktrees/dev/` | 固定集成快照与开发者查看实例 | 第二选择，同步所需完整链路后验证 |
| `out/worktrees/release/` | 明确提交或标签的正式发布来源 | 发布构建与已授权安装，不承接临时补丁 |
| `out/worktrees/YYYY/MM/DD/<task_name>/` | 需要独立依赖、破坏性实验或冲突隔离的 checkout | 第三选择，说明隔离原因 |

上述路径相对主 worktree。主 worktree 由 Git 注册信息定位，不根据当前所在目录或磁盘父层猜测；从 dev/实验目录发起操作仍使用同一池。实验日期使用首次创建的 UTC 日期，跨天不搬目录。

共享开发按变更范围协调，不要求引入团队调度系统或全局串行队列：

- 开始前查看 staged、unstaged、untracked；修改前重读目标文件，不以旧快照覆盖别人刚写的内容。
- 独立模块并行修改、定向验证；同一文件和共享 schema、锁文件、生成输出先确定本批写入方。下游只等待其真正依赖的接口或数据结构。
- 不擅自提交他人改动，不执行共享分支切换、stash、reset 或整目录覆盖。共享文件中无法安全分离的改动留在原处并报告。
- 验证记录实际 checkout、基础 SHA、受影响未提交内容指纹及命令。运行中相关源码变化后，已有结果只证明原输入，不直接归给最新工作树。
- 验证优先级不替代测试隔离：根源码也使用 `out/tests/` 下的工作区，不把仓库注册成业务测试工作区。现有集成/E2E 闸门、外部超时与内存保护继续生效。

固定 dev 组合根 Workbench/Vite 和 dev checkout 的后台，运行拓扑见[源码实例运行与验证](runtime-distribution.md#源码实例运行与验证)。同步时核对 DTO、生成协议及公开路由；release 从同一个干净候选提交验证完整产物。

## worktree 脚本

入口为 `scripts/launch/worktree.mjs`，以 Bun/ESM 实现并复用 Git。依赖已安装的根 checkout 执行工具，目标 checkout 使用自己的锁定依赖。

```bash
bun run worktree create dev HEAD --scopes=python,root
bun run worktree create release <candidate-sha>
bun run worktree create experiment HEAD <task_name>
# 纯源码任务可跳过初始化；之后 setup 可重试失败阶段
bun run worktree create experiment HEAD <task_name> --no-setup
bun run worktree setup dev --scopes=python,root
# 整批已提交改动按提交同步，快进 dev HEAD，不带入根目录后续草稿
bun run worktree sync dev --ref HEAD
# 固定 release 已存在时，在原路径快进到明确候选
bun run worktree sync release --ref <candidate-sha>
# 未提交的完整业务切片才指定文件；大清单使用 JSON 字符串数组
bun run worktree sync dev app/example.py tests/unit/test_example.py
bun run worktree sync dev --files-from /absolute/selected-files.json
bun run worktree list
bun run worktree artifact <task_name>
# 先核对运行进程、其他任务引用及本地数据，再归档
bun run worktree archive dev <task_name> --checked-references
```

`sync --ref` 在主 worktree 解析并冻结提交，源码只取该提交，固定 dev 的未跟踪 `.env` 单独同步；只允许快进，分叉、目标存在暂存改动或未完成的 merge/rebase/cherry-pick/revert 时，在写入前拒绝。dev 与实验 checkout 可接管有原同步记录且内容吻合的旧文件同步状态；目标未涉及的独有编辑、其它本地配置与 Home 保留。

固定 release 只接受 `sync --ref`。命令核验干净源码、detached HEAD 和子模块，在原路径快进，并按候选提交初始化或更新子模块。父树和子模块均核验成功后才登记发布候选 SHA。本地产物保留，移除或替换已存在的子模块路径需要单独处理原目录。子模块更新失败时，解决 Git 报错后可用同一候选重试；登记完成前发布检查会拒绝这个工作树。

文件切片的路径相对主 worktree，支持新增、删除、二进制及普通文件模式；不接受目录、符号链接或未跟踪的忽略文件。未提交改动只从共享主 worktree 读取。`--files-from` 接受 JSON 字符串数组，与位置文件参数及 `--ref` 互斥；Git 路径清单在内部通过 NUL stdin 批量传递，不放入超长命令参数。同步回执只返回模式、来源／目标提交、选中文件数和是否变化，不输出全部路径或补丁，保持 CLI JSON 完整且有界；`file_count` 包括选中但内容已一致的文件，`changed` 包括工作文件、固定 dev 的 `.env` 或目标 HEAD 的变化。

`sync` 同步源码，固定 dev 还会同步根 `.env`。它不安装依赖、不转换配置或数据库、不重启实例，也不读取依赖初始化配置；成功不代表运行数据已兼容或服务已就绪。`--scopes=` 仅供 create/setup 选择依赖初始化范围，`--no-setup` 仅供 create 跳过初始化且不跳过本地配置复制；其它命令拒绝这些选项。配置来自主树 `configs/worktree_inline.jsonc`，本机覆盖为忽略的 `configs/worktree_local.jsonc`，数组整体替换、对象递归合并并由 schema 校验。

| 能力 | 约束 |
| --- | --- |
| 创建 dev/release | 显式 base ref，冻结解析出的 SHA；release 使用 detached checkout |
| 创建实验 | 自动分配日期目录与 `codex/` 分支；base ref 在发起 checkout 解析；默认只检出已提交源码 |
| 同步提交 | `--ref` 冻结主树提交并快进目标 HEAD，核验后接管旧同步状态，保留无关本地内容 |
| 同步切片 | 明确文件或 `--files-from` 捕获共享根 staged+unstaged 最终内容、删除与新增；不推进目标 HEAD |
| 初始化 | 按所需范围执行锁定的 `bun install`、`uv sync` 及固定子模块初始化，支持失败后重试 |
| 分配临时产物 | 遵循现有 `out/tests/temp/YYYY/MM/DD/<task_name>/{workspace,artifacts}/`；不另建第二套测试输出根 |
| 查看与回收 | 列出 Git 注册、脏状态、systemd unit 名与运行记录路径；归档要求调用者核对进程和其他任务引用，活动 manager/launcher 和 Linux systemd unit 拒绝归档，查询失败也拒绝；Git move 保留所有提交、暂存、未提交及忽略数据，不删除分支或 Home |

同步必须包含生产代码、声明、生成结果与测试所需的完整切片，不能只拷测试文件。整批提交优先用 `--ref`；同步前检查目标已有改动，重叠修改和基础不兼容时先报告冲突，不强制覆盖。文件切片模式在目标私有 Git 目录保存 blob 基线；提交接管成功后清除这批基线，实际提交以 Git HEAD 为准，不重复持久化。源暂存区不参与写入，文件模式也保留目标无关暂存；暂存改名的原路径和新路径都受保护。提交模式只在目标无暂存时更新其 index 并沿 Git 快进分支，不切分支、stash 或 reset。应用前检查完整补丁并复核源/目标快照；池内创建、同步、归档互斥，锁不覆盖日常编辑，因此 Agent 仍须协调同步期间的同文件写入。固定 dev 遇到子模块版本变化时，使用干净的父树及子模块执行整批提交快进，保留本地配置。更新子模块失败可按同一提交重试。文件切片和实验 checkout 不接管子模块变化。归档记录放 Git 私有目录，不另建业务数据库；含已初始化子模块的 Git worktree 可能被 Git 拒绝移动，错误直接保留，不能强制删除。

依赖下载缓存可共享，各 checkout 的项目依赖解析、`.venv`、前端构建输出和生成文件保持本地归属，不通过复制依赖目录或跨树软链接造成源码混用。

### 未跟踪配置复制

本次约定已授权新建本机 dev/实验 worktree 时默认复制根 worktree 的必要本地配置，无需每次重新确认：

- 默认清单为根 `.env`、`.env.*` 中未被 Git 跟踪的真实配置，以及 `configs/` 内的 `*_local.jsonc`；清单可在 worktree_local 中扩展这些命名的配置文件。Git 跟踪的模板与默认配置随 base ref 检出，不用根文件覆盖它们。
- 固定 dev 的 `.env` 以主工作树为准。create、setup、文件同步和提交同步都按原字节刷新独立副本，`workspace dev start` 在启动前同时刷新该副本和固定 dev Home 的 `config/.env`。只在根 `.env` 编辑，重启后生效。两个 checkout 都必须忽略该文件，密钥不进入 Git 或回执。status、stop、实验实例和 release 不执行这项刷新。
- 其它配置采用独立普通文件，保留必要权限；只报告相对路径和复制结果，不打印值、不纳入补丁/提交。目标已有本地修改时拒绝覆盖。配置缺失不从真实用户 Home 猜测补齐。
- 复制本地配置不复制运行状态。不得顺带复制用户或开发 Home、`.bkyd/`、会话、数据库、身份、授权账本、实例锁、进程记录或证书私钥；确需数据迁移时另按其授权与原生身份核验处理。
- 复制配置中的 Home、工作区、端口与远程目标不能直接继承为启动选择；启动器必须显式核对并绑定本实例。release 不自动接收开发配置，使用部署账户的标准 Home 和明确部署配置。
- 本机复制授权不扩展到 SSH、Docker 或其他机器；远端 `.env` 同步仍遵守跨平台目标的明确授权规则。

### Home 与服务实例

一般根/dev/实验源码实例采用后端 checkout 的 `out/development-runtime/backyard-home/`。`bun run workspace dev start|stop|status` 固定绑定 dev 后端 checkout、Home、工作区与分配的端口，前端始终使用主 worktree，不由 cwd 改变。`bun run workspace root start|stop|status` 选择根源码自测并保留显式 `BACKYARD_DEV_PORT_OFFSET`；`bun run workspace experiment start|stop|status <absolute-path>` 选择受管实验，只有实验可用 `--home=<path>` 明确覆盖。各角色拒绝冲突的继承 Home/工作区选择，启动时展示实际路径。默认 dev 偏移 100，实验从 1000 开始每次增加 20；管理记录冻结偏移，不跨实例复用。启动器发现活动 Launcher 或端口占用时只报告错误，不能借启动流程终止已运行实例；停止使用对应 manager 的显式 stop。

```bash
bun run dev                         # 根 Vite + 固定 dev 的 Gateway/后端
bun run dev:status
bun run dev:stop
bun run dev:root                    # 根前端 + 根后端，供 Agent 自测
bun run workspace root status
bun run workspace root stop
# 显式后端源码：前端仍是根，Home 默认属于选定后端，偏移采用当前显式环境布局
bun run dev --backend-root /absolute/backend-checkout
bun run dev:status --backend-root /absolute/backend-checkout
bun run dev:stop --backend-root /absolute/backend-checkout
# 前台或单服务调试也接受同一选项
bun run dev:foreground --backend-root /absolute/backend-checkout
```

公开 `scripts/launch/dev.mjs` 和 `development/` 下的内部启动器都接受 `--backend-root`。布局中的 `BACKYARD_PROJECT_ROOT` 指向后端源码，`BACKYARD_FRONTEND_ROOT` 指向前端源码；未显式分离时两者相同。显式后端覆盖不会创建或同步 checkout，也不会接管另一实例的 Home。维护 start/stop/status 时应重复相同选择。运行 manifest、Workbench 开发资产及 Vite 缓存分别位于所选 Home 的 `state/runtime-manifest.json`、`state/workbench-assets/dist/` 与 `state/vite-cache/`，避免多个实例共享根源码时覆盖彼此的生成内容。

根、dev、实验与 installed/release 的 Home、业务工作区、端口、凭据和实例锁分别管理。现有端口偏移可用于独立源码实例；端口占用先核对所有者，不自动抢占其他实例。启动与验证应展示实际源码/产物、Home、工作区、Gateway 和 Web 地址；后端健康成功不能代替真实页面初始化链路。

启动前既查询监听者供诊断，也对所选地址逐端口真实 bind/close；不能仅凭 `lsof` 未显示其他用户的进程就认定空闲。预检不能消除检查后被其它进程抢占的竞争，实际 listen 失败仍须报错。

## release 支持基线

`R_current` 指 release 最近一次经用户完整验收并用于发布的固定提交，`R_previous` 指前一次；它们是支持评估的两个提交，不是共享开发分支的 `HEAD`/`HEAD~1`。从既有发布记录、不可变标签或用户指定 SHA 核实它们，不能把 Agent 测试通过或放入 release 目录自动计为完整验收。没有前次发布时只记录存在的基线，不伪造第二个提交。

正常发布升级评估 `R_previous → R_current`；准备下一次发布时评估 `R_current → 明确候选 SHA`。分别比较配置 schema/default、存储 DDL/数据语义、实际读写方和协议，不只比较 `config_version` 或软件版本号。release 只从选定且无脏源码的提交构建；根或实验 checkout 可以做定向构建验证，但其产物不能直接冒充正式发布物。

```bash
bun run release:policy list
bun run release:policy compare <candidate-sha>
# 直接比较两个明确的 Git ref，支持开发提交
bun run release:policy compare <source-ref> <candidate-ref>
# 在 release checkout 内检查来源并构建
bun run release:policy check
bun run package:runtime --platform linux-x64
# 根/实验打包试装，制品和摘要就绪后返回
bun run package:runtime --platform linux-x64 --development
# 仅当用户已完整验收并已发布后登记；Agent 测试通过不能执行此步骤
bun run release:policy record <published-sha> --accepted-by-user --evidence='<验收和发布记录>'
```

基线以引用 commit 的 annotated tag 对象登记到本仓库 `refs/backyard/releases/`，不更改用户标签或开发提交，重复提交拒绝登记；工具只选最近两条。新克隆需显式传输这些 refs，例如 `git fetch <remote> 'refs/backyard/releases/*:refs/backyard/releases/*'`，默认 fetch 不会带来它们。按发布基线比较但缺少所需记录时返回 `missing-release-baseline`。显式传两个 ref 时只读取 Git 源码，无需已验收发布记录、实例 Home 或业务数据库。比较结果不改变发布支持范围。

`contracts` 显示两端版本、契约文件变化和候选中的实际维护入口。旧提交缺声明时显示 `missing-source-declaration`。同版契约文件变化需要核对语义。`source_in_release_window` 表示来源是否在最近两次发布基线内。已接入会话 Catalog／Control、rollout SQLite、canonical JSONL、资源激活、Trace、附件目录、文件操作库、Gateway／Workspace 配置及状态库、Gateway 工作区登记／导航和密钥库。Graph revision 和浏览器阅读位置的版本变化分别提示核对 checkpoint 续跑和客户端阅读记录。

版本标记使用 owner 运行时消费的 `Annotated[int, "backyard.version:<稳定 ID>"]`。已有有序 SQLite 迁移清单直接标记原元组，版本取其长度。检查会指出旧步骤的变动，包括原顺序中的 SQL 文件和同文件回调。`registered_path` 只用于原有序清单，表示源码步骤覆盖，执行仍需原预检。`backyard.contract-files:` 接受声明目录下的模式，前缀 `/` 表示仓库相对路径，`*` 可以匹配子目录。客户端标记放在实际使用的导出整数字面量前。

显式转换从实际导入或定义的函数上的 `# backyard.migrations:<契约 ID>:<来源版>:<目标版>`，或已被维护代码消费的 `Annotated[..., "backyard.migrations:<契约 ID>"]` 映射读取。`backyard.plan:` 标识所属维护方案，`backyard.artifact:` 可标识 JSONC 文档、SQLite 配置快照等独立资产。仅在固定提交确实具有该输入版本时用 `backyard.source:` 引用现有 SHA 常量。同一转换经核验适用于多个固定提交时，可逐条声明 `backyard.source:`，仍登记一条转换。逐项列出的 `fixed_migrations` 供原方案预检，报告不会跨方案拼接版本路径。新增版本或迁移登记时只改所属 owner 或维护入口。

正式 package 和本地 release 安装入口都检查固定来源、SHA、子模块及脏状态，release 不接受开发 `.env` / `_local.jsonc`。CI 从本次明确 checkout 的 HEAD 创建同样的 release 树，在其中安装和构建并上传其产物；Electron 源码测试显式传 `--development`。创建 release 候选后仍需用户验收和发布。部署账户通过已安装的 `bkyd` 和标准 Home 管理 installed 服务。

正式安装、远程切换及发布继续按任务授权执行。用户 Home 不从 dev 克隆；需要升级真实数据时先确认来源、授权与可恢复备份，不改写身份或授权账本伪造原安装。

`packaging/runtime/` 与 `packaging/electron/` 是构建实现层，允许测试直接调用以验证当前源码；直接调用产生的 `out/packaging` 文件不构成正式发布物。正式发布走上述受检 package 入口与 CI，正式安装也重新检查来源和产物指纹，不能把内部 builder 成功当作发布验收。

## 开发中间态与迁移

根/dev/实验中的临时配置和 SQLite 可能由未验收 AI 代码产生，默认不构成需长期支持的历史版本。修改功能时直接实现当前契约，不为这些中间态添加自动迁移、修复、旧字段回退或兼容层；新空库初始化仍是必要功能。

发现开发数据不匹配时明确报错，优先用新隔离 Home/工作区；只有已确认为本任务可丢弃的数据才可清理重建。路径位于开发目录不证明内容可丢弃：用户真实业务数据、从 release 复制的验收数据、身份和凭据必须按真实归属保护。

新增或扩展迁移前，先给出对应 release 基线中的旧契约及目标差异。没有可核验基线时继续独立功能工作，报告基线缺失，不推测兼容需求。现有迁移代码也不因这条规则自动删除：先全量检查其调用方、release 需求和初始化/历史执行依赖。

已发布迁移原则上冻结；默认支持窗口外的升级明确拒绝并说明支持边界，用户要求更旧来源时再扩大支持。缩小支持窗口不能直接删掉新库初始化或受支持库升级仍依赖的历史步骤，不能重排已登记版本。软件识别已有支持合同的旧版本后，自动沿原生命周期停写、备份、迁移、校验并恢复服务；只有未知版本或涉及数据取舍时才需要用户决定。普通 I/O 或运行故障明确失败并保留原件，不伪报迁移完成。

## 启动升级与显式维护

正常初始化通过 [启动迁移入口](../../configs/maintenance/startup.py) 执行受支持且无需取舍的跨资源升级。共享控制库由各 owner 在开放服务前完成有序增量。独立的旧 Rollout 和 Trace 分别在首次需要 Thread 历史和首次读写 Session Trace 时升级，纯元数据查询和消息流维护不转换闲置 Rollout。已有的工作区级迁移按记录的计划恢复。产品行为见[配置演进规范](../../openspec/specs/configuration-evolution/spec.md#requirement-受支持旧版本自动完成停写与可恢复升级)。

- 源码 checkout 可用 `uv run python -m configs.backyard migrate --preview` 只读预检。旧工作区身份需要核验时，预检可以通过现有连接访问远端。发现未知版本或数据取舍时保留原件，请用户决定；未结算的操作由原 owner 处理。
- 运行时配置需要定向预检时，用 `uv run python -m configs.backyard migrate-runtime-config --preview --migration-workspace /absolute/workspace`，可重复指定工作区。若需要明确日志取值，先核对冲突，再按实际决定提供 `--level`、`--pretty`。停服务后移除 `--preview` 执行同一维护。它按候选更新配置文件和 SQLite 中的配置资产，保留备份与待生效状态。
- 维护中断时按所属入口及 journal 的冻结计划继续，支持恢复的操作可沿同一入口用 `--restore` 恢复原件。若目标已有后续写入，恢复会拒绝覆盖。启动接续已有 journal 的范围与发起新迁移的范围分别由入口登记。用户明确回退后保留原方向。
- 固定开发来源的显式维护按原授权及适用版本执行。落盘的候选、备份或迁移回执只证明该次转换，发布支持仍按[release 支持基线](#release-支持基线)核实。

## 迁移目录与边界

```text
configs/
├── migrations/
│   ├── gateway/                    Gateway 配置域的有版本转换
│   └── workspace/                  Workspace 配置域的有版本转换
└── maintenance/
    ├── layout.py                   布局维护与显式旧文件处理
    ├── runtime_logging_*.py        运行配置跨资源维护
    ├── workspace_identity_*.py     身份预检、提交与恢复
    └── startup.py                  启动升级预检及协调

<数据库 owner>/
└── migrations/
    ├── 001.sql                     沿用已登记 SQL 版本，不重编号
    └── ...                         必要回调仍由 owner 清单显式排序
```

JSONC 文档与 SQLite 配置快照的语义转换归 [`configs/migrations/<domain>/`](../../configs/migrations)，跨资源协调归 [`configs/maintenance/`](../../configs/maintenance)。数据库 schema 增量归各 owner 的 `migrations/`，由原 schema 清单登记顺序。静态结构 SQL 继续按原初始化入口执行。

任意持久格式的显式转换放在所属 owner 的 `migrations/`，文件名体现源版本、源格式、目标版本和目标格式，步骤由 owner 显式注册。日期仅用于实验、证据与备份。命名与多阶段目录示例见[版本升级与迁移约定](../../.codex/skills/version-upgrade-conventions/SKILL.md)。
