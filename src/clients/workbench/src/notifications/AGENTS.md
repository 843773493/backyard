# 目录用途

Windows、Linux 和网页共用的 Workbench 新回复通知设置和宿主投递入口。

## 可修改内容

通知配置、同一设置页的权限入口、浏览器通知和 Electron 桥接调用。

## 不可修改内容

不复制 Thread 未读观察、会话计数规则或后端订阅，不将客户端通知偏好写入 Gateway。

## 规范

从原 Thread 未读事件消费通知，使用 Workbench 当前用户 Profile。浏览器权限只通过用户操作申请，桌面 API 只由原生宿主调用。
