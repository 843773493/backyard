# 目录用途

通道控制面与 Workspace 桥接的定向单元测试。

# 可修改内容

可以维护隔离 registry、HTTP transport、绑定与交接状态转换测试。

# 不可修改内容

不得连接真实平台、启动开发服务或写入用户 Home。

# 规范

依赖通过 pytest fixture 注入；验证请求身份、单次提交及取消后的资源释放。
