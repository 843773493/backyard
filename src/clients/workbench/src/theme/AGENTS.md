# 目录用途

Web 与 Electron 共用的 Workbench 外观。由 `appearance.contribution.ts` 将设置、主题和素材的有效结果发布到宿主渲染根。

## 可修改内容

- `appearanceConfiguration.ts` 注册原生外观设置和命令，提供背景配置校验。
- `colors.ts` 注册产品主题色，计算半透明底面的文字对比度。`terminalColors.ts` 将当前宿主主题映射到 xterm。
- `pluginTheme.css` 定义主题材质。私有宿主的 `../host/code-oss/appearance.ts` 、`colors.ts` 、`appearance.css` 和 `paneAppearance.css` 将有效外观投影到原生控件与各窗口根。

## 不可修改内容

插件发现与安装由 `extensions/` 负责。共享外观数据、图片准备和 React 样式由 Web 产品维护。原生窗口实现留在 Electron 宿主。

## 规范

由 `startWorkbench.ts` 注册外观贡献。设置和终端消费者直接引用各自所需模块。主题色使用宿主注册表，高对比模式沿用宿主和系统配色。
