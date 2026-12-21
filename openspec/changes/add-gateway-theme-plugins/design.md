## Context

配色已有原 Workbench `registerColorThemeOverlay`，背景由 `AppearanceContribution` 唯一监听与预载。Gateway 已有不可变自有包、纯声明插件和鉴权图片入口。

## Goals / Non-Goals

**Goals:** 用声明式主题扩展原链路，支持不重启地启用、切换、关闭和重开恢复。

**Non-Goals:** 任意 CSS/脚本、VSIX 兼容、主题市场、跨 Gateway 配色同步或第二外观账本。

## Decisions

- `themes` 声明包含稳定 ID、名称、颜色 token 到十六进制色值的映射、背景包内路径和具名表面参数。Gateway scope 的纯声明包即可提供；不启动进程。
- 安装阶段由原包 owner 验证路径、图片格式和大小；普通读取不重复哈希。原安装器管理更新和卸载。
- 雪山湖泊主题随 Linux／Windows runtime（含桌面版）交付，登记在原 runtime manifest 的 bundled_plugins，由原安装器离线安装；开发启动沿同一目录构建器准备并按内容区分开发版本。包只含声明、背景和五组绿植图片，不准备运行依赖。安装不选择主题、不改写 Workbench 外观设置，用户从原选择器启用；已有选择和覆盖继续保留。
- 当前入口 Gateway 的原 inventory 提供可选项，图片沿鉴权内容入口读取；不将背景复制到另一资源账本。
- Workbench profile 只新增一个 `backyard.appearance` 对象，`theme` 存稳定的 Gateway、包、插件和主题身份，不保存包版本，`overrides` 按 colors/background/surfaces 保存用户覆盖。原生配色和 DEFAULT_BACKGROUND 为产品层，其后应用主题，最后逐字段合并用户覆盖；每次应用从库存解析，不持久复制正文。选择原生 Quick Pick，原 ColorThemeOverlay 发布 token，唯一背景 owner 负责预载与撤销。插件列表和详情也直接提供应用／关闭主题动作，复用同一个 profile 写入；纯声明主题不显示无效的 Gateway 绑定启用开关，当前主题状态随 profile 设置变化同步，不影响其它客户端。
- 关闭主题撤销主题层，保留用户外观覆盖及当前原生配色，不覆盖用户 colorCustomizations 或保存备用配置。切换中丢弃迟到图片。缺包、身份改变或读取失败明确提示并撤销本主题效果，用户覆盖继续独立生效；重选时重新读取。
- 背景覆盖整个工作台；透明层使用原主题 token，少量固定宿主 CSS 只提供毛玻璃结构。插件不能声明选择器。
- Composer 的 `ornament` 为 center／cap／body／corner／edging 五个具名包内图片路径，非空时必须完整声明。安装复用原图片校验，读取复用含完整主题身份的鉴权资源入口；外观 owner 在同一次发布前预载图片并从真实尺寸计算比例。宿主固定三段式带身、四角和上下细纹布局，带身宽度为输入框的 80%，装饰不接收输入；无独立监听、任意 CSS 或尺寸账本。用户覆盖采用完整 HTTP 图片组或空对象，整组替换；空对象关闭装饰而保留其它表面参数。切换、关闭及失败沿原 owner 撤销。
- 表面可声明 `tint.{top,middle,bottom}` 三个十六进制色点（固定纵向 0%／50%／100%）和整数 `saturation`（0–200%，100 为原色）。`tint` 替代所属表面的纯色底，未声明色点透明；没有 tint 时沿原颜色 token。用户按色点合并，透明色可明确撤销单个色点；模糊、饱和度、底色、圆角与阴影由同一 `resolveSurfaceMaterial` 配方生成 CSS 变量。各区域由浏览器结合实际背景合成，不采样图片，不新增帧循环或监听。
- `surfaces.sidebar.fade` 可设 `none` 或 `outer-corners`；后者将侧栏与相连活动栏合成一块独立材质，辅助侧栏单独镜像。两块宿主装饰层通过原生 CSS anchor 自动跟随 Grid；归一化坐标 x 从外侧指向内侧、y 从上到下，蒙版强度为 `m=(1-x+abs(2y-1))/2`：上下外角为 1，外侧中点为 0.5，内侧中点为 0；各半区沿斜向连续插值，不提前归零。固定的单张矢量灰度蒙版由同一材质函数生成，沿原 CSS luminance mask 同时合成底色和模糊；上下半区共用图像，避免半像素分块接缝，内容和选中态不参与遮罩；原生侧栏中的 React 会话树沿宿主材质，不叠加共享面板底色和模糊。关闭时移除装饰层及主题参数，不增加尺寸监听或位置持久化。其它表面不接受此字段。
- 壁纸加载成功时，现代浮动布局的侧栏和活动栏材质由原 Grid 槽位承载，覆盖留白且取消栏内重复叠色与模糊；编辑器外沿留白使用原 active/inactive shell token 着色。保留原生 margin、Grid、Sash 和用户布局，关闭或图片失效沿同一外观 owner 撤销，不增加 DOM 测量或监听。
- 亮背景上的聊天活动辅助文字可通过 `backyard.chat.textShadow` 配色 token 声明轻微阴影，默认透明；宿主固定阴影几何，关闭后沿原配色 overlay 撤销，不影响气泡正文。
- 原生顶栏、活动栏、状态栏和编辑器标签标题共用具名 `chrome` 表面；标题栏用原 active/inactive token 保留 alpha，避免原文字抗锯齿的实色合成遮住背景。现代布局沿其 `surface`、`modernEditorTab`、`modernActivityBar` 原生 token 配色，不以宿主硬编码代替主题值。
- 现代标签栏的显式颜色读取同时消费原运行态 overlay，与 `getColor` 的优先级一致；主题关闭后沿原 overlay 释放，不复制标签配色或改写用户 colorCustomizations。
- 包内背景可选 `overlay`（十六进制颜色或 none），由同一背景 owner 转为图片遮罩；用户覆盖保留既有渐变输入。主题不改变用户保存的缩放、侧栏宽度或编辑器分组；对照截图明确显示条件。
- 主题目录按 Gateway／包／插件／主题身份合并，使用同包 SemVer 最高的已安装版本；先选择最新包再查贡献，已移除的主题明确不可用，不回退旧包。历史版本只在原包版本管理中展示。此规则不改变运行插件的精确绑定。
- 安装库存通过现有统一 WebSocket 订阅原安装 owner 的变更；当前主题自动重新解析，用户 overrides 保留。每次应用冻结解析版本，声明、背景和全部装饰来自同一不可变包；迟到预载不得发布。卸载后沿相同事件撤销失效主题，不新增轮询、版本账本或常驻主题进程。

