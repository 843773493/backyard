## Context

[Buf 模板](../../../buf.gen.yaml)为 Node SDK 和 Web 分别生成 Protobuf-ES 的 JS 与声明，以及 ts-proto 的 JSON 转换 TS。评估时两组对应的 60 和 32 个文件逐字节相同，每套约 3.76 MiB。Workbench 还直接引用 Web 私有目录。

以 `d35ea6a01` 的隔离副本提取 Web 和 Workbench 的运行时协议导入，用 esbuild 构建单一浏览器入口。现状、直接共享、共享且统一解析的压缩 JS 分别为 390666、448333、390666 字节，gzip 分别为 99247、114260、99247 字节。首尾内容一致。该样本仅用于定位重复引入的风险，完整 Workbench、Vite 和插件仍需实际验收。

## Goals / Non-Goals

- 一份版本化协议源，每种 JS 绑定一份生成源码，每个执行环境一份实际运行库。浏览器可独立消费，不加载插件宿主。
- 保留 Node SDK 原有公开导入、离线插件交付和 Python wheel。不同进程可各自携带运行库。无需发布新 npm 包、引入新服务或为未来客户端预写适配。
- 保留两种绑定的语义和生成器。应用 DTO、业务校验、SSE 验证器及 OpenAPI 仍归原入口。无协议字段、持久格式或 Python 依赖升级。

## Decisions

### 1. 单次生成与包边界

以 `packages/protocol` 作为私有 Bun workspace，按 `@backyard/protocol/protobuf/<域>/<版本>/<模块>` 和 `@backyard/protocol/json/<域>/<版本>/<模块>` 导出 ESM 子路径，保留生成器所需的内部相对布局和 Google 类型。按需导入，不设置拉入所有描述符的聚合入口。包不依赖 `app/`、客户端、Node SDK 或平台 API。Web 直接依赖完整插件 SDK 会将客户端绑定到宿主构建和入口约定，因此共享源放入独立目录。

[生成脚本](../../../scripts/generate_protocol.mjs)与 Buf 模板统一调整输出根。保留 Python 与 pyi、Protobuf-ES、ts-proto 各自用途。检查、差异更新、过期文件清理及生成目录指引只覆盖其负责的产物。生成失败不破坏上次成功输出，纯 check 不回写、不导入应用。迁出 Web 的 TS 绑定时保留 `sse_runtime_schemas.json` 的应用归属，核对[事件生成](../../../scripts/generate_sse_runtime.mjs)及[应用校验](../../../scripts/check_protocol_application.mjs)的实际路径。严禁整目录删除混放的资产。

### 2. 运行库的版本和模块身份分别核验

首次统一采用 Web 已锁定的 `@bufbuild/protobuf@2.16.0`。私有协议包的直接依赖是版本核对依据。根、Web、Node SDK 和 [Developer Tools](../../../plugins/developer-tools/package.json) 等独立安装单元按实际直接使用关系精确声明相同版本，冗余直接依赖在无消费者时删除。Bun 更新对应锁，校验各自的冻结安装和注入 SDK 归档后的插件暂存锁。以后升级改声明并同步核对，不在检查脚本另写版本常量。独立包不能依赖根 workspace 的 override 才能解析正确。

根锁中本地 `@bufbuild/protoc-gen-es` 和 `@bufbuild/protoplugin` 带有精确的开发依赖。核清实际用途，确认无使用后移除未用直接依赖。保留确有需要的构建工具自己的兼容依赖，不强制覆盖其传递版本。Buf 远端插件、Buf CLI、Python protobuf 和 JS 运行库各有版本边界。不得为了数字一致擅改生成器或协议语义。

对 Vite、正式 esbuild 和运行时分别检查包根、导出子路径及模块身份，覆盖 `@bufbuild/protobuf`、`/codegenv2` 和 `/wkt`。同号的两个物理目录也可能导致重复装入。优先沿标准包解析共享实际模块，必要时由两个构建入口复用同一解析规则，保留 package exports，不能用目录字符串替换破坏子路径。以 Vite 模块图、实际浏览器加载和生产构建输入贡献核实。分块可以共享依赖，按同一运行环境内重复的实现判断，不能只数 chunk 或锁条目。

### 3. 开发、发行与缓存

- Web、Workbench 与共享客户端改用公开子路径，迁齐源码转换、类型检查投影、测试和生成审计。核对 [Vite 文件范围](../../../src/clients/workbench/scripts/devConfig.mjs)、[构建凭据](../../../src/clients/workbench/scripts/build-receipt.mjs)与增量监听。只放行所需包目录。保持首屏无额外全量导入。
- Node SDK 从上述唯一生成源准备自己的公开子路径。开发编译和发行编译使用同一输出映射，SDK 内部沿自身公开子路径或包内相对引用消费。JS、声明和内部依赖在制品内可解析，保留 `@backyard/plugin-sdk/generated/backyard/*` 和 `@backyard/plugin-sdk/generated-json/backyard/*.js`。不得让已安装插件自行解析私有 workspace、依赖 checkout 或临时下载协议。制品内的编译输出不作为仓库内第二份生成源。
- [SDK 装配](../../../scripts/plugins/build-sdk.mjs)在读取可变源码时一次冻结所需协议文件、包导出、编译配置、实际依赖锁与构建脚本。摘要与编译消费同一份输入。沿[原 SDK 构建](../../../sdk/node/build.mjs)保留严格类型检查与同一 Program 发射、watch 增删、成功后更新以及开发归档与发行声明的区别。Workbench 与 SDK 各自的输入指纹涵盖其实际协议依赖，插件继续沿 SDK 归档摘要失效。无变化不强制重建。运行时普通请求不计算构建摘要。

### 4. 验收边界

真实 Web 与 Electron 共用的 Workbench 构建要比较同一版本下的协议相关输入、压缩和 gzip 字节，解释与基线的差异。覆盖运行时解析和纯类型导入、JSON 字段命名及可选值、oneof、字节转换、未知字段和插件命令回执。沿[插件装配](../../specs/plugin-source-packaging/spec.md)与[独立 SDK](../../specs/background-maintenance/spec.md)验证仓库外消费。依照[交互预算](../../specs/interactive-latency-budgets/spec.md)从请求开始计到完整结果或真实界面可操作，包含排队、内部调用、校验、重试和序列化。构建与外部等待单列，不将源码减少换算成用户端节省。

## Risks / Trade-offs

- 路径变化可能留下只在投影、监听或独立装配时才触发的引用。全仓检索动态导入、路径拼接、快照与构建白名单，并用负例检查重复生成和错误解析。
- 同版本多实例或不同版本混用都可能通过类型检查。对照实际模块图和冻结安装结果，两类异常分别验证。
- 共享源码会影响两个构建缓存。测试仅改变协议且 SDK 版本不变时的失效，并确认未变化输入复用。

## Migration Plan

先取得基线并统一运行库，再将生成、消费、SDK 装配、检查与旧目录下线作为同一完整切换交付。与[共享基础设施](../clarify-shared-infrastructure-entrypoints/design.md)协调 SDK 构建与测试修改。正式发布沿[组件配套验证](../add-windows-component-updates/design.md)。需要撤回时整体回退对应源码、锁和制品，不保留旧私有路径转发。
