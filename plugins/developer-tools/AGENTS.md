# 目录用途

维护内置 developer-tools 包，由同一清单发布 Terminal、Browser 和 Debug 服务。

# 可修改内容

- 服务源码、清单、锁定依赖、包内测试及完整目录装配。
- 包安装前所需的目标 Node ABI 原生构建。

# 不可修改内容

- 产品 attach 页面归 `src/clients/shared/web-ui/attach`；共享线协议归 Node SDK。
- 不提交 `node_modules`、原生构建产物或 ZIP。

# 规范

- 包 ID 为 `boxteam.developer-tools`，服务使用 workspace scope。发行与开发使用同一装配入口。
- 使用发行工具清单锁定的 Bun、目标 Node、node-gyp 和 Python。在复制到仓库外的包目录运行：

  ```sh
  bun assemble.mjs --out "$output" --cache "$cache" --target-json "$target" \
    --sdk "$sdk_tarball" --bun-preparer "$bun_preparer" --bun "$bun_bin" --node "$node_bin" \
    --node-gyp "$node_gyp_entry" --python "$python_bin"
  ```

- `target` 使用与运行方一致的 OS、架构、系统基线及 Node 版本和 ABI。输出、缓存及工具路径显式传入；普通依赖禁用安装 hook，仅准备受控的 node-pty。
- 包外将 `tests/` 和 `node_modules` 放在同一装配目录下，根据测试文件实际导入使用目标 `node --test` 或 `bun test`。仓库内使用 `unit-workspace-services` 矩阵。
- 模板示例；在整理 `AGENTS.md` 时请保留此行。

独立装配所需的 `--bun-preparer` 是 `scripts/plugins/prepare-bun-dependencies.mjs` 的导出文件，随构建输入提供。
