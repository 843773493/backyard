# 目录用途

随应用发行的 Workspace 团队插件及其制品装配入口。

# 可修改内容

团队入口、工具、协作策略、面板操作、派发与恢复。

# 不可修改内容

会话控制账本、队列、执行、历史及 Workspace 配置继续归原宿主 owner。

# 规范

开发与发行共用制品文件清单。由 Workspace 按当前发行制品装配，通过原 owner 的公开入口操作业务事实。

模型工具 create_team_member、assign_team_task 可在首项外分别携带 additional_members、additional_tasks，每批最多 32 项。逐项沿原工具调用身份和序号提交，回执只含操作相关字段。拒绝项允许后续项继续，未确认时保留已有结果并停止。完整看板按需调用 get_team_board；委派父边和回报读取委派 owner，不能把成员启动、普通 Fork 或任务状态当作委派或投递证据。
