## 1. 分支分页与失败恢复

- [x] 1.1 在工作区发现的原游标校验点提供结构化拒绝原因，保持原响应状态和诊断。核对联邦文件、会话、Thread、历史及日志的既有诊断字段和游标拒绝路径，沿同一前端恢复规则消费。
- [x] 1.2 迁移联邦 Quick Access 与工作区发现到共享分页状态操作。正常页按稳定 ID 合入，临时续页失败复用原游标，失效页按分支撤下并显式首屏重查，保留其余有效候选和选中项。分开处理 SSE 请求级断流与分支终态，清理重复的 Provider 分页状态分支。

## 2. 调用身份与取消

- [x] 2.1 复用现有调用入口的发起组、owner 和访问身份，在默认、正文、符号及工作区发现入口统一释放和失效检查。查询变更取消旧工作，保留原文件行列定位及原根读取生命周期。
- [x] 2.2 将范围、类别和工作区动作的二级选择接入同一交接规则。恢复按原输入和候选 ID，独立入口接管或访问身份失效即结束旧流程。迁移后移除重复的身份监听与恢复分支。
- [x] 2.3 将已确认动作的身份、位置、发起组和修饰键交给现有原生接受与解析链。验证实际提交前的身份检查、组关闭、后台接受、侧开、只选择和后端已接受写操作各自沿既有行为结算。

## 3. 定向验收

- [x] 3.1 复用 `default_contract.test.mjs`、`search_recovery.mjs` 和 `query_lifecycle.mjs` 的已有装具，调整旧的临时续页失败断言。核对临时超时、游标失效、终态前断流三个边界的候选保留、实际游标、分支与请求 ID。覆盖工作区导航变动造成的失效。
- [x] 3.2 用真实 Workbench 验证分屏焦点变化、二级选择取消／失效／接管，以及确认后浮层先隐藏的打开链路。完成受影响包的类型检查和 Web 构建。正常本机页读取与打开沿交互总预算记录数据规模、原始样本、适用的 p95/max、请求 ID 和未验证范围。受控断流与正常延迟样本分开。
- [x] 3.3 迁齐 Workspace provider、搜索 API、Gateway 分支和 Workbench 现有消费者的恢复资格，删除跨域错误码重试清单。用真实搜索入口核对原输入重试、失效游标仅重查受影响分支、不可恢复失败以及 Gateway 自身传输错误。

3.1 行为证据：`out/tests/integration/clients/web/quick_access/test_query_lifecycle/runs/run-08f72c49425a/` 核对真实续页超时、仅 A 重发原游标、B 候选和选中项不变、owner 拒绝失效游标后只重查该分支首屏，以及导航改动后的发现游标拒绝。运行到末尾的 3.2 延迟断言时退出 1，首批可操作 p95 为 556.20ms。正文断流与身份拒绝的两个真实浏览器场景在 `out/tests/integration/clients/web/quick_access/test_text_search_recovery/runs/run-ab2ec9979290/` 退出 0。原生接受与工作区命令的合同用例保存在 `out/tests/temp/2026/11/30/converge_quick_access/artifacts/`。

3.1／3.2 最新复验 `out/tests/integration/clients/web/quick_access/test_query_lifecycle/runs/run-378e6eec5667/` 退出 0，浏览器 `phase=complete`、`pageErrors=[]`。覆盖分组聚焦、二级选择、隐藏后异步接受、完整资源打开、原分支续点及失效重查。Linux 本地 3 个工作区、55 个命中文件、50 条首屏。20 个暖样本的首批可操作／全部结算 p95 与最大值均为 420.20／548.20ms，续页为 464.06／1037.57ms，登记发现小页为 48.00／61.10ms。首次可操作 315.80ms，6 次实际文件打开最大 1212.03ms。暖样本内重复工作区登记列表请求为 0。测试未扩大到 Windows、macOS 或原生 Electron。命令、源码指纹、版本及退出码记录在 `out/tests/temp/2026/11/30/openspec_completion/artifacts/` 下的 `quick-query-05.log`、`build04.log` 和 `typecheck-05.log`。
