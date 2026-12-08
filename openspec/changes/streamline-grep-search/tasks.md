## 1. 迁齐模型文件发现与原导航合同

- [x] 1.1 全仓检索ls／glob／grep的注册、schema、模型提示、默认工具配置、技能、前端目录、测试和间接调用；核对修改路径AGENTS，保留他人改动，标出真正历史展示与可执行工具引用。
- [x] 1.2 在原glob schema接入可省略pattern及默认path，构建同一owner的list概览或search／glob请求；删除独立模型ls及运行别名，保留后端list和前端文件树，核实无悬空调用及工具配置项。
- [x] 1.3 在原协议加入content_output、counts及有界覆盖／受限原因，明确truncated且无cursor合法、candidate计量和可变视图续点；迁齐DTO／protobuf／Python／TS消费者，先完成真实类型检查，不新增平行API。

## 2. 替换递归发现并保留轻量概览

- [x] 2.1 原list改为有界逐项枚举，最多对当前页做展示排序；glob无参／仅path调用不进入深层，不为精确总量或前100项先枚举整树／整个宽目录，沿统一响应预算返回目录和文件。
- [x] 2.2 将glob／content候选发现替换为包内rg的有序NUL文件流，保留原glob语义，尽早下推可证明等价的模式及子树排除；删除相同操作的Python递归分支，不先产生完整候选列表或按mtime全局排序。
- [x] 2.3 将原目标、私有、symlink／reparse、权限、include／exclude、未保存覆盖和独立子树分区接入发现／准入；正文读取与结果计量前排除不获准对象，验证目标端实际执行及无本地fallback，不新建ACL平台。
- [x] 2.4 统一选定根内原生.gitignore／.ignore及default／respect／none行为，屏蔽父／全局／VCS本地exclude和外部rg配置；删除规则全文预审和重复解释，核验继承、否定、诊断、递归不跟随目录链接及显式目标归属。

## 3. 接入同一匹配引擎与短命生命周期

- [x] 3.1 沿原构建／依赖链组装固定rg／PCRE2及支持平台架构制品，开发／release同一定位；独立发行目录可运行，缺失／权限／架构／能力错误明确失败，无PATH、源码依赖或运行下载fallback。
- [x] 3.2 实现一个最小执行模块，流式发现→有界准入队列→显式文件批次匹配，至多一个发现加一个匹配进程，批次仅服从平台argv字节预算，匹配至多2线程、发现结束即提交当前尾批；共用NUL路径、stdin正文、stdout／stderr增量处理和取消回收，不每文件spawn、不建立执行服务。
- [x] 3.3 在同一引擎完成literal／PCRE2、大小写／smart case、自定义整词、多行、all_matches、上下文和码点／UTF-16转换；空候选也验证非法模式，不保留Python正则兼容解释器。
- [x] 3.4 files_with_matches／content／count实际决定执行与计量；高频文件不占满文件名额，count按完整文件行数且多行去重，只保留已结算计数，不物化全部片段再统计。
- [x] 3.5 原owner正文按现有ResourceFileReader预算进入stdin，保留精确引用、授权与生命周期，不反查私有磁盘路径、不额外落盘，不改变read_file及其它媒体／写入行为。

## 4. 统一部分结果、必要续点与最终回执

- [x] 4.1 按design区分主动工作预算和原传输硬期限，正常条数／响应字节／候选／主动时间及可识别原始输出保护到界返回已有可信结果；真实I/O／进程／协议／目标失败和取消保持实际终态，核实所有路径实际回收。
- [x] 4.2 复用无状态cursor，绑定查询及有效模式／引擎，保留页配额可调整；路径序列／当前文件变化明确stale，已消费整段文件及ignore不逐项审计，无法预算内建立可靠续点则partial且无cursor，不建搜索session或快照库。
- [x] 4.3 有界披露单文件过大、实际非文本／非法编码及skip；根无匹配仅在完整覆盖时成立，多页聚合不能抹掉先前缺口，不统计未扫后缀或重复补查精确总量。
- [x] 4.4 两模型工具删除旧预算参数，grep保留最小查询意图，删除默认根禁令；用既有请求字段落实100／1000条、50,000候选、2秒主动工作、512字节片段和min(32KiB,实际内联上限)最终回执，保留公共API原默认。预留完整ToolMessage／受限说明／可用cursor空间，移除后置grep formatter，不事后重跑或spill整份搜索结果。
- [x] 4.5 迁齐Workbench Search Provider和结果展示：不能仅按cursor为空判断完整，truncated无cursor提供缩小范围提示；前端list、SearchView／Search Editor、上下文、未保存模型覆盖及多根局部选项继续沿原owner。

