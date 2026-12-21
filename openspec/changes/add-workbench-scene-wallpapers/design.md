## Context

`PluginThemeBackground` 目前声明一张图片，Gateway 的 `theme-packages` 路由按已安装包精确版本交付它；`AppearanceContribution` 解析外观后把图片和材质投影到 Workbench 容器。Web 和 Electron 共用此入口。现有主题规范负责颜色、表面及覆盖；本变更只扩展背景内容，不另建外观 owner。

在 `hyf_win2` 的工坊库中，已用 WebWallGL 3.1.1 和独立 Chromium 路由验证 `Summer Road`（工坊 ID `2567855044`，场景包 1,235,451 字节）：只提供 `project.json` 和 `scene.pkg`、关闭脚本及公共素材时可播放；三种窗口比例下图层铺满，暂停后图像稳定。这不是经产品 Gateway 的验收，也不是 GPU 性能基线。

## Goals / Non-Goals

**Goals:** 支持跟随主题或在现有背景页独立选择打包场景；保留静态路径、玻璃与主题继承；用最少机制处理播放、尺寸、无障碍、失败和资源释放。

**Non-Goals:** 不集成 Steam、Wallpaper Engine 进程、公共素材目录或第三方脚本，不新增持久化机制、独立设置页、壁纸管理服务或通用播放器框架；不移植 DSH 的控件和多级降级链。

## Decisions

### 1. 场景是现有背景的可选资产

在现有主题贡献的 `background` 内加一项，不增加全局配置。示例：

```jsonc
{
  "background": {
    "image": "wallpapers/summer-road/preview.jpg",
    "size": "cover",
    "scene": { "path": "wallpapers/summer-road" }
  }
}
```

`background.scene.path` 指向包内目录；首版接受目录内固定的 `project.json` 和 `scene.pkg`。接受标准打包清单的 `file: "scene.json"` 或 `file: "scene.pkg"`，不开放散装入口；`type` 必须为 `scene`（不区分大小写），不接受外部依赖。图片沿用原声明和校验，场景未就绪、禁播或失败时展示它。没有 `scene` 的清单不变，不改清单版本、不迁移。

场景只支持居中等比铺满 `cover` 和等比完整显示 `contain`，默认 `cover`。场景的静态预览跟同一适配规则；普通图片的 `size`、`position` 和 `repeat` 保持既有 CSS 行为。首版不暴露帧率、渲染分辨率、对齐或声音设置。

### 2. Gateway 复用主题资产通道

主题包安装或开发注册时，用同一份 manifest 和文件清单校验场景声明、路径、入口和项目类型；复用现有包大小与路径约束。读取项目清单最多 1 MiB，不新增场景包全文解析、摘要或索引，真正的兼容性以首帧为准。

在现有 `theme-packages` 精确版本路径下提供独立的 `scene/` 子路径，只交付清单声明的那一对文件；不提供通用目录或文件浏览。读取沿用现有同源 Gateway 内容访问鉴权，核对所属 Gateway、包版本、插件和主题，不访问工作区、宿主 Steam 路径或其它包文件。版本更新沿用库存事件及现有版本缓存策略；普通请求不扫包。Workbench 用 WebWallGL 的 `Source` 只读取这两个同源地址，并保留失败的 HTTP 状态和请求 ID。不调用上游 `httpSource` 的松散项目与媒体探测，不为失败额外发出其它路径请求。

### 3. 在现有背景页独立选择和控制壁纸

「设置 → 外观 → 背景」仍是唯一入口。用现有控件呈现跟随主题、已安装场景、自定义图片、关闭背景四种来源。「已安装场景」复用入口 Gateway 的插件库存和主题稳定身份：先按现有规则选出每个包的有效版本，再筛选场景；不逐版重复，不能从旧版本复活已移除的场景。候选显示场景名称、来源和已有静态缩略图，不下载场景包，也不在设置页挂播放器。只在有效来源是场景时展示动态／静态预览及铺满／完整显示；通过主窗口看到实时效果。用已有设置表面及反馈展示正在加载、因无障碍偏好显示静态、所选场景不可用或渲染失败，不把状态作为偏好保存。

