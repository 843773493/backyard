## 1. 核对切换边界

- [x] 1.1 以当前 checkout 核对固定上游的启动、窗口打开和项目创建调用方，以及虚拟 Provider 的设置、缓存、文件和搜索消费者。区分可删除的旧入口、应保留的单文件能力和仍使用的产品接线；与并行设置和主题改动核同文件 ownership，不覆盖其实现。
  - 固定上游 `fc8954c90fe6`。启动、原生 Host 打开窗口及原 Workspace 编辑服务分别负责 URL、项目打开和落盘前变更。Git 工作树新开窗口需保留产品定位参数，不能随原生项目打开删掉。原虚拟 Provider 的设置和缓存转换、Search Editor 保存和工作区符号是剩余消费者；业务 `backyard-file:` 与 Search Editor 的只读查询范围各有独立入口。
- [x] 1.2 在隔离实例经真实入口核对窗口 ID 对 IndexedDB、WorkingCopy 备份、Profile 关联与配置／密钥在途确认的影响。先证明只含 ID 的空窗口仍可利用现存状态 bucket、各资源 owner 不串用；登记不可恢复的旧虚拟引用和 Profile 关联范围，不以写新格式或清库替代验证。
  - `profile-02.log` 验证原 IndexedDB bucket、具名 Profile 的空窗口关联、两个工作区设置隔离和旧数据保留。`configuration-entities-07.log` 验证原 JSONC 工作副本恢复、配置成功写入后按原提交键查询，以及命名密钥成功创建后按原 ID 确认，均无重复写入。旧虚拟盘引用不自动改投，旧项目 Profile 关联保持原件，由用户在空窗口显式选择现存 Profile。

## 2. 迁齐单一宿主链路

- [x] 2.1 收拢启动、原生项目接线及原生主题投影到私有宿主源码包，保留相同公开启动入口、上游固定提交、同一次配色和静态产物；项目主题解析与 UI 继续持有产品语义。加入一条定向静态依赖检查；更新根、工作台及受影响目录的 `AGENTS.md`，说明作用域、允许的上游依赖、转换位置和使用规则。
- [x] 2.2 先补齐业务文件和 Search Editor 的保存／另存路径，确认位置后冻结 writer 目标；保留查询范围、查询配置和普通文件能力。撤掉全根符号 `#`、Ctrl+P 的符号附加入口、旧帮助与快捷键，保留独立的文件／正文搜索、单文件符号和 Thread 大纲。
  - `web-search-settings-and-ssh-01.log` 中真实 Chromium 的搜索用例通过。A 查询另存至 B 后关页重开、刷新、重跑均读取 A，旧 `#`、Ctrl+P 单文件和 `@` 的边界均按原工作台入口验证；`remote-window-file-02.log` 经真实双 Gateway 验证新窗口保留显式连接，实际由所选远端 Backend 读取文件。
- [x] 2.3 Web／Electron 以原生空窗口启动，旧项目 URL 不进项目；撤出原生项目菜单、命令、快捷键、挂接和最近项目等路径，在上游动作实际修改前拒绝未退净的项目操作。只允许正常的单文件、空窗口和产品操作，不用返回成功掩盖无效操作。
- [x] 2.4 删除虚拟根和 Provider、设置及缓存特判，清理孤立消费者和旧测试预期。客户端设置只使用用户／Profile，业务设置按各原 writer 保留目标、来源和待确认语义，不把 `.vscode/settings.json` 当作前端配置，不删除旧状态和业务文件。

## 3. 定向验收

- [x] 3.1 复用真实 Gateway 浏览器装具，用两个业务工作区的同名资源和冲突的 `.vscode/settings.json` 覆盖旧 URL、直接命令及增根／挂接路径、导航切换、分屏 Thread 与文件、普通保存与窗口重开。检查项目操作没有提前创建文件／绑定，业务请求未改投；实际在 A 查询后另存到 B 并重开，重跑仍查询 A。验证旧 `#` 无错误循环且 Ctrl+P、`@`、全文搜索仍可用。
  - `host-native-file-split-02.log` 经真实 Gateway 验证项目动作在落盘前拒绝。Thread 与 B 的普通文件分屏后，文件随已登记的 B 新路径保存并重开，A 的同名文件保持原件。搜索另存到 B 后仍在 A 重跑。配置文件对照见 `profile-02.log`。
