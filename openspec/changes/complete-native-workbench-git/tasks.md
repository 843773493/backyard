## 1. P0：迁齐仓库范围、比较和原生布局

- [x] 1.1 核对 `unify-workspace-files-and-source-control` 的 delta 和直接／间接调用方。以固定 Code OSS 的内置 Git 清单、命令和 Workbench SCM 源码列出适用入口、设置及呈现条件；先在真实 Web 构建证明一条直接复用的内置 Git 命令及其菜单条件通过既有路由触达目标后端。逐处记录无法直接引用的 Node 依赖和最小替换，不手抄一份声明和交互。
- [x] 1.2 在目标 Git owner 收口仓库发现、父仓库打开与失效，状态按完整实际工作树查询。确认 Git 忽略和重命名语义、linked worktree、不同目标同名仓库、无仓库与 Git 失败；迁齐 DTO、比较与恢复身份，移除旧的子目录状态、强制关闭重命名检测和错误文件 URI 拼接。
- [x] 1.3 将上游 Git 前端和原生 SCM 接到所选工作区与目标状态；直接复用原生 welcome、单／多仓库布局和 Diff 交互，删除只读 Provider 的独有界面与强制仓库行特判。文件树只投影同一状态。真实入口证明完整变更与分组、原生 Diff、适用时工作树侧编辑、旧选择迟到隔离。

## 2. P1：完成本地写入闭环

- [x] 2.1 在同一目标工作区 Git owner 上接通初始化、文件／组暂存与取消暂存、提交 index、创建及切换分支。采用稳定工作树及结构化动作；覆盖无 HEAD、已删除条目、仓库被替换、Git 不可用与切换冲突。
- [x] 2.2 接通上游 SCM 输入、命令、工具栏、资源／分组菜单、键位、进度和 Quick Pick；从浏览器真实操作「初始化 → 暂存／取消 → 默认仅提交 index → 创建／切换分支」，并对照 Smart Commit 的显式配置流程。用目标 Git 检查实际 HEAD、提交内容、剩余改动和错误后的草稿。

## 3. P1：完成普通网络同步

- [x] 3.1 接通选定 remote/upstream、Fetch、Pull、Push 和 Sync；使用目标机器的 Git 配置及凭据。明确无 upstream、凭据失败、冲突、部分成功及执行结果未知，失败不自动重放，拉取失败不推送。
- [x] 3.2 在隔离目标利用真实 Git 远端仓库验收发布分支、拉取、推送和同步。用真实引用验证：无需推送时没有多余 push，拉取冲突不 push，确认期间外部切分支／修改 upstream 后不误投，原生取消能到达实际 Git 执行者，连接中断不自动重放。检查同名目标切换；不依赖外部账号或真实个人仓库。

## 4. 补齐其余内置 Git 体验

- [x] 4.1 沿固定上游设置接通仓库发现、父／嵌套仓库、多仓库选择、克隆和 worktree 创建／打开。核验从无仓库欢迎页和命令面板发起时目的地属所选目标，已有资源动作保持原 owner；不改全局 Workbench workspace、不扫描其他工作区。对重叠父／子仓库验证文件树装饰不会随最后回包变动。
  - 双 Gateway 验收的冻结源码、正式构建回执和测试日志见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/git-scm-resource-browser.kFXRiQ/`。新窗口用该工作树独有的变更与响应归属校验，不要求单仓库强制显示仓库行。欢迎页克隆、重叠仓库装饰及挑拣／提交变体的独立证据为 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/cherry-pick-and-commit-dialog.u6Owlg/welcome-overlap.json`。
