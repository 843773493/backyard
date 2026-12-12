# 目录用途

装配 Workspace Backend 的升级单元声明与只读状态投影，供统一升级/维护面板读取。

# 可修改内容

- 工作区侧单元登记（`workspace_state`、`session_catalog` 及后续接入的 owner）。
- 与各 owner 只读预检入口的适配；不复制迁移步骤。

# 不可修改内容

- 不实现迁移执行、备份、暂停或调度；这些由各数据 owner 与统一协调器负责。
- 不在本目录创建第二份版本账本或缓存升级结果。

# 规范

- 单元声明只引用 owner 已公开的只读预检（`preview_upgrade`、`preview_schema_version` 等），探测失败必须向上传播，不静默跳过。
- 新增单元时同步核对 `openspec/specs/upgrade-maintenance/spec.md` 与注册表守卫测试（`tests/unit/core/test_update_units_owner_guard.py`）。
