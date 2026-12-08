# 目录用途

将已发布的自有 Debug 声明和 Backend 唯一调试 owner 接入原 Code OSS Debug 服务、DAP 与界面。

# 可修改内容

Workspace／Thread 方案入口、精确运行的启动／附加／重启、配置断点投影、原 registry 的贡献投影及 DAP 源码映射。会话右栏在本目录只维护 Thread 摘要和原生入口。

# 不可修改内容

不得创建第二配置、断点或运行状态 owner，不得伪造扩展描述、从焦点改投运行或直接访问插件端口。

# 规范

沿原 AbstractDebugAdapter 和 DebugService 生命周期。首次异步配置解析前固定实际 Workspace／Thread 目标及所选配置，连接使用后端回执中的 run 与冻结插件绑定。只有显式断点操作写入配置；投影、附加及切换控制焦点不写入断点。普通启动不隐式安装或开启插件，断开界面不代替明确终止。
