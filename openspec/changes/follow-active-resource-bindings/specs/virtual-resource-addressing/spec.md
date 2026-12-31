## MODIFIED Requirements

### Requirement: scope 必须取自定稿闭集且 scope_id 对所有 scope 必填

URI 的 scope MUST 取自**定稿闭集** `workspace` | `user` | `gateway` | `inline`（依据权威表：`builtin` 正名为 `inline`；`user` 为本次新增；`memory` 已移出）。该闭集与每个 scope 的 scope_id 取值来源 MUST 由本 capability 的**唯一一张表**规定，其它模块与 change MUST NOT 自行发明 scope 名或 scope_id 语义。该表 MUST 与 `multi-workspace-backend-mounting` 的挂载模型保持一致（其 `workspace` scope 的 scope_id 与显式 HTTP 寻址的 workspace_id 同源）；本 capability 与该 change MUST NOT 各自定义 scope_id 取值语义，取值规则一律以本表为唯一出处。

`memory` 不是 URI scope，MUST NOT 出现在闭集内。解析器 MUST NOT 保留两点式 `backyard://memory/{scope}/{name}` 特例分支或对应构造函数；该形态缺少 `resources` 固定段和 kind，MUST 以 `unknown_scope` 类拒绝码明确拒绝，不得接受或产出。

`scope_id` 段 **MUST 对所有 scope 都出现且必填**，MUST NOT 只对某个 scope 必填。`scope_id` MUST 由**真实身份推导**，MUST NOT 硬编码字面量，MUST NOT 依赖隐含上下文（依据权威表）：

- `workspace` → 真实 workspace_id；
- `gateway` → 真实 gateway_id，取值来源与注入 owner MUST 遵守本 capability 的 requirement「gateway scope 的 scope_id 由 Gateway 身份文件按请求注入推导」；
- `inline` → 内置 Skill 逻辑地址取已核验 manifest 的 distribution，其他资源取真实 distribution_id，来源与编码 MUST 遵守本 capability 的 requirement「inline scope 的 scope_id 由 manifest 的 distribution 与 version 定稿推导」；
- `user` → `local`，这是单用户本地程序的明确约定，MUST NOT 虚构用户名；身份由 `app/core/user_identity.py::user_scope_id` 单点提供，经 `ResolutionContext.user_scope_id` 显式传递并由 owner 校验。

「当前工作区」不是寻址概念，MUST NOT 作为持久化数据的隐含前提。其它工作区 MUST 复用 `workspace` scope 加另一个 `workspace_id` 表达，MUST NOT 引入新 scope。

#### Scenario: scope_id 对所有 scope 必填

- **WHEN** 系统构造或解析任意 scope 的 URI
- **THEN** 路径中 MUST 出现显式 `scope_id` 段；任何省略 `scope_id`、或依赖「当前激活工作区 / 当前 gateway / 当前发行版」补齐缺省 scope_id 的解析一律被拒绝

#### Scenario: workspace scope 的 scope_id 是真实 workspace_id

- **WHEN** 解析一个 `workspace` scope 的 URI
- **THEN** `scope_id` 段被解释为真实 workspace_id；同 gateway 下的其它工作区就是另一个 `workspace_id`，不新增 scope

#### Scenario: 工作区身份文件拒绝保留来源与错误归属

- **WHEN** 唯一身份owner解析、读取或首次创建工作区身份文件失败，内容损坏、目标不是文件或显式绑定的UUID冲突
- **THEN** 原入口明确拒绝，普通异常只含`artifact=workspace_identity`、阶段、已校验UUID或适用的原生错误事实；位置及原始异常只留诊断，错误类别、系统错误码、直接cause和解码坐标保持。日志输出再次失败时，完整次错附到原异常，普通消息只追加次错类别，不替换原失败。fdopen成功前，创建者持有原描述符的关闭责任，失败或取消仍收尾；关闭再次失败必须保留主错及收尾错。失败不把损坏身份当作缺失、不覆盖并发创建的文件；并发已创建时仍由原读取入口核对，读取失败不被重复包装为创建失败，修复输入后原入口可重试

#### Scenario: gateway 与 inline 的 scope_id 由真实身份推导而非硬编码

