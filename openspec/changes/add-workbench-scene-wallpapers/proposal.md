## Why

工作台主题已经有可透出背景的侧栏、输入框和装饰，但背景只能是静态图片。使用成熟的 WebWallGL 播放轻量 Wallpaper Engine 场景，可以获得实时动态背景，不必重写兼容引擎、引入 Wallpaper Engine 进程或从远端传输渲染后的画面。

## What Changes

- 允许主题包在现有背景图片之外声明一个包内的 Wallpaper Engine Scene；图片继续承担预览和静态显示，普通图片主题不变。
- Gateway 在现有插件安装、资产鉴权及版本边界下提供场景文件；Web 与 Electron 的完整工作台共用同一背景播放器入口。
- 在现有「设置 → 外观 → 背景」加入已安装场景选择、静态预览、动态／静态和铺满／完整显示。可单独换壁纸而不换主题；来源和播放偏好保存在当前 Workbench profile。
- 主窗口只有一个动态背景，现有遮罩、玻璃材质、文字和装饰绘制在它上方。隐藏时暂停；切换、关闭或不适合动态播放时按工作台生命周期处理，错误可见。
- 首版只支持自包含的打包 Scene。不实现 Steam 扫库或下载、通用壁纸管理、Web／Video／Application 壁纸、插件脚本、位置编辑或音频联动。

## Capabilities

### New Capabilities

- `workbench-scene-wallpapers`：声明、交付、独立选择和在主窗口播放打包 Scene，含播放偏好、静态预览、无障碍及生命周期。

### Modified Capabilities

无。既有静态背景、图片上传、主题选择和覆盖规则保持；本能力补充可选 Scene。

## Impact

- Gateway：主题贡献 schema 和对应客户端类型、安装资产校验、精确版本的主题资产路由。
- Workbench：既有背景设置页和 profile 外观配置、外观 owner、主窗口背景图层、按需打包的 `webwallgl`。Windows Electron 宿主只修正最小化恢复时的原生可见性；不新增配置文件或设置服务，不改 Agent、工作区数据、底部面板和现有玻璃材质。
- 目录调整限于背景链路：区分用户图片与包内主题资产，明确静态图片模块和背景设置页的命名；现有主题外观回归与新场景测试分别验收，Web 与 Windows Electron 复用页面场景。
- 现有主题包不迁移。已在 `hyf_win2` 找到并验证的工坊样本仅作本地验收，不提交或分发。
