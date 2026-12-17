# 目录用途

存放正式 Gateway 外部聊天通道插件的清单、锁文件和运行源码。

## 可修改内容

- QQ、飞书通道的账号注册、连接、事件过滤和单段发送实现。
- 插件配置 schema、依赖版本和发布入口。

## 不可修改内容

- 不实现 Gateway 绑定、Workspace 执行、回复观察或秘密持久化 owner。
- 不新增平台 SDK 的全局补丁、离线 inbox/outbox 或独立监听端口。

## 规范

- 所有控制和事件只经正式 Node SDK 的同 listener 通道合同。
- 平台失败必须原样结清；不支持的代理不得静默直连。

独立装配入口：

```sh
bun assemble.mjs --out "$output_dir" --target-json "$target_json" \
  --sdk "$sdk_tarball" --bun-preparer "$bun_preparer" --cache "$cache_dir" --bun "$bun_bin" --node "$node_bin"
```

传入与宿主匹配的 Node、发行工具版本及已发布的 Node SDK tarball。
独立测试将 `tests/` 复制到新装配的测试目录，再用目标 Node 运行
`node --test tests/channel_plugin.test.mjs`，使测试采用该目录内的正式依赖。
仓库内选择 `unit-gateway-channel-plugin` 矩阵套件。

独立装配所需的 `--bun-preparer` 是 `scripts/plugins/prepare-bun-dependencies.mjs` 的导出文件，随构建输入提供。