- **WHEN** 系统为一个 `gateway` 或 `inline` scope 构造 URI
- **THEN** `gateway` 的 `scope_id` 取真实 gateway_id（而非字面量 `local`）、`inline` 的 `scope_id` 按资源种类取真实 distribution 或 distribution_id，不能与 gateway 共用 `local`；后者按 requirement「inline scope 的 scope_id 由 manifest 的 distribution 与 version 定稿推导」的编码规则从 manifest 推导

#### Scenario: user scope 的 scope_id 是单用户约定值 local

- **WHEN** 系统为一个 `user` scope 构造 URI
- **THEN** `scope_id` 为 `local`，并显式以「单用户本地程序」解释该值，不虚构用户名或细分身份

#### Scenario: inline 取代 builtin

- **WHEN** 系统需要表达发行包内置层的资源
- **THEN** 它使用 `inline` scope，并 MUST NOT 继续产出或接受 `builtin` 作为 scope 名，也不保留 `builtin`→`inline` 的运行时别名

#### Scenario: 未知 scope 被拒绝

- **WHEN** 解析遇到闭集以外的 scope 段（含 `memory`、`session`、`sqlite`）
- **THEN** 系统返回 scope 未登记的结构化拒绝码，且不尝试任何猜测映射

#### Scenario: memory 特例分支必须被物理移除并以 unknown_scope 拒绝

- **WHEN** 调用方提交 `backyard://memory/{scope}/{name}` 一类两点式字符串
- **THEN** 解析器侧 MUST 已物理移除该两点式特例分支，并以 `unknown_scope` 类拒绝码 fail-closed 拒绝；MUST NOT 按 URI 解释该字符串，MUST NOT 为其定义 scope_id

### Requirement: inline scope 的 scope_id 由 manifest 的 distribution 与 version 定稿推导

内置 Skill 及其配套文件 SHALL 使用 `backyard://inline/{distribution}/resources/skills/{entry}/SKILL.md` 及既有相对文件模板。目标必须核验完整 manifest，使用声明的 distribution 和登记的稳定条目生成逻辑地址，同时单独冻结由 distribution 与 version 推导的真实发行身份。不得把 `current`、`latest` 或本机默认值作为 scope_id。

其余 `inline` 资源的 `scope_id` 及内置 Skill 对应的精确发行身份 MUST 由该发行包的 runtime manifest（`packages/launcher/runtime-manifest.schema.json`）中的 `distribution` 与 `version` 两个字段**确定性推导**，MUST NOT 取自目录名、安装路径或任何随环境变化的量（否则跨 gateway 与跨机器寻址从根上不成立）。

以下编码规则仅适用于精确发行身份及使用该身份的 scope_id。

**为什么需要编码**：URI 动态段的闭合 charset 为 `[A-Za-z0-9_-]`（`grammar.py:23` 的 `_NAME_CHARSET`），MUST NOT 放宽。而 `version` 的实测形态是语义化版本（发行包 `version` 取自根 `package.json` 的 `version`，实测为 `0.0.2`），**含点号 `.`，不在 charset 内** —— 直接拼接（如 `source-development-0.0.2`）会被 grammar 以「含未登记字符」结构化拒绝。因此 MUST 在 charset 内选择编码，MUST NOT 放宽 charset 或新增转义后门。

**编码规则（定稿，唯一方案）**：令 `distribution`、`version` 取 manifest 原值；`version` 的合法字符集为 `[A-Za-z0-9.-]`（即 semver 标识字符集 `[0-9A-Za-z-]` 加 `.`，**不含 `_`**——semver 的 pre-release/build 标识本就只允许 `[0-9A-Za-z-]`，`_` 从不是合法版本字符）。编码为 `.`→`_` 的**单射**映射：`scope_id = distribution + "-" + version.replace(".", "_")`。唯一实现是 `app/core/distribution_identity.py` 的 `_VERSION_PATTERN`、`encode_version` 与 `load_distribution_id`，已由 `f3bd8213` 落地。

- 实测：`(source-development, 0.0.2)` → `source-development-0_0_2`；`(npm, 1.0.0-beta.1)` → `npm-1_0_0-beta_1`。
- 单射性：因合法 `version` 已排除 `_`，编码结果中的 `_` 只可能由原点号产生，故不同 `version` 必得不同编码（穷举断言见 `tests/unit/core/test_distribution_identity.py`）。早先尝试的「先 `_`→`__`、再 `.`→`_`」双步转义**不是单射**（`_` 本就在旧 charset `[A-Za-z0-9._-]` 内，与原点号同码），已由 `f3bd8213` 删除，MUST NOT 恢复。

