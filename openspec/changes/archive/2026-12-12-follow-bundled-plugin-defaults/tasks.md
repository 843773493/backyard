# Tasks

## 1. 跟随解析（已实现）

- [x] `configs/plugin_versions.py`：未固定的内置绑定解析到当前清单版本；`@bundled` 与未固定确切版本等价；`pinned` 固定不跟随；清单外/无清单保持原值。
- [x] `tests/unit/configs/test_installer.py`：解析矩阵改为新语义，覆盖跟随、固定、清单外、无清单四种情况。
- [x] 运行 `uv run pytest tests/unit/configs/test_installer.py`（24 passed）。

## 2. 回归验证（进行中）

- [x] `uv run pytest tests/unit/gateway/runtime tests/unit/services/infrastructure/config`：确认绑定解析消费方无回归。证据（job `bash-37edcdfe5da54512`，exit 0）：`14 failed, 766 passed, 8 skipped in 301.07s`；14 项失败全部是 `tests/unit/services/infrastructure/config/test_active_snapshot_failure_facts.py` 的既有失败（纯净 HEAD 同样复现，与本次解析改动无关），与本次改动相关的解析/绑定用例 0 失败。
- [x] `uv run pytest tests/integration/gateway/test_bundled_plugin_follow.py`：未固定确切绑定随升级跟随、固定绑定不跟随、配置来源不被改写；1 passed（负载较轻时）。注：本机后续高负载（load average 20+）下该用例断言段仍全部通过、仅收尾关闭网关超时（`stdin EOF 停机失败`），属既有收尾时限的环境敏感问题，与该用例语义无关。
- [x] 工作区创建冻结：未固定的内置默认记录 `@bundled` 跟随意图（`follows_bundled`），不再把创建时的解析版本写成精确钉子。
- [x] Windows 实机复核（hyf_win，0.1.1+bundle.5325 环境）：新建/重启后三个工作区插件绑定仍解析到当前制品，无实例反复重启。证据：三个绑定改为 `@bundled` 后重启实例，layer revision 递增、snapshot 与健康检查正常、插件未重启、终端可创建/删除；旧包（`0.1.1` 及更早）缺 `windowsHide` 会弹窗、新包不弹窗。

## 3. 规范与人机界面

- [x] 应用 `specs/mcp-installation-management/spec.md` 的 MODIFIED requirement（“未固定即跟随，固定须 `pinned`”）。已用整行替换写入主 spec 第 31 行。
- [x] 核对设置页插件版本文案：“来源值 / 生效值”已能表达跟随结果（来源 `@bundled`、生效为当前清单版本）；未新增字段，也未额外增加提示句——跟随结果已由两列直接表达，再加提示属重复信息。
- [x] 更新 `configs/AGENTS.md`：仓库内不存在“精确绑定不推断”表述；改为新增一条解析语义规范（唯一入口 `resolve_plugin_version`／`follows_bundled()`，消费方不得自行推断是否跟随）。

## 4. 收尾

- [x] 删除为定位旧制品而留在实机的备份文件（用户已确认清理）：`gateway.jsonc.bak-20261210T1505`、`gateway.jsonc.bak-20261210T1547-pre-bundled`、`workspace.jsonc.bak-20261210T1650-exact`（清理前已被 `pre-0.0.63-20261211T1944` 收拢）已删除，同目录其它回滚材料保留。
- [x] 同步 `openspec/specs/mcp-installation-management/spec.md` 正文（已整行替换 MODIFIED requirement）。归档动作（把 change 目录移入 `openspec/changes/archive/`）属于仓库级操作，需用户确认后执行。
