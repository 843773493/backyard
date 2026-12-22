# 目录用途

实现 Gateway 通道插件的 HTTP 入口和账号运行 owner。

## 可修改内容

- 入口、账号协调、短期注册 flow、平台适配调用和公共小型校验。

## 不可修改内容

- 不读取 Gateway 配置文件，不保存秘密、账号或消息正文。
- 不绕过 `@backyard/plugin-sdk/channels` 自建控制协议。

## 规范

- 账号由每次 reconcile 的完整期望集合决定；删除或停止必须释放实际连接。
- 新增源码子目录必须补四段式 `AGENTS.md`。