## 5. 定向行为、真实性能与回收验证

- [x] 5.1 复用原导航和模型工具fixture，覆盖glob无参／仅path／pattern、grep只传pattern／缺词、空字符串、深层两万文件不被概览访问及宽目录受限结果；证明模型独立ls消失而后端list仍可用。
- [x] 5.2 核验三模式／磁盘与stdin、emoji／CRLF／多行／整词／上下文和UTF-16，正常预算分别到界仍保留有效结果；count中止不伪造当前文件总数，0命中partial不冒充无匹配。
- [x] 5.2a 经过真实模型入口核对预算字段：用≥12,000小文件及第10,001候选后的命中区分旧10,000限额；用长URI、中文长行、context及limit=1000核最终回执≤32KiB且不超过实际内联上限，512字节片段保持UTF-8及真实坐标，字节先到界仍保留受限说明／可靠cursor；公共API原默认及显式覆盖不被模型额度收窄。
- [x] 5.3 复用原HTTP／联邦集成装具，覆盖相对／绝对路径／URI、同名跨端文件、deny／私有／覆盖／子根、根内ignore及父全局不介入、链接、包含换行的文件名、精确工具输出和终端关闭；核真实序列化、owner及request_id。
- [x] 5.4 验证owner重建续点、路径变化stale、当前文件变化stale、已完成正文变化不触发历史审计、页配额变化和无法核续点的partial；用读取／stat证据证明无整段正文或元数据重审，不仅给helper手填metadata。
- [x] 5.5 故障覆盖空目标非法正则、退出1／异常退出、参数注入、缺制品／PCRE2、原始帧／输出保护、stdin／stdout背压、超时及用户取消；核心语义跑真实包内rg，故障可用进程替身，保留实际wait／管道释放证据。
- [x] 5.6 在真实Gateway／隔离工作区／Workbench验收概览、搜索、打开文件、未保存覆盖、多根与partial提示；客户端改动完成真实类型检查及 `bun run --cwd src/clients/web build`。
- [x] 5.7 按design固定普通概览、≤512KiB查询、5,000文件／≥100MiB有限搜索及受限fixture（更大输入或显式低预算），分别保留20个未筛选暖样本和冷读、覆盖、request_id、平台及p95/max；有限场景须结算应交付页，无匹配须完整覆盖，正常分页仍标partial，不用提前耗尽扫描预算取绿；受限场景不只测速度。所有测试带进程外超时／内存保护及既有产物路径，不跑reference_repo测试。

## 6. 物理清理与最小充分实现复审

- [x] 6.1 全仓迁齐后删除模型ls、旧glob／content递归分支、旧Python正文匹配、grep后置formatter、无用参数／前缀审计和对应死测试；保留list／path／fuzzy等真实消费者，历史ls展示不改写。
- [x] 6.2 同步已有相关文档及测试注释，删掉禁止正常根搜索、所有预算硬报错、规则全文预审和所有已消费文件变化使cursor失效等旧保证；不另写总结文档或自动迁移开发残留配置。
- [x] 6.3 集中完成受影响静态分析、协议生成一致性、真实TS类型检查和必要构建；明确未验平台与未通过阶段，不用局部helper、原生命令微测或全仓绿灯替代实际业务证据。
- [x] 6.4 从原实现重新推导最小实现，清理重复状态、权限校验、包装器、双引擎、全量自检和额外持久化；确认只用原owner与有界调用资源，校验OpenSpec并按真实证据勾选任务。