**MUST 同时满足的编码性质**：

- **在 charset 内**：结果只含 `[A-Za-z0-9_-]`；`distribution` 实测为闭合枚举 `source-development` / `source-installed` / `npm` / `standalone`（均在 charset 内、无点号）；
- **单射（等价于无碰撞）**：不同 `(distribution, version)` 组合必得不同 `scope_id`；该单射性由 `.`→`_` 在排除 `_` 的合法 `version` 上成立来保证，MUST NOT 依赖任何解码/还原步骤。若要由 `scope_id` 拆分回 `(distribution, version)`，拆分点 MUST 由闭集 `distribution` 枚举做**最长前缀匹配**决定，MUST NOT 用「首个 `-`」裸切（`distribution` 自身含 `-`，如 `source-development`）；枚举内任一取值都不是「另一取值 + `-`」的前缀，故拆分唯一。
- **稳定**：同一发行包在任意机器、任意安装路径下算出逐字相同的 `scope_id`（只依赖 manifest 两字段）。

**`version` 合法形态**：MUST 只含 `[A-Za-z0-9.-]`（semver 形态，**不含 `_`**）；含 `_` 或其它字符（如 `+` 构建元数据、空格、`/`）时 MUST fail-closed 显式拒绝，诊断日志保留实际值。普通错误 MUST 说明字段、合法规则及逻辑 artifact/阶段；非法字段值按其来源保护，不因诊断安装位置含路径单独拒绝；MUST NOT 放宽 charset、MUST NOT 静默丢弃或替换、MUST NOT 回退默认值。唯一实现见 `app/core/distribution_identity.py` 的 `_VERSION_PATTERN` 与 `load_distribution_id`（`f3bd8213` 已把含 `_` 的 `version` 改为显式报错，MUST NOT 重新放行）。

**缺失时 MUST fail-closed**：`distribution` 或 `version` 缺失（含空串）时，系统 MUST fail-closed 拒绝构造 `inline` 的 `scope_id` 并显式报错，MUST NOT 回退为 `local`、「当前发行版」或任何虚假默认值（AGENTS.md「永不返回虚假的默认值」）。开发态（`source-development`）也 MUST 走同一 manifest 路径，MUST NOT 为其单开默认分支。

#### Scenario: inline scope_id 从 manifest 确定性推导

- **WHEN** 系统为配置等以发行身份定位的 `inline` 资源构造 URI
- **THEN** `scope_id` 由 manifest 的 `distribution` 与其 `version` 按上述编码规则算出（如 `source-development` + `0.0.2` → `source-development-0_0_2`），不含目录名或安装路径

#### Scenario: 带点版本号不得直接拼接

- **WHEN** `version` 含点号（如 `0.0.2`）而被直接拼进 `scope_id`（如 `source-development-0.0.2`）
- **THEN** grammar MUST 以「含未登记字符」结构化拒绝；系统 MUST 改用 charset 内的编码规则，MUST NOT 放宽 charset、MUST NOT 新增转义后门

#### Scenario: 编码单射且不同 (distribution, version) 不相撞

- **WHEN** 给定两个不同的 `(distribution, version)`
- **THEN** 它们算出的精确发行身份必不相同（单射）；该性质只依赖「合法 `version` 不含 `_`」这一 charset 约束，MUST NOT 依赖任何解码/还原步骤来保证

#### Scenario: 含下划线的 version 必须 fail-closed

- **WHEN** manifest 的 `version` 含 `_`（如 `1.0.0_beta`）或其它 `[A-Za-z0-9.-]` 外字符
- **THEN** 系统 MUST 显式报错拒绝构造 `inline` 的 `scope_id`，诊断保留实际值，普通错误说明字段和合法规则；MUST NOT 放宽 charset 把 `_` 纳入、MUST NOT 静默丢弃或替换该字符、MUST NOT 回退为 `local` 或任何默认值

#### Scenario: 发行身份初始化失败保持原身份合同