选择与播放偏好保存在同一个 `backyard.appearance.overrides.background`，经已有 profile 配置入口保存；不写 Gateway／Workspace 配置，不新增壁纸数据库。

| 来源 | 保存规则 |
| --- | --- |
| 跟随主题 | 清除 `scene` 和 `image`，采用当前主题声明的背景。 |
| 已安装场景 | `scene` 持有现有主题身份 `{ gateway_id, package_id, plugin_id, theme_id }`，不存版本或 URL；清除 `image`。仅取所选场景主题的背景与预览，不应用它的颜色、装饰和材质。 |
| 自定义图片 | `image` 沿用既有 URL，清除 `scene`。 |
| 关闭背景 | `image: ""` 沿用关闭语义，清除 `scene`。 |

切换来源用一次 profile 更新完成。读取配置时拒绝同时指定 `scene` 和 `image`，不另存一份来源枚举。另以可选 `playback.mode` 保存 `motion`／`still`（默认动态），`playback.fit` 可覆盖场景主题的 `background.size`；未指定时采用场景主题的值，没有则为 `cover`。这两个偏好仅对场景生效，换来源后仍保留，不改变用户对普通图片保存的设置。系统高对比和减少动态效果优先于动态偏好，但不回写偏好。

显式选中的场景与当前配色主题独立，即使没有选择插件配色主题也可播放。运行时只要有效选择需要解析配色主题或独立场景，就由同一个外观 owner 订阅一次当前 Gateway 的库存；没有此类选择则停止运行时订阅。设置页使用既有的库存订阅入口，不另造连接或轮询。切换当前配色主题而有效场景不变时，不重新挂载播放器。所选场景仅从当前授权 Gateway 解析；切换 Gateway、卸载或更新后不再提供该场景时，撤除旧背景并显示来源不可用，保留原选择及当前主题的其它外观，不偷换成另一张图。同一主题身份在当前 Gateway 再次可用时，按已有库存更新事件重新解析。

分别处理当前配色主题的资产与独立场景资产。独立场景的预览不可读时只撤除这个背景并提示，不能撤除来自另一主题的颜色或装饰；不以失败的预览继续尝试动态播放。跟随主题的必需预览仍沿用原主题图片失败语义。预览正常而加载 Scene 或渲染失败时，只撤除播放器、保留预览和其它已生效外观。设置页的运行状态来自主窗口的同一有效播放结果，不靠第二次请求探测。

### 4. Workbench 只维护一张动态画布

在实际主窗口的背景层挂载，遮罩在画布上方，再叠已有侧栏、输入框、浮层及装饰；画布不参与布局和命中测试。扩展窗口、独立资源页、嵌入 iframe 无第二套播放器，继续消费其既有外观投影。窗体尺寸变化只更新当前播放区域。不要在编辑器、会话或每个玻璃表面装一个实例。

只在有效来源为合格场景、允许动态播放且主窗口可见时按需导入 Workbench 的 `webwallgl`，并读取场景包。先发布正常主题和静态图，再在当前加载产生首帧时显示画布；不会为动画阻塞主题、窗口或会话就绪。固定采用保守起步档（24 FPS、渲染像素比 1、静音）；不接入系统音频。显式关闭上游 `scripts` 和 `localAssets`：上游 SceneScript 沙箱不是同源信任边界。在未经授权的场景类型上不做运行时放行，不以任意路径或 URL 接替主题资产来源。锁定的 3.1.1 依赖只补丁移除库导入时的整窗右键拦截；不在产品层覆盖 `addEventListener`。

