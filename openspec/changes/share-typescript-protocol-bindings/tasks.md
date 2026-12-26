## 1. 基线和运行库统一

- [x] 1.1 核对生成文件、静态与动态导入、Workbench 源码转换、类型投影、独立插件和发行入口。在同一源码基线记录生成体积、实际解析版本、浏览器加载和完整构建的压缩及 gzip 字节。 同一基线两套各 92 文件、3,938,120 字节，实际 2.14.0/2.16.0。protocol-browser 基线完整 JS 压缩与 gzip 为 40,569,148/10,227,707 字节，见 base-size.json、base-recovered-dev.json；同期业务有变化，不单独归因。
- [x] 1.2 建立私有 `packages/protocol` workspace 声明，以 `@bufbuild/protobuf` 2.16.0 为初始基准。迁齐根、Web、Node SDK、Developer Tools 等实际直接依赖，使用 Bun 同步独立锁，核实本地生成工具的去留和传递依赖。 各安装单元锁和实际解析见 protocol-bindings 的 install.log、freeze.log 和 app3.log。
- [x] 1.3 沿原依赖与装配检查核对精确版本、冻结安装和插件暂存锁，覆盖版本范围相容但实际解析不同的反例，避免用根 override 掩盖独立安装失败。 freeze.log、assemble3.log 覆盖冻结安装、两插件生产暂存锁和实际版本漂移。

## 2. 生成与消费整体切换

- [x] 2.1 调整 Buf 模板、生成脚本、包导出和目录指引。每种 JS 绑定只生成一次，保留 Python 输出与 Google 类型。验证生成失败、缺失、孤立文件、重复目录与只读 check。 contracts.log 覆盖生成失败、缺失、孤立文件、旧目录重复和只读核对。
- [x] 2.2 切换 Web、Workbench、共享客户端、源码转换、类型投影与测试引用。更新 Vite 访问范围、开发监听及生产构建指纹，验证协议包能独立用于浏览器。 新 Vite 实测 18 个协议模块，旧生成目录请求数为零。构建缓存用例覆盖仅改协议，完整构建和 295 份投影类型检查通过。
- [x] 2.3 将 Node SDK 开发、watch、严格类型检查和发行装配接到同一生成源，保留原 SDK 公开子路径。把协议文件、导出和编译输入纳入同一冻结快照，验证协议单独变化、失败后恢复、删模块和无变化缓存复用。 freeze.log、concurrent.log、assemble3.log 覆盖监听、同输入并发发布及复用。
- [x] 2.4 迁齐生成审计、契约样例、应用检查和构建脚本，移除 Web 与 Node SDK 旧生成源码及旧私有路径。保留应用事件 Schema 和验证器，确认无转发别名或手写协议副本。 app3.log、contracts.log、fingerprints.log 覆盖应用校验、协议样例与发行指纹。
- [x] 2.5 在 Vite 和正式构建检查运行库及子路径的模块身份。覆盖同版本不同实体重复装入的反例和多分块合法共享，检查实际浏览器加载与构建输入贡献。 Vite 实测只有一套 2.16.0 ESM。09:05 冻结输入的正式构建按各分块实际贡献计 102,775 字节，79 个内置扩展。bundleCache.test.mjs 覆盖跨分块共享及同版本多路径、混用格式的拒绝。

## 3. 配套交付验收

- [x] 3.1 运行 Buf 格式、依赖、真实基线 breaking、`check:protocol` 和安装当前 SDK 后的 `check:protocol:application`。验证 Python、浏览器与独立 Node 消费同一批协议样本，涵盖 JSON、oneof、字节、可选值和错误路径。 samples.log 记录 Python、Chromium、无网络独立 Node 的同一批数据。proto-check.log 对照 d35ea6a01，唯一 breaking 是 unify-thread-directory-and-activity 明确移除的 ChildThreadSummaryDTO.status，原编号 9 和名字均已 reserved。
- [x] 3.2 验证 Node SDK 严格类型检查及发行归档，在仓库外核对声明、ESM 子路径与运行依赖。装配 Developer Tools 和 Gateway Channels，隔离开发路径及外网后验证本地启动和协议交互。 assemble3.log、types.log、offline2.log 记录发行归档、Docker 断网严格类型检查和两个插件真实启动、状态与关闭回执。
- [x] 3.3 执行真实 Workbench 类型检查、完整 Web 构建和主题检查。对照开发与正式构建的真实会话和插件状态，记录首次读取及至少 20 次暖读的规模、request_id、原始样本、p95/max、可操作时间和协议体积，沿用原预算。 protocol-browser 的 new-browser-dev.json、new-browser-prod.json 记录两入口首读及各 20 次暖读。Composer 就绪分别为 1387/1825 ms，明暗对比度各 6 项、0 警告。旧正式版首次 2912 ms 超预算，旧开发基线存在取样差异，不能把体积和耗时差异单归因于协议。
- [x] 3.4 按仓库规范用进程外保护记录命令、源码版本、退出码和未验范围。复核改动和缓存失效范围，清理重复声明与非必要构建步骤，更新相关指引并通过 OpenSpec strict。 证据见 `out/tests/temp/2026/12/26/protocol-bindings/artifacts/`。sdk-final.log 的 3 项归档验收及并发复用共 83 条断言通过，strict.log 核对 OpenSpec 与 Ruff。原 120 秒保护不足以覆盖多次严格编译，Node 归档用例调整至 240 秒，原断言保留。未单独在 Windows 原生复跑。