- **WHEN** manifest 定位、原生读取、UTF-8/JSON 解码或身份字段校验失败
- **THEN** 原身份 owner 明确拒绝，普通错误及模型工具结果只公布 `artifact=runtime_manifest`、失败阶段、字段或规则与适用的原生错误事实；安装位置、非法原值及完整原异常留诊断，原生异常保留类别、错误码与直接 cause。失败不修改 manifest、不产生默认身份；修复原输入后同一同步/异步文件工具沿原 owner 恢复访问，不建立另一 manifest reader、URI 编码或缓存身份

#### Scenario: 跨机器与安装路径稳定

- **WHEN** 同一发行包安装在不同机器或不同路径
- **THEN** 算出的 `inline` `scope_id` MUST 逐字相同

#### Scenario: manifest 缺字段时 fail-closed

- **WHEN** manifest 的 `distribution` 或 `version` 缺失或为空
- **THEN** 系统显式失败并报出缺失字段，MUST NOT 使用 `local` 或任何默认值代替

#### Scenario: 内置 Skill 升级不改变跟踪地址

- **WHEN** 同一目标从一个 standalone 发行包升级到另一版，均声明相同 Skill 条目
- **THEN** 新引用沿用同一逻辑 URI，解析结果记录不同的发行身份。原 inline 配置地址仍按发行版本区分，指定旧版的引用不能打开新版冒充原件

### Requirement: kind 闭集定稿且描述符闭集独立不可混用

URI kind 闭集 MUST 为 `agent-spec` | `skills` | `config` | `session` | `files` | `attachments` | `workspace` | `folder` | `browser-captures` | `plugins`。`attachments` 只允许 workspace scope，目录根为 `backyard://{gateway_authority?}/workspace/{workspace_id}/resources/attachments/{attachment_id}`，其后按同一文件路径段规则访问 child；原件与预览只读，派生区复用原文件 owner 的写入能力。`files` 用于 `workspace` scope 的文件树根 `backyard://{gateway_authority?}/workspace/{workspace_id}/resources/files/root`，以及 requirement「原生目录根绑定必须由目标 Gateway 唯一持有」登记的 `gateway` scope 原生目录根；`workspace`/`folder` 沿用现行领域导航模板。config 定位配置逻辑来源，session 定位领域对象或由原 owner 公布的产物引用，二者不得被文件工具自行解释成私有目录。`browser-captures` 只允许 workspace scope，URI 指向浏览器 owner 已保存的一份截图或录制，公开精确单文件读取能力。

语法 kind 与语义来源描述符 kind MUST 分开：描述符仍只有 `agent-spec`/`skills`，普通 files 导航不会创建来源描述符。后续扩展必须先在本 owner 更新模板和能力，不存在通用未知 kind fallback；旧 memory 两点式仍拒绝。

#### Scenario: 工作区文件树有正式根

- **WHEN** 用 files/root 定位某个已明确指定工作区的源码树
- **THEN** owner 以 URI/身份解析到目录根并返回目录 shape、规范 URI 与操作能力，可按公布的 child path 规则导航；解析结果和普通 DTO MUST NOT 返回物理根，实际文件访问只在原生 owner 本地使用 root binding，且不依据当前激活工作区替换 scope_id

#### Scenario: 未登记 kind 或 scope 组合被拒绝

- **WHEN** 使用未登记 kind 或在 user/gateway/inline scope 使用 workspace files 根
- **THEN** owner 显式拒绝，不回退为本地普通路径

#### Scenario: 描述符闭集不因目录导航扩张

- **WHEN** 普通 files 目录列举或搜索返回许多文件
- **THEN** 系统不将 files 加入语义来源描述符闭集，也不逐文件建立来源或长期身份

#### Scenario: 工具截图可作为图片继续读取

- **WHEN** `screenshotPage` 成功，模型把回执的 `screenshot_uri` 传给 `read_file`
- **THEN** 目标工作区按同一截图的原保留期读取 PNG，复用已有模型图片预览。具备视觉能力的 Responses 模型收到 `input_image`，纯文本模型收到文本占位符。截图 URI 无目录浏览、追加子路径或写入能力。

#### Scenario: 用户打开浏览器截图引用

- **WHEN** 用户在会话中打开浏览器截图或录制 URI
- **THEN** 客户端沿原连接和工作区从浏览器产物入口按需预览或下载，可复制原 URI。关闭后释放临时预览，过期或拒绝时展示实际错误，不把产物交给普通文件树解析