沿现有外观 owner 跟踪有效场景及其包版本，复用外观变化与容器释放入口。文档隐藏时暂停，恢复后继续同一场景；有效场景改变或移除、清除凭据、销毁窗口、选择静态、高对比／强制配色或减少动态效果时，立即撤除上一画布，不能等下一张预览准备完成才撤除。用当前实例身份限制发布，并在开始异步装配前持有可销毁的实例；取消旧加载、释放旧实例与解析包缓存，不仅遮住 DOM。首次加载期间窗口变为隐藏时，迟到的就绪结果不得在后台开始播放。以单一 30 秒前台期限管理导入、读取与首帧，因隐藏而暂停的时间不计入；关闭上游只覆盖装配阶段且不能随可见性暂停的看门狗。高对比遵循原生可读背景规则；选择静态或减少动态效果时使用静态预览。

Web 与 Electron renderer 均以文档可见性为准。Windows 的 Electron 45.1.0 在原生窗口恢复时可能仍将 renderer 保持为 hidden；宿主在恢复过渡结束后对仍可见的窗口补一次不激活窗口的显示通知。播放器不接管窗口状态，不额外引入 IPC 或轮询。

### 5. 生产目录：按资产来源与渲染职责组织

以下只列本切片触达的文件；`+` 新增，`~` 原位扩展，`←` 旧文件更名。

```text
app/
├── schemas/gateway/service_plugin.py               ~ 主题贡献 schema
└── gateway/
    ├── plugins/
    │   ├── packages.py                            ~ 安装登记与发布编排
    │   └── theme_assets.py                        + 包内主题资产校验
    ├── routes/ui_assets.py                        ~ 精确版本的主题资产响应
    └── theme/assets.py                              用户图片存储不变
proto/backyard/gateway/v2/service_plugin.proto       ~ 库存协议，沿现有入口生成客户端产物
src/clients/
├── electron/main/main.mjs                          ~ Windows 原生窗口恢复后的可见性通知
├── workbench/
│   ├── package.json、bun.lock                      ~ 唯一 WebWallGL 依赖入口
│   └── src/
│       ├── extensions/packages/
│       │   ├── pluginInventory.ts                 ~ 已安装主题及有效版本
│       │   └── pluginThemes.ts                    ~ 复用主题资产的版本化地址
│       ├── settings/management/
│       │   ├── management.tsx                     ~ 原设置入口
│       │   └── backgroundSettings.tsx             ← appearanceSettings.tsx
│       └── theme/
│           ├── appearance.contribution.ts        ~ 有效外观与主窗口发布
│           ├── appearanceConfiguration.ts         ~ 原 profile 配置入口
│           ├── sceneWallpaper.ts                  + 动态画布生命周期
│           └── pluginTheme.css                    ~ 画布、遮罩及现有表面的层叠
└── web/src/theme/
    ├── appearance.ts                              ~ 外观配置与来源／播放偏好
    ├── backgroundImage.ts                         ← theme.ts，仅静态图片
    └── appearanceAssets.ts                          图片、装饰和纹理准备
```

- `gateway/theme/` 的 owner 是**用户图片**，不接管工坊场景。将 `packages.py` 原有的包内背景图片、装饰、纹理校验与新 Scene 校验一起收敛到 `plugins/theme_assets.py`，共享现有包内路径和图片校验原语，不增加第二套校验或循环依赖。路由保持现有 HTTP 边界，不另建服务。
- 背景页和外观投影共用现有库存版本选择与资产地址。独立换壁纸只写背景覆盖，不调用应用整套主题的命令。设置页不拥有有效外观或播放实例，不建第二份库存。
- `appearance.ts` 拥有 profile 合同，`backgroundImage.ts` 只处理静态图片和 CSS 参数，不反向依赖外观总入口。动态播放器只位于 Workbench 宿主；不进入共享会话组件、Electron main/preload 或插件包。沿现有懒加载 chunk 链路交付，确保开发入口和 Web／Electron 构建都可解析。
- 更名时全量迁移调用、测试和目录指引，删除原入口，不留下 re-export 兼容文件。不开顶层 `wallpaper/`，也不为一个播放器新建源码子目录。

