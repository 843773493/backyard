# 目录用途

Gateway 级 Cua Driver 插件，包含 MCP 服务、目标原生制品锁和配套 Skill。

# 可修改内容

可维护包内清单、进程和协议入口、依赖及制品装配、随包资源和插件私有测试。

# 不可修改内容

不从宿主源码或兄弟插件导入私有实现，不在安装或运行时下载驱动、依赖或调用安装脚本。不得在真实用户桌面执行自动化测试。

# 规范

仅使用已核验的包内 CLI 和独立私有端点。更新上游版本时同时核对各目标官方 CLI、辅助程序、许可及配套说明。桌面验收在独立显示、会话总线和 Home 中进行。

独立装配使用与目标匹配的 Python 3.12、uv、Bun、公开 SDK wheel、进程绑定和导出的 `scripts/plugins/prepare-python-dependencies.mjs`。构建缓存中的官方归档按 `upstream.lock.json` 核验。

```sh
bun assemble.mjs --out "$output_dir" --target-json "$target_json" \
  --sdk "$sdk_wheel" --sdk-version "$sdk_version" --cache "$cache_dir" \
  --python "$python_bin" --uv "$uv_bin" --process-binding "$process_binding" \
  --python-preparer "$python_preparer"
```