- [x] 3.2 复用设置和恢复用例，经真实入口验证客户端 Profile 修改与业务配置保存隔离，布局／工作副本和提交结果待确认在刷新、正常关闭和重开后仍按原身份恢复；断开响应测试沿原写入与对账入口，不能手填确认记录或以重复创建取绿。检查旧虚拟数据原件未删、没有双读写。
  - `profile-02.log` 保留默认／具名 Profile、原 IDB bucket 和旧虚拟原件。`web-search-settings-and-ssh-01.log` 的 Search Editor 深层备份恢复用例经过正常关闭、重开和刷新。`target-settings-reopen-06.log` 验证真实保存回执丢失后，重开沿原操作 ID 查询恢复 `active`，没有再次提交。
- [x] 3.3 复用现有外观用例，在实际 Web 及打包 Electron 验证基础深浅、预设、撤下主题、高对比和代表性原生／React 浮层、扩展窗口与嵌入区域；确保插件素材走原授权，关闭或重建窗口不停止后端资源。Electron 用原生窗口验证空窗、打开文件、保存和会话恢复；浏览器 parity 不算桌面验收。
  - `workbench-theme-plugin-01.log` 覆盖浏览器的主题资产、原生控件、产品浮层和独立文档，保留实际对比度与图像证据。`host-electron-presets-01.log` 通过 Linux 打包 Electron 的真实窗口验收，覆盖两个预设、高对比、撤下主题、扩展窗口和附属资源、关闭重开、保存普通文件及会话恢复。
- [x] 3.4 完成相关静态分析、真实前端类型检查、`bun run --cwd src/clients/web build` 与完整 Workbench 构建，复用同批静态产物验证非 dev 入口可启动。按既有预算取少量原始端到端样本，区分首次初始化与暖场景；文件以正确正文可编辑、切换以新目标可实际操作、保存以原 owner 确认、主题以真实控件采用新外观为终点。留原日志、p95／max、样本规模、可关联 request_id 和未验证范围，不新增监控、探测或测试专用产品分支。
  - 同批 `workbench-typecheck-12.log`、`web-client-build-11.log` 及 `web-11/dist/build-receipt.json`，固定上游 `fc8954c90fe6`、源码 SHA-256 `32a43f3a16455984fc761fb7b0093bb7a6fa6b2c4ee6afc654e33b282ee02cf7`。`host-spec-license-01.log` 记录静态检查。
  - `host-interactive-latency-02.log` 用同批静态产物在真实 Gateway 上启动中文与英文工作台，分别 4.58／4.48 s。各 20 次三步暖导航的 p95／max 为中文 162／163 ms、英文 221／567 ms。约 128 KiB 首开 2 次 p95／max 均为 537 ms，暖开 10 次 p95／max 均为 335 ms，暖开会话 12 次 p95／max 均为 682 ms。首开样本量较小。
  - `host-workspace-switch-01.log` 经真实工作台命令交替切换 A/B。4 次从激活到快速访问打开新目标同名文件且可编辑的观测为 863／811／805／746 ms，描述性 p95／max 均为 863 ms。原始样本与每次激活的 request_id 在 `run-ae18791f7dcd` 的 `search-result.json`。同批 A/B 分屏保存由 B 确认，87.86 ms，request_id 为 `01a27526-426c-7e02-b200-4871a0a8e66f`。
  - `host-theme-performance-01.log` 中 20 次应用和撤下主题，真实控件采用主题的 p95／max 均为 808 ms，撤下均为 847 ms，菜单 132／154 ms，静态工作台启动 3.94 s。性能仅量测本机 Chromium 与回环 Gateway，原生行为另见 3.3。
- [x] 3.5 检查差异，删除双入口、临时转发、过时命令及设置文案；核对所需许可仍随发行。规格同步时确保前置搜索 delta 已落地或共同对照合并，避免恢复全根符号场景；保留未完成验收，不把 OpenSpec 校验计为产品通过。
  - 复查生产入口、原命令与消费者：旧常量仅用于空窗口存储身份派生，原生项目动作仅用于移除或明确拒绝。对照 `converge-quick-access-search` 的同名要求，本变更保留其取消语义并移除依赖全根 Provider 的场景。检查 `web-11/dist` 原样携带上游 MIT 许可及第三方声明（`host-spec-license-01.log`）。
