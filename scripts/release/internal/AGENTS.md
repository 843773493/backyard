# 目录用途

`package-product.mjs` 维护两个产品打包入口共用的参数、帮助与构建阶段编排。

# 可修改内容

- 产品与本机平台选择、来源检查、输出目录和阶段执行。
- 真实入口的参数、顺序及失败短路测试。

# 不可修改内容

- 不实现平台依赖安装、归档与安装器细节，不增加公开命令或兼容入口。
- 不自动发布、登记验收基线或启动用户实例。

# 规范

- `package-runtime.mjs` 与 `package-desktop.mjs` 是唯一产品打包入口；帮助必须在来源检查和文件写入前返回。
- Windows 桌面先准备安装器所需的 runtime，再组装 Electron。需要同时验收独立后台产物时，传 `--with-standalone-runtime-packages`，随后执行 `bun run verify:runtime:windows --output-root <桌面产物目录>/runtime`。
- 子阶段使用当前入口的 `process.execPath`，显式传递同一源码根和输出根。
- 测试产物位于 `out/tests/scripts/release/internal/package-product/`；外部命令替身不代表原生产品验收。
