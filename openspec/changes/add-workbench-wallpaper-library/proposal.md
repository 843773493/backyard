## Why

动态壁纸目前只能随主题包安装。已经在 Steam 订阅壁纸或持有本地场景项目的用户，需要在工作台直接浏览并选择，不必为每张壁纸制作主题包。

## What Changes

- 在「设置 → 外观 → 背景」的同一壁纸库中选择已安装主题、自动发现的 Steam 库或手动目录。
- 由入口 Gateway 探测其本机的 Steam 库，也接受用户显式配置一个场景项目目录或存放多个项目的目录。页面注明扫描发生在哪台机器。
- 所有来源共用缩略图浏览与应用操作；选中前不播放候选，应用后复用主窗口动态背景。保留静态、铺满／完整显示以及原主题继承。
- 不下载工坊内容、不要求 Steam 或 Wallpaper Engine 正在运行、不复制场景包，不扫描访问远程网页的电脑。

## Capabilities

### New Capabilities

- `workbench-wallpaper-library`：发现并浏览 Gateway 本机的 Wallpaper Engine 场景。

### Modified Capabilities

无。主题包的安装、主题继承和场景播放合同沿用 `add-workbench-scene-wallpapers`。

## Impact

Gateway 本地文件发现与按需资源响应、Workbench 外观配置与设置页、隔离验收。无新渲染器、轮询或第三方依赖。