实施验收记录（持续补验）：
- Linux x64 独立 rg／PCRE2 制品脱离 PATH 运行通过；Windows／macOS 尚未实机验收。
- 原导航及模型默认工具定向133项、最新复杂glob语义、制品故障与生命周期23项、API／代理138项、Workbench Provider 45项通过；最新原生搜索24项及真实远端模型回执复验通过；保存原始输出于 `out/tests/temp/2026/11/29/native-search/artifacts/`。
- 真实Gateway 5,000文件／107,520,000字节暖样本：概览p95 55ms，单文件144ms，glob首100项98ms，grep首100项123ms，完整无匹配832ms。冷读无匹配在2027ms按主动预算如实返回partial，未满足5.7的完整覆盖验收；直接rg冷读同fixture约4–6秒，不能靠放宽预算或提前返回伪称通过。
- 后续公共API首轮验收确认5,000个Linux短相对路径含终止字节约60KiB，位于既有65,536字节argv预算内；固定256文件阈值却拆出20个串行匹配进程，比单一argv预算多19次spawn。已移除该重复阈值并保留Windows 12,000字节预算、候选／响应／线程／同时进程及deadline合同；原始失败证据位于`out/tests/integration/backend/agents/test_resource_navigation/runs/run-e223d7349039/`，最终5.7仍以新实现的真实复验为准。
- 最新真实Workbench类型检查、完整Web构建（79个内置扩展）、协议与应用层协议一致性、Ruff、OpenSpec strict均通过；联邦固定owner及模型长URI回执验收已通过。真实Workbench脚本达到complete、退出0且pageErrors为空，覆盖分屏／上下文／未保存备份／搬迁后owner恢复／完整错误诊断；外层测试在Gateway的stdin EOF正常停机阶段超出既有150秒期限，因此5.6仍未勾选，不将业务断言通过说成整项通过。

- 收尾复审：stderr诊断超限保持真实失败，并沿既有失败文本函数裁剪说明；正常stdout受限合同保留。设置测试改为等待原生粘贴命令完成后保存；通知测试从原生通知中心复制完整诊断，避免瞬时toast被后台通知替换。未更改Gateway停机实现或开发实例。

- P2循环审查三轮：修复混合include正向规则下推导致漏分支、文件名`-`被当stdin、长行命中坐标重复解码／投影越过工作预算、合法末尾cursor误报stale；新增9个真实原生／工具入口场景。未放宽路径变化拒绝或既有预算，也未增加新执行入口、状态库或兼容链路。
- 本轮最终回归分组正常退出：模型工具／导航146项、Gateway／API63项，共209项通过；Ruff和OpenSpec strict通过。先前组合执行达到100%后在收尾触发100秒外部超时，随后按相同场景拆组，分别保留120秒进程外保护、内存上限及卡顿栈输出完成验证。
- 5.6 最新复验 `run-6cc77cc53bcd` 完整通过，含 Gateway 停机。Search View 的真实请求返回 `partial/skipped_files/file_byte_limit` 且无 cursor，界面保留命中并提示缩小范围。打开定位、上下文、多根、未保存覆盖与恢复继续通过。原始收据位于 `out/tests/integration/clients/web/quick_access/test_text_search/runs/run-6cc77cc53bcd/`；使用 `openspec_completion/artifacts/build02` 的产物及 `typecheck-02.log` 的真实类型检查。
- 5.7 最新正式复验 `run-364b8ef44329` 在 Linux x64 的真实 Gateway／Backend 通过。5,000 文件／107,520,000 字节，每项 20 个暖样本；概览、单文件、glob 首 100 项、grep 首 100 项及完整无匹配的 p95／最大值分别为 18.58／19.19、97.00／118.40、96.95／109.56、1666.67／2160.57 和 1056.26／1154.98ms。无匹配的冷读为 7126.69ms，完整覆盖且无游标。限制为 7 个候选时，有匹配交付 7 项，零命中仍标 `partial/scan_limit`，两者均有续页游标，暖读 p95 分别为 55.38、51.87ms。超过旧候选数的模型查询与长回执另由 5.2a 覆盖。完整样本、请求 ID、覆盖及平台在 `out/tests/integration/backend/agents/test_resource_navigation/runs/run-364b8ef44329/`，命令、源码指纹和退出码在 `out/tests/temp/2026/11/30/openspec_completion/artifacts/grep-performance-02.log`。表中的性能阈值按暖样本判定，冷读单列。