## Risks / Trade-offs

- 背景各处明暗不同 → 侧栏深色半透明、聊天文字加对比背景，浮层保持实色。
- 更换 Gateway 后同名包不可冒用 → 选择绑定完整 Gateway ID，并清除失效的运行投影。
- 首次大图加载 → 随包提供压缩 WebP；统计完整操作到可见应用，不以响应头或占位符计完成。

## Migration Plan

发布登记当前为空，开发源码中的旧 `backyard.appearance.background` 不构成已验收迁移来源。背景管理与消费者直接迁齐 `backyard.appearance.overrides.background`，不保留旧键双读或开发数据自动迁移。没有数据库或 Gateway 配置迁移；关闭主题只撤销主题层，用户覆盖继续生效，已失效选择保留身份并明确报告。

## 稳定主题身份的升级边界

已核实提交 bf6efe0f8 的无显式版本 appearance JSON 合同登记为 v1（theme 含 package_version），本轮目标合同为 v2（稳定 theme 身份）。用户明确授权本次开发 profile 的无损转换：在外观 owner 启动前通过原 Workbench 配置 writer 移除 package_version，保留其余选择及 overrides；转换代码位于 theme/migrations/v1_json_to_v2_json.ts。普通解析器只接受 v2，不保留双读；未知结构明确报错，不推测修复。软件版本和主题包版本不充当此结构合同版本。
