# 目录用途

固定开发工具包直接使用的依赖补丁。

# 可修改内容

Playwright 的 Chromium 启动与退出入口，保留其私有管道、CDP 和 profile 管理。

# 不可修改内容

不在补丁内实现平台进程回收或浏览器会话业务。

# 规范

补丁版本由 Bun 锁固定。升级 Playwright 时核对真实 Chromium 启停和异常退出，覆盖共享 context 与持久窗口。
