# 目录用途

`scripts/install/` 存放本地发布包安装和运行时安装后处理入口。

安装命令测试区分“目标发布平台”和“运行主机路径”：前者决定平台包名，项目根、tarball和prefix的真实路径仍遵循宿主`node:path`规则。所有平台使用`npm`命令，Windows扩展名解析与参数转义统一交给`cross-spawn`。纯命令测试使用正式输出镜像路径下的中文、空格路径作为输入，不创建安装目录；通过注入spawn结果检查命令，不执行安装或打包。`windows-npm-execution.test.mjs`验证安装和安装后核验共用`cross-spawn`处理`.cmd`及参数转义；在Windows宿主上还会执行隔离的`npm.cmd`替身，实际验证命令解释器链路，不安装真实包。

```text
安装入口
├── install-release.mjs       选择本地发布包并调用安装命令
│   ├── 源码指纹与构建metadata  先核平台、版本、源码和归档文件名
│   ├── 归档摘要               仅对仍可能复用的缓存或重建结果读取正文
│   ├── install-release.test.mjs 命令构造和参数边界
│   ├── windows-npm-execution.test.mjs npm.cmd执行和参数转义
│   └── install-release-cache.test.mjs  真实复用入口、重建与失败边界
└── prepare-npm-runtime.mjs  从 npm 已安装的精确依赖准备当前用户的 Linux 运行时代
```

本地安装入口检查构建平台、版本、源码指纹，以及主包、平台包和全部组件归档的 SHA-256。构建元数据过期时沿原入口重建。普通 npm 安装由 registry 和 npm 缓存取得组件。准备脚本复用 Launcher 的签名验证、归档校验和运行时代组装。

# 可修改内容

- 可以维护本地 runtime tarball 校验和安装后处理脚本。
- 可以维护检查源码指纹、必要时触发本地打包并安装 tarball 的入口脚本；版本必须从唯一发布版本源读取。
- 可以维护安装脚本所需的明确错误处理和环境变量读取。

# 不可修改内容

- 不在这里实现 Agent、Gateway 或工作区业务逻辑。
- 不把下载后的 runtime、node_modules 或其他构建产物提交到仓库。

# 规范

- 安装脚本必须校验构建输入指纹、本地 tarball 的 SHA-256 和最终安装文件，失败时直接终止；不得从公共 npm registry 获取 Backyard 包。
- 脚本应从当前工作目录或显式传入路径解析安装目标，不猜测仓库根目录。
- 发布打包入口位于 `scripts/release/`，构建实现位于 `packaging/runtime/`。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
