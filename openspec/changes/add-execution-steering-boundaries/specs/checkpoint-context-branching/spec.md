## MODIFIED Requirements

### Requirement: Continue 和 resume 从当前 view 追加

系统 SHALL 从精确 SessionThread 的当前 execution active view 继续执行。无新用户输入的 continue/resume 仅在 Turn 状态合同允许时复用原 Turn/root 并创建新的 execution/model-call identity；普通发送的新用户输入必须创建新的 acceptance 和 Turn；显式 steer 仅按 execution-steering 合同向精确活动用户 execution 追加非 root 输入，保留原 Turn/root/acceptance/execution，不是 continue/resume，不创建分支或恢复执行。没有 rewind、compaction 或其它上下文切换时，不创建新的 branch。

#### Scenario: 当前 view 继续对话

- **WHEN** 用户从当前 active view 发送新用户输入或恢复允许继续的未完成执行
- **THEN** 系统追加相应 canonical item 并更新当前 thread 的 active view/checkpoint；新输入与 resume 分别遵守其 Turn identity 合同，已提交旧 item 和其它 thread 的 view 保持不变

#### Scenario: 补充当前执行不走恢复或新 Turn 准入

- **WHEN** 用户对当前具备 steer 资格的活动任务执行 E 显式提交 steer，随后继续模型请求
- **THEN** 沿 E 的原 active view 和原 Turn 追加并按首次封存关系采用输入，不调用 continue/resume、不创建新的 acceptance 或 execution；普通发送仍创建独立 Turn，暂停或不可恢复的历史执行不因 steer 被唤醒
