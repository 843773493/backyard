## Purpose

让用户在入口 Gateway 发现并使用自己的 Wallpaper Engine 场景，同时保留 Workbench 统一的外观配置和播放生命周期。

## ADDED Requirements

### Requirement: 选择壁纸库来源
工作台 SHALL 在背景设置中区分已安装主题、入口 Gateway 主机自动发现的 Steam 库和入口 Gateway 主机手动配置的绝对目录。只有使用壁纸库时才扫描其候选，且不轮询。

#### Scenario: Steam 壁纸不在默认库
- **WHEN** 用户打开 Steam 壁纸库且 Gateway 运行用户可读取 Steam 额外库
- **THEN** 额外库中的可用 Wallpaper Engine 场景也出现在候选列表

#### Scenario: 手动指定项目或库
- **WHEN** 用户提交入口 Gateway 上的有效场景项目目录或其父级壁纸库
- **THEN** 应显示该来源的候选并记住有效目录，且不要求安装或运行 Wallpaper Engine

#### Scenario: 通过端口转发访问
- **WHEN** 用户通过浏览器查看远端工作台
- **THEN** 页面说明来源路径属于入口 Gateway 主机，浏览器不自动读取访问端文件系统

### Requirement: 静态浏览与单一场景播放器
候选列表 SHALL 按需显示静态缩略图，应用时才通过现有主窗口场景播放器加载场景；不读其他候选的场景包，不执行场景脚本或读取不属于项目的文件。

#### Scenario: 浏览后应用
- **WHEN** 用户浏览候选并应用一项
- **THEN** 只有被应用的场景加载正文，Workbench 保存稳定身份，重载后恢复同一项

#### Scenario: 所选资源不再可用
- **WHEN** Workbench 重新读取已保存的项目，而该项目不存在或来源不再匹配
- **THEN** Workbench 明确报告不可用且不应用另一个项目
