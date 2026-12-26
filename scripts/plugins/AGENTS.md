# 目录用途

存放自有插件包、SDK 发布制品和产品 SDK 依赖准备的仓库级入口。完整插件目录由各包的 `assemble.mjs` 装配，本目录封装发行 ZIP。

# 可修改内容

- 可以维护调用包内装配入口的 ESM 发布脚本及其 ZIP 封装。
- 可以添加目标运行时、插件文件清单与产物校验。

# 不可修改内容

- 不在这里实现插件业务或进程生命周期。
- 不把发布期依赖准备转成 Gateway 安装期安装；安装只校验随 ZIP 分发的运行时与依赖。
- 不手写 ZIP 格式或把包产物写入源码目录。
- 不维护产品源码副本。

# 规范

- 插件 ZIP 打包入口从仓库根运行，由调用方显式提供输出路径。
- 包文件清单必须显式且有界；发布 ZIP 包含锁定并预构建的运行依赖，包入口与传输服务由标准插件启动验收解析，不再扫描源码导入。
- 使用仓库已安装的 ZIP 库，失败时立即抛出明确错误。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

- `build-sdk.mjs` 构建 Node tarball 或 Python wheel，按内容摘要保留归档，并纳入共享日志合同。版本来源见 [SDK 目录指引](../../sdk/AGENTS.md)。`prepare-product-sdk.mjs` 同步产品 Bun workspace／uv editable 引用与生成日志资源，`--check` 只核一致性，不改清单、锁或生成资源，不构建 SDK。不导入应用或待安装 SDK。
- `export-python-requirements.mjs` 为产品发行导出锁定依赖，排除 Backend 本地 editable 项并加入当前 SDK wheel 及真实摘要；不改变插件安装规则，不让开发目录进入产品制品。
- 运行型插件由包内装配入口将 SDK 放入 `vendor/sdk/<sha256>/`，按相应的 Bun 或 uv 锁准备依赖。依赖缓存按准备输入复用，完整制品身份仍随业务源码变化。

- Node SDK 归档共用 `sdk/node/build.mjs`：发行严格检查并生成声明，开发插件用 `development: true` 构建运行归档并跳过 SDK 手写模块的声明生成，两者均保留原不可变归档与安装规则。指纹和 staging 使用同一份已读取的输入，编译只读 staging；临时依赖链接在归档前删除。`packages/protocol/`、编译工具和根锁属于构建输入，同一输入并发发布仅复用内容一致的归档，开发不反复生成声明；Python 仍使用标准 wheel 构建。