- [x] 4.2 沿原生 Diff 补齐选区／hunk 操作、历史／图谱与原生合并。验证重命名 Diff 两侧、历史与当前比较不混用、合并写回原文件、暂存仅变更所选片段及相关 index 外部变化后明确拒绝旧选区；按需读取不另建历史状态。
- [x] 4.3 对照上游清单补完其余适用命令、设置、菜单和键位（含丢弃、撤销、显式强推等）及原确认路径。验证设置由原 Workbench owner 生效，且启用 Auto Fetch 时两个客户端不重复执行，关闭一端不停止另一端，默认不发周期请求。依命令簇通过产品验证动作和目标端结果；单独的 GitHub 扩展不计入。
  - 同一份双 Gateway 验收覆盖分支改名、未合并删除的取消／确认、在原生设置中关闭／恢复 `git.countBadge`，以及 `git.openDiffOnClick` 关闭后的文件单击和资源菜单的显式打开／比较。提交输入的分支来自共享状态读取，不单独探测浏览器中的每个仓库。
  - 双 Gateway Chromium 全流程通过（175.40 秒）。覆盖暂存／撤回、丢弃确认、提交并发布、状态栏切换分支、远端推拉、标签、储藏、查看原始内容、原生合并以及从原生仓库选择器创建、关闭、重开和在新窗口打开指定工作树。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/worktree-picker.UkamUi/candidate.hKIOks/`。
  - 两个真实客户端同时启用 Auto Fetch 时，共用目标端 5 秒调度；关闭一端后剩余端继续，无周期 HTTP。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/autofetch-two-real-clients-ready.cRwy0x/autofetch-result.json`。
  - 图谱创建分支从所选提交起步。本批目标 Git 和 HTTP 契约定向测试 44 项通过，覆盖原引用、完整历史提交和标签对象的写入边界，证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/graph-backend.03ylPc/`。原生右键和多文件 Diff 工具栏仍以浏览器全程为验收门。
  - 命令面板和图谱均通过原生入口删除选定远端分支。隔离 Chromium 已执行两条路径。真实 Git 定向验收覆盖拒绝活动分支的 upstream、远端已经变化时保护该引用，以及删除目标后保留其它引用。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/remote-delete.R0MPxa/`。
  - 工作树变更迁移与删除复用原生入口和目标 Git owner。双 Gateway Chromium 从新窗口打开指定工作树，在迁移确认中先取消、再继续，核实源文件已搬到目标主工作树，随后仅删除原关联工作树。两个重叠仓库的 index 则分别核对不同的已暂存内容。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/worktree-migration.Qoo6ju/candidate.fl3AWR/`。
  - 工作树迁移在重叠修改时拒绝执行，合并冲突时恢复源工作树的已暂存、未暂存和未跟踪内容。48 个目标 Git 与 HTTP 契约测试通过，证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/worktree-final-contract.DIA8sE/`。
  - 真实 Git 测试确认需配置提交者时拒绝推断邮箱，允许推断时由 Git 选择邮箱。还核对了预先 Fetch 确实更新第二个 remote 的引用、Pull 获取标签、自动储藏保留本地修改，以及 Sync 未多余推送。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/git-network-options-check.Vx13sG/`。
  - 最新目标 Git 和协议定向测试 63 项通过，覆盖签出前的非强制快进、变基确认前保持 HEAD、标签确认后核对原对象、工作树复制忽略文件及 Linux 目录链接。生成后的协议应用校验与测试原始结果见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-git-final-contract.jIj4ue/`。
  - 最终双 Gateway Chromium 全程通过（205.19 秒）。在设置、原生选择器和实际仓库间核对随机命名、签出前快进、同步前 Fetch、标签冲突取消／确认、默认克隆目录、工作树复制／迁移／删除、提交说明编辑器及 Git Output。浏览器回执为 `out/tests/integration/clients/web/test_workspace_owner_recovery/runs/run-296a7c8b33ab/nodes/node-5fab847376e9/artifacts/workspace-owner-result.json`。命令、源码指纹、日志和退出码见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-git-web-verified.eOB9e5/`。

## 5. 等效验收、性能和交付

- [x] 5.1 对照固定 Code OSS（同一初始仓库事实及设置）与实际 Web／Electron，核对空态、布局、菜单上下文、快捷键、命令、Diff、历史、冲突、取消、错误与回焦；除工作区选择外不保留产品版流程。核对普通／窄宽度、明暗、高对比并运行现有主题对比度检查；不用浏览器 parity 替代桌面验收。
  - 已在 Linux 的真实 Electron 分别运行固定 Code OSS 和 Backyard。两端确认同一文件同时进入暂存／未暂存分组，未暂存 Diff 左右分别为 index／工作树；Backyard 另确认真实选择、右侧编辑保存和重启恢复。证据分别为 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/upstream-native-user-flow.YBXldL/baseline.json` 和 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/actual-electron-branch.CHLShf/native-scm.json`。仅属部分对照，尚不代表其余命令、设置及交互等效。
  - 两端真实 Electron 的「提交并推送 → 状态栏分支选择 → 撤消上次提交 → 强推」对照通过。撤销后都保留原暂存内容并恢复提交草稿，取消强推时远端引用保持不变，确认后验证本地 bare 远端引用。固定 Code OSS 设为 `window.dialogStyle: custom` 便于自动化操作确认框。证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/desktop-force-custom-dialog.DvPVBv/upstream.json` 与 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/desktop-undo-force.HPKJOL/backyard.json`。
  - 本轮重新构建实际 Electron renderer，固定 Code OSS 与 Backyard 都通过图谱创建分支、删除本地／远端分支和删除注解标签，并在 640／1100 px 核对浅色、深色和深色高对比下的图谱与提交输入。证据及截图见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/desktop-candidate-parity.R7gbI1/`。Chromium 同时执行三种主题的对比度脚本，提交提示和部分 Git 装饰文字仍有告警，尚未逐项对照上游。
  - 真实 Linux Electron 的固定 Code OSS 和 Backyard 均完成 Quick Diff 单 hunk 暂存、Blame、Timeline 及提交说明编辑器。两端通过实际 Git 提交验证说明和已暂存内容，另一段工作树修改保留。证据为 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-editor-baseline.lg10ih/upstream.json` 和 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/git-native-electron-display.2Dbh1I/backyard.json`。
  - 最终真实 Linux Electron 构建与固定 Code OSS 对照验证原生状态栏、Git 文件行、选择器 Escape 回焦和 Diff，在 640／1100 px 核验明暗与深色高对比主题。Chromium 用项目对比度脚本复测同一 SCM 范围。提交占位文字在 Backyard 和上游浅色／深色分别为 3.59／2.90，深色高对比无此告警。Electron 回执和截图见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-git-release-layout.82gG5d/`，Chromium 对比度日志见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-git-final-contrast.5pvtOm/`。
  - Web 端通过双 Gateway 全程回归，并单独验证了从无仓库欢迎页克隆。桌面使用 Linux Electron 完成对照，Windows／macOS 未做实机验收。相邻的真实 Gateway 诊断日志回归通过，独立 `workspace_output.test.mjs` 仍因原有 mock 缺少 `ensureGatewayReady` 失败。原始日志见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/native-git-related-output.2NUktX/`。
- [x] 5.2 通过真实 Gateway／目标后端／Workbench 的两个独立浏览器验收：从一端写入，另一端观察；外部只改 index 或 HEAD、断线重连及单端关闭。用同一代表性 Git 工作树和至少一个 4,096 项目录，测到目录可操作、完整 SCM 可用和 Diff 正文可见；暖读各至少 20 个未筛选样本，冷读单列，记录 p50/p95/max、数据规模、请求 ID、读状态次数与空闲请求；不以超时或空列表当成功。
  - 证据：`out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/live-handoff-separated.cq8GPo/evidence.json`。暖界面 p50／p95／最大（毫秒）：目录 97/112/568、SCM 164/208/214、Diff 343/375/429。单次产品暂存、外部只改 index 均一次 Git 状态扫描；两客户端空闲零业务 HTTP、零扫描，断线及关闭一端后剩余端仍可观察。
- [x] 5.3 集中完成协议产物一致性、静态分析、前端真实类型检查和 Web build；使用外部保护并保留可核验结果。复审无第二套 Git UI、重复声明、第二份状态、旧只读裁剪分支或重复请求。主规范先合入基线变更，再应用本变更的 delta。
  - 正式 Web build、实际 sourceTransform 类型检查、62 个 Git／协议／观察定向测试均通过，证据见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/worktree-picker.UkamUi/candidate.hKIOks/`。Git 相关文件 Ruff 通过，`app/api/workspace.py` 的 23 项 B008 与同一基线完全相同。根 worktree 的协议生成一致性和应用校验见 `out/tests/temp/2026/12/09/complete-native-workbench-git/artifacts/root-protocol.0gLQo2/`。
