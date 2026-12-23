# 目录用途

存放 Launcher 发行运行时发现、清单校验和安装版本选择。用户配置初始化由父目录的 [`../config-bootstrap.mjs`](../config-bootstrap.mjs) 单一持有。

```text
configuration/
├── installation-selection.mjs   npm 和 Windows 共用的提交、回退与跳过规则
├── component-installation.mjs   组件组装、npm 安装引用与回收
├── component-files.mjs          归档流、文件规则与规范摘要
├── component-roots.mjs          独立目录引用、归属校验及相邻文件装配
├── windows-installation.mjs     本机安装记录和版本目录的切换与回收
├── windows-trial.mjs            试启动身份与中断结算
├── runtime-discovery.mjs        按平台选择 runtime 包并加载完整 runtime
├── runtime-discovery.test.mjs   显式 manifest 优先级与平台包选择
├── runtime-manifest.mjs         校验 manifest、解析资源路径并确认资源存在
└── runtime-manifest.test.mjs    manifest 字段、路径解析和 Node 来源
```

调用顺序是 `runtime-discovery` 选出 manifest → `runtime-manifest` 校验并解析其中资源 → CLI 将已解析的 runtime 传给 `../config-bootstrap.mjs` 初始化用户配置。平台选择、资源事实和配置根目录各由一个模块持有；新增发行平台时同步更新选择表及对应测试，不在初始化流程里猜测资源路径。

# 可修改内容

- `runtime-discovery.mjs`、`runtime-manifest.mjs`：平台 runtime 选择、manifest 验证与资源解析。
- 组件下载与校验、版本引用、试启动回执和安装事务恢复，以及对应的单元测试。

# 不可修改内容

- 不启动或停止 Gateway 进程。
- 不另建配置回退路径或绕过 manifest 解析资源。

# 规范

- 运行时资源必须从显式 manifest 得到，缺少或损坏时直接报告具体路径和发行标识。
- 用户配置根目录由配置初始化模块统一决定，不得在其他模块重复猜测。

- 内置插件条目用 `directory` 或 `archive` 显式二选一，解析、预检和配置初始化传递同一来源；不按后缀猜测。
