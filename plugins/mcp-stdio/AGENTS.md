# 目录用途

存放 MCP stdio 到 Streamable HTTP 桥接插件的唯一源码和清单；Gateway 插件运行时托管其发行包。

# 可修改内容

- 可以修改 `bridge.py` 的正式插件入口和 MCP 协议桥接实现。
- 可以维护该插件独立的配置 schema、`pyproject.toml`、`uv.lock` 和必要的包元数据。

# 不可修改内容

- 不在 Backend 启动 MCP stdio Server；stdio 子进程只由 Gateway 插件实例拥有。
- 不在 `app/services/infrastructure/mcp/` 复制 bridge 实现；Backend 只经 Gateway 的 Streamable HTTP 服务连接。
- 不复制官方 MCP SDK 的 JSON-RPC 类型、Streamable HTTP transport 或 stdio 编解码实现。
- 不保存跨重启的 MCP 运行会话、消息正文或凭据。

# 规范

- 发布阶段使用锁定依赖准备插件 ZIP，并把发行 Python 所需包放入包内 `python/site-packages`；安装阶段只校验，不准备依赖。
- 插件入口通过 `main()` 启动本地 HTTP 服务，端口和配置只从 Gateway 注入环境读取。
- 使用项目 MCP bridge 和官方 SDK transport；不支持的协议能力必须显式报错。
- 原始 MCP 子进程由产品原生监督器绑定到插件实例，关闭须取得实际进程及其托管组的退出回执。发行插件装配同一 Python 调用入口，原生监督器由产品运行时交付。

独立装配入口：

```sh
bun assemble.mjs --out "$output_dir" --target-json "$target_json" \
  --sdk "$sdk_wheel" --sdk-version "$sdk_version" --cache "$cache_dir" \
  --python "$python_bin" --uv "$uv_bin" --process-binding "$process_binding" \
  --python-preparer "$python_preparer"
```

构建工具 `--python-preparer` 取自导出的 `scripts/plugins/prepare-python-dependencies.mjs`。使用目标 Python 及发布工具声明的 Bun、uv 版本。独立检查在完整装配目录中
用目标 Python 加载 `bridge.py` 与包内 `python/site-packages`；实际桥接与
Gateway 安装验证仍从根 `tests/integration/gateway/test_mcp_plugin_lifecycle.py` 运行。