#### Scenario: 插件绑定地址仅定位声明范围

- **WHEN** 为 Gateway 或工作区内已登记插件生成地址并从另一端打开
- **THEN** 使用原 authority 规则与 `{scope}/{scope_id}/resources/plugins/{binding_key}`，仅允许 gateway 与 workspace 范围。目标 owner 定位该插件绑定和允许的管理操作。拒绝附加文件路径、错误范围、伪造键和未授权目标，不按包目录访问，不追加来源描述符种类

### Requirement: 插件 Skill 及配套文件必须复用技能资源寻址

plugins[].contributes.skills 的 SKILL.md、相对引用文档／示例和目录导航 SHALL 接入现有 Skill／文件资源 owner，由其正式登记合法展示 URI 和读取／列举／搜索能力；使用 skills kind，不恢复 VSIX extensions 包根、不由插件或 UI 拼接 grammar。Skill 的来源绑定 SHALL 保留原生 Gateway、启用范围、包版本／摘要、plugin_id 和贡献身份；内容 revision 与服务 instance_id 分离，服务重启不重命名技能资源。逻辑来源切换和历史冻结读取 SHALL 由原来源及上下文 owner 按实际版本解析，不能仅按同名新包重定向。

读取相对配套文件 SHALL 限于原贡献合法目录和精确目标，沿原认证资源链解析，不暴露物理安装路径或复制到工作区。读取／列举／搜索不触发 skill_load、不执行包脚本，也不自动跟踪；未登记能力或失效来源明确拒绝。

#### Scenario: 远端 Skill 配套文件与实例重启
- **WHEN** A 经 Relay 打开 B 的 Skill 并读取其相对示例，期间 B 服务重启
- **THEN** 示例仍由 B 原资源 owner 按原贡献和版本读取，展示 URI 不包含端口／实例或 A 本地路径；读取不激活 Skill，非法越目录引用明确拒绝

#### Scenario: 贡献随绑定切版，配套读取保持一致

- **WHEN** 一个请求已定位 A 版 Skill，其后同一贡献切换到 B 版，再读取 A 引用的配套文件
- **THEN** 已冻结的文件引用只能读取获准保留的 A 版或明确报不可用。新读取沿同一逻辑 URI 解析 B，旧版身份及授权不会转移到新版

## ADDED Requirements

### Requirement: 资源逻辑地址按目标生效绑定解析

统一寻址入口 SHALL 对插件绑定和 Skill 提供无版本逻辑 URI。未指定版本时，只解析原目标已生效的绑定。指定版本时 MUST 按同一来源、范围和精确修订校验。绑定版本、发行身份、内容 revision、包摘要和实例身份按原领域合同独立携带，不向 URI 拼版本、query、fragment 或可变别名。授权、可用性和操作能力由目标 owner 判定，URI 本身不提供授权。

插件绑定的 `binding_key` SHALL 使用原生 gateway_id、范围、workspace_id（Gateway 范围为 null）、package_id 和 plugin_id 的有序规范 JSON 数组计算 SHA-256 小写十六进制值。插件 Skill 沿用原 Gateway skills 模板及 `plugin_` 前缀，身份输入使用同一组字段再追加 contribution_id，排除包版本、包摘要、运行实例和路径。目标须按真实绑定和贡献核验，保留工作区隔离。现有 Skill 名称、用户／网络及工作区来源不得与发行或插件身份混用。键由同一 owner 生成并随已发布目录提供，不新增持久映射表。

#### Scenario: 相同地址分别读取当前版本和固定版本

- **WHEN** 当前绑定为 B，已安装更高版本 C，历史请求指定 A，另一个工作区仍固定到 A
- **THEN** 默认读取返回 B 及其真实修订。指定 A 仅返回可核实且获准的 A 或明确失败，另一工作区仍解析 A。回滚生效后新默认读取跟随回滚版本，已冻结读取不变

#### Scenario: 逻辑身份跨包升级稳定且不串来源

- **WHEN** 同一插件升级或更换安装位置，另一 Gateway、另一工作区、同包另一插件或不同贡献提供同名 Skill
- **THEN** 原贡献的逻辑 URI 保持不变，各独立来源的地址不同。禁用、撤权、身份冲突或来源缺失时不得改投同名条目。旧式携带版本语义的引用不得被解释为当前版本选择器
