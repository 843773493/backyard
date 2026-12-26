# GitHub Pages 首页

## 目录用途

存放 Backyard 的独立静态项目首页。此目录是 Pages 发布单元，不包含应用运行时。

## 可修改内容

首页源码和已公开的品牌、产品截图资源。

## 不可修改内容

不要引入工作区数据、私有配置或应用运行时依赖；不要从这里修改发布设置。

## 规范

站内资源使用相对路径，无构建步骤。从仓库根目录执行 `uv run --no-sync python -m http.server 0 --bind 127.0.0.1 --directory pages`，打开终端输出的本机地址预览。

发布时将本目录的 HTML、CSS、JavaScript 和图片放在 Pages 产物根目录，不包含 `AGENTS.md` 或仓库其他内容。
