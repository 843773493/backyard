## 1. 应用权与结算

- [x] 1.1 盘点两域的热应用、受控重启与恢复调用方，沿现有配置基础设施收敛 claim 申请、续租、有效身份核验和释放。去掉重复任务与回调，保留各 owner 的原 store 和候选准备策略。
- [x] 1.2 在原持久回执及 journal 边界收敛三种结算路径。提交前确认失败由原 owner 补偿。确认丢失按原身份恢复。已提交时保留回执并分别报告通知、退役、释放等后续错误。
- [x] 1.3 将 Gateway 消费者事务和 Workspace shadow scope 接入公共结算，复用受控重启、接管、生效范围、原 CAS 与事件合同。复查失败重试和过期持有者的实际副作用。

## 2. 定向验收

- [x] 2.1 复用双方现有集成入口，按同一组故障场景注入权威提交前失败、提交成功但确认丢失、已提交后收尾失败，以及应用权在核实期间换代。核对域内 active/pending、revision、回执、事件及实际运行代际。
- [x] 2.2 验证正常热应用和受控重启各走原发布入口。复查普通请求从操作到权威回执可用的完整预算和原始证据。运行相关静态检查及带进程外超时和内存保护的定向测试。

## 3. 应用权检查的命名

- [x] 3.1 在公共应用结算模块迁齐 claim 身份检查、有效应用权检查和配置提升提交的名称及调用方。复用两域及公共装具，核对过期原身份仍能结算失败、续租或 fencing 失败阻止副作用，以及提升确认丢失时仍使用原回执。

## 验证证据（2026-11-30 UTC）

- 公共结算：`uv run pytest -q tests/unit/services/infrastructure/config/test_apply_settlement.py`，8 passed。覆盖 claim 续租与释放、确认丢失对账、结果未知保留 claim、换代 fencing、过期原身份仅允许结算、已提交后的通知／退役／释放复合失败，以及迟到 restart failure 不释放已换代的 recovery attempt claim。
- Workspace 热应用与受控重启：精确选择 5 项正常、来源 CAS、restart-required、过期 claim、正常／恢复 proof 场景，5 passed；精确选择 shadow 发布、提交前回收、已提交后旧 scope／claim 收尾、取消与 promotion 冲突场景，10 passed；最后复跑正常／恢复 proof，2 passed。
- Gateway 热应用与受控重启：精确选择正常／恢复 proof promotion，2 passed；精确选择消费者 partial apply 回退、正常 promotion、promotion 冲突和 restart-required，4 passed；runtime failure 与过期 claim fencing 场景，10 passed；新增过期 claim 禁止执行无授权 rollback 回归单项，1 passed。
- 静态检查：生产文件与定向测试 `ruff check` 通过；Gateway 状态测试文件在仅忽略 `HEAD` 已存、与本 change 无关的 F841 后通过。`python -m py_compile`、已跟踪差异 `git diff --check` 与本 change 新文件 no-index whitespace 检查均通过。上述 pytest、Ruff 与 py_compile 均使用进程外 `timeout` 和 `ulimit -d 4194304`。
- 2.1 的 8 个故障实例均通过：真实独立 Gateway 的文件监听、HTTP、消费者与 SQLite 四项，以及实际 Workspace 配置 owner、shadow generation、SQLite 和 ASGI 投影四项。`out/tests/temp/2026/11/30/openspec_completion/artifacts/config-integration-03.log` 保留前六项通过及 Workspace 收尾错误措辞失败的原件；修正测试对旧代 `LifetimeScope` 错误的匹配后，`config-integration-04.log` 的 Workspace 收尾与换代两项通过（退出 0）。Gateway 的四份状态、事件和代际记录位于 `out/tests/integration/gateway/config/test_apply_settlement/runs/run-96e0a1e41f29/`。两域另外通过原 promotion 入口的换代回归，确认新 attempt 不继承上一 attempt 的失败文本。