### 6. 测试目录：各层只验证自己能证明的行为

```text
src/clients/web/src/theme/
├── appearance.test.ts                            ~ 配置契约
└── backgroundImage.test.ts                       ← theme.test.ts
tests/
├── contracts/api/test_gateway_service_plugin_contract.py  ~ 现有协议检查
├── unit/gateway/theme/
│   ├── test_user_image_assets.py                  ← ../test_themes.py
│   └── test_theme_package_assets.py                ← test_plugin_themes.py
├── integration/
│   ├── gateway/theme/
│   │   ├── test_ui_asset_manifest_recovery.py      ← ../test_theme_asset_errors.py
│   │   ├── test_asset_diagnostics.py                 原图片诊断回归
│   │   └── test_plugin_theme_assets.py             + 真实 Gateway 资产交付
│   └── clients/web/appearance/
│       ├── AGENTS.md                               + 目录边界与测试产物规则
│       ├── test_plugin_theme_appearance.py         ← ../test_plugin_themes.py
│       ├── plugin_theme_appearance.mjs             ← ../plugin_themes.mjs
│       ├── test_scene_wallpapers.py                 + 背景页与场景播放
│       └── scene_wallpapers.mjs                     + Web 驱动接线
└── support/workbench/scenarios/
    └── scene_wallpapers.mjs                         + Web 与真机复用的页面步骤
```

- 合同和单元层覆盖来源优先级、图片原行为、有效版本筛选、包内声明校验。Gateway 集成只走正式安装与资产读取，检查鉴权、版本、未声明路径和响应内容，不启动浏览器；用于验证字节交付的样本不算可播放证明。
- 原主题外观回归只迁移文件与调用，不在现有长驱动里堆叠动态壁纸场景，也不拆分其不相关断言。用新场景验证设置页变更、实际出帧、静态偏好与作用域。复用现有 pytest fixture、Web/Electron 装具与页面步骤，不为同一场景另建 E2E 副本或绑定内部 helper 的调用序列。
- 共用驱动接收现有测试运行上下文和实际页面，不拥有宿主启动、进程、端口或产物路径。Windows 证据由真实 Electron 主窗口取得；Linux ASAR／`xvfb-run` 和 Chromium 不代替它。首版不新增一个名为 Windows、实为 Linux 的测试入口；如后续常态化，原生入口只接宿主并复用同一场景。
- 同步迁移测试矩阵、驱动命令、局部 fixture／导入和目录指引。新增测试沿现有进程外限制和 `TestRunContext`，按文件镜像、run ID 及测试节点隔离，不依赖旧输出、旧锁或预写缓存。历史证据保留原路径，不搬迁、不覆盖、不做路径回退。
- `Summer Road` 的原件与截图只保存在隔离的 `out/tests/temp/YYYY/MM/DD/<task_name>/artifacts/`；正式测试入口可由 fixture 接收指定资产并使用自己的同名产物路径。不将工坊文件提交到 `tests/fixtures/`、产品插件或发行包，不让普通测试连接用户机器。没有可合法分发的样本时，区分无外部资产的默认回归与显式的播放验收；未运行后者不能报告为已通过。

## Risks / Trade-offs

- WebWallGL 不能还原所有工坊效果；明确限制为自包含打包 Scene，脚本依赖场景不作为首版承诺。
- 受限场景本身可能不贵，动态底图让大片重复的 `backdrop-filter` 成为瓶颈。验收对比同一外观的静态＋玻璃、动态无模糊、动态＋玻璃。分别记录主题可见、首个有效动画帧、会话可操作时间、滚动掉帧及网络请求；不以预览代替动态首帧，也不为性能自动关闭用户已配置的材质。
- 工坊样本只进隔离验收包；复制时保留来源 ID 与包哈希，不提交、不打进发行包。需要长期分发的示例应独立准备自有或明确授权的资产，不阻塞兼容接口的验收。
