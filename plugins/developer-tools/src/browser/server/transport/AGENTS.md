# 目录用途

存放 Browser 服务的 HTTP／WebSocket 分发、连接合同与画面发送控制。

```text
transport/
├── httpRoutes.js               HTTP 管理、资源操作和会话下载的请求分发
├── socketRoutes.js             WebSocket 升级、附加及连接消息分发
├── requestContext.js           两种传输共用的工作区准入与操作身份
├── protocol.js                客户端输入校验、服务端消息及二进制帧封包
└── browserFrameFlow.js         单连接最新帧、ACK 和 socket 积压控制
```

对应包内用例位于 [Browser 传输测试](../../../../tests/browser/transport/AGENTS.md)。

页面在 `browserSession.js` 产生帧，后端入口将连接接入本目录；同一发布帧的封包按对象身份共享，ACK 和待发帧状态则逐连接隔离。

`parseClientMessage`复用`@backyard/plugin-sdk/http`解析原始WebSocket JSON，保留本层字段校验和默认值后，把对象直接交给`@backyard/plugin-sdk/browser-protocol`的schema规范化入口；不为了跨模块调用重复序列化、解析同一消息。解析失败只公开阶段与类别，未知枚举字段只公开明确拒绝说明；原解析异常与字段值进入原服务日志，日志次错保留为cause。`protocolErrors.test.js`覆盖三种原生路径输入与日志故障，不清洗合法页面URL或普通用户正文。JSON安全值规范化仍由协议owner负责，不能绕过它改变数值或未知字段的处理。

## 可修改内容

- HTTP／WebSocket 路由、输入校验与共享二进制帧协议接线。
- 单连接画面流控、超时与对应单元测试。

## 不可修改内容

- 不在此管理页面、Chromium 运行时、工作区资源或进程启停。
- 不复制共享协议 schema；生成协议适配仍由 `@backyard/plugin-sdk/browser-protocol` 负责。
- 不保存共享页面的帧采样统计，或将某个连接的 ACK 状态放回页面。

## 规范

- 帧发布后不再修改；缓存只按帧对象身份复用，不维护第二份可变帧事实。
- 新帧先替换唯一待发帧，再由同一入口检查 ACK、socket 积压和档位字节预算。同一个单次重试唤醒尾帧，不按 CDP 帧序号跳过静态页的唯一重绘。
- 相对导入必须定位实际 owner；迁移后不保留旧路径转发或重复实现。
- 发送到 ACK 的计时默认使用 `performance.now` 的单调毫秒差，系统校时不改变 RTT；注入时钟也须保持同一单调时间基准，不与 Unix/CDP 时间相减。它与客户端 decode/draw 耗时分别解释，不把 ACK 当成像素已显示；超时仍由已有定时器负责。
