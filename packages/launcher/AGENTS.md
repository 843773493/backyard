# 目录用途

`packages/launcher/` 实现本地启动与控制命令 `bkyd`，Insiders npm 包提供 `bkyd-insiders`。

# 可修改内容

- 可以维护命令入口、runtime manifest、Gateway 前台监督、实例锁和诊断。
- 发布包的版本和平台 runtime 依赖版本由打包 staging 阶段从根 `package.json` 注入，不能在此模板中单独维护。

# 不可修改内容

- 不实现 Agent、Job、会话或工作区业务规则。
- 不猜测源码仓库根目录，不回退到 PATH 中的 Python。

# 规范

- JavaScript 始终使用 ESM。
- 所有安装资源通过显式 runtime manifest 解析。
- `runtime-manifest.json` 的 `skill_resources` 指向发行包内 `application/resources/skills`；Launcher 只校验并传递资源根目录，不实现 Skill 或 Agent 逻辑。
- npm 与 Windows 便携版都使用 runtime manifest 声明的 bundled Node；源码开发入口可显式使用 Launcher Node。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。
