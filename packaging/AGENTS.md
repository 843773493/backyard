# 目录用途

`packaging/` 存放 Backyard 可分发产物的构建实现、固定版本元数据和验证逻辑；项目级发布入口位于 `scripts/release/`。

`runtime/` 构建后台运行时，`electron/` 构建桌面客户端；两者共用的归档实现位于 `archives/`，安装模板位于 `installers/`。公开产品名使用 runtime／desktop，Electron 仅表示桌面实现技术。

# 可修改内容

- Linux、Windows 等目标平台的 staging 与打包编排。
- 第三方运行时版本、校验和、许可清单和产物验证。

# 不可修改内容

- 不在这里实现 Gateway、Agent 或前端业务逻辑。
- 不复制仓库 `.venv`，不在默认命令中发布 npm 包。

# 规范

- 本地与 CI 必须调用同一构建入口。
- 所有下载必须固定版本并校验摘要；失败时直接终止。
- 构建产物只写入 `out/packaging/`；单元测试的输入与运行产物按测试路径镜像到 `out/tests/`，不得混进构建输出或系统临时目录。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
