## Why

内置插件只有“新建 Home 时由安装器播种”这一条路径会写入跟随意图 `package_version: "@bundled"`：

- 发行包 `gateway_inline.jsonc` 的 `workspace_defaults` 在打包时被改写为精确制品版本（`packaging/runtime/bundled-plugins.mjs`）；
- 安装器只在用户配置不存在或显式 `--force` 时写入，且只有那一次把默认项改写成 `@bundled`（`configs/installer.py:149-166` 与测试 `tests/unit/configs/test_installer.py`）；
- 工作区创建时把模板冻结成 `workspace.jsonc` 的精确绑定（`app/gateway/server/bootstrap.py:276`、`app/gateway/managed_workspaces.py:79`）。

结果是：老 Home 与既有工作区的绑定永久停留在创建时的制品。软件升级后这些工作区继续运行旧插件代码（本仓库在 Windows 上观察到的终端控制台弹窗即 12-02 旧制品未随升级切换），只能逐个人工修改文件。用户已裁定：除显式固定外，内置插件与内置配置的默认都应跟随最新版。

## What Changes

- **未固定的内置插件绑定默认跟随当前发行清单**：`resolve_plugin_version` 对“`package_id` 在清单中声明、且未 `pinned`”的绑定统一解析到清单声明的精确版本；`package_version: "@bundled"` 与未固定的确切版本等价。固定只能由绑定的 `pinned: true` 显式表达；`pinned` 与 `@bundled` 同时出现仍然拒绝。
- **不新增配置迁移、不改写用户文件**：跟随发生在读取绑定时的解析层，配置来源仍保留用户写入的原值；UI 既有“来源值 / 生效值”投影继续展示差异。清单缺失或未声明该包时确切绑定保持原版本（不报错、不猜测库存替代）。
- **规范调整**：把 `mcp-installation-management` 中“既有精确绑定即使未固定也不推断为系统默认……不批量重写历史配置”改为“未固定绑定跟随当前清单，固定必须显式 `pinned`”。
- **保留既有守卫**：工作区创建仍冻结创建时的精确制品与跟随意图，未结清创建中不替换冻结版本；安装、包校验、运行、参数交付与传输继续使用精确版本。

## Capabilities

### Modified Capabilities

- `mcp-installation-management`：内置插件的跟随成为未固定绑定的默认语义，固定必须显式声明。

## Impact

- 代码：`configs/plugin_versions.py`（唯一解析入口）；`app/gateway/runtime/service_plugins/runtime.py`、`app/services/infrastructure/config/workspace_plugins.py`、`app/api/service_plugins.py` 三个消费方经同一入口自动获益，无需各自改动。
- 安装与发行：安装器播种、发行包 inline 版本烘焙保持不变（精确值未固定即跟随，因此不再需要按版本重播种）。
- 清理：旧内置制品在不再被引用后按既有 retention 规则回收，不新增清理逻辑。
- 测试：`tests/unit/configs/test_installer.py` 的解析矩阵改为“未固定确切版本跟随、固定不跟随、清单外不改、无清单不改”。
