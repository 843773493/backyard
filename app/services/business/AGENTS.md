# 目录用途

`app/services/business/` 放真正的业务服务实现，主要负责状态管理、业务规则、领域动作和对外提供的业务能力。

## 按能力查找

下面按业务流转提供导航。树中的文件名相对当前目录；现有子目录仍以目录内的 `AGENTS.md` 为职责边界。

```text
业务服务
├── Agent消息与用户内容
│   ├── agent_service.py
│   ├── agent_tool_settings/     Agent 工具管理目录、能力投影与开关变更，不执行工具
│   ├── message_service.py         消息准入、checkpoint 读取和消息查询
│   ├── message_display.py         内部消息的可见性与公开内容策略
│   └── user_content_builder.py
├── 会话上下文资源与查询
│   ├── session_context_query/                  读取、搜索和冻结查询投影
│   │   ├── workspace.py / gateway.py           工作区查询与 Gateway inventory 查询
│   │   ├── assembly.py                         已封存 Assembly 读取
│   │   └── projection.py / pagination.py       内容投影与统一游标、字符预算、分片
│   ├── session_context_fork_service.py          Fork来源与转移
│   ├── context_compaction_service.py            Thread 空闲准入下的手动压缩预览与请求登记
│   ├── thread_idle_compaction.py                消费 Job 收敛及准入事实，解析静默周期与 Fork 计时参数
│   └── derived_execution_service.py             首次冻结派生输入、幂等受理及有限观察
├── Turn历史
│   └── session_turn_history/                    Job Turn读取和可见页投影
├── 会话状态与资源
│   ├── session_service.py
│   ├── session_information_service.py / session_goal_service.py
│   ├── session_interrupt_service.py
│   ├── session_skill_untrack.py           受信 API 停止 Skill 追踪；状态仍归 CSM
│   ├── session_resources/                会话关联资源的聚合与控制分派，不持有资源状态
│   │   ├── service.py                    会话准入、列表聚合与清理入口
│   │   ├── registry.py                   按 kind 注册和分派 Provider
│   │   └── providers.py                  后台任务、Terminal、Browser 的会话视图与控制适配
│   ├── browser_resources/       Browser资源归属
│   ├── terminal_resources/      Terminal资源归属
│   ├── workspace_resources/     Terminal／Browser 共用的准入、保留、关联与 lease
│   └── resource_derivations/    资源派生模型
├── 持久任务
│   ├── persistent_task_service.py  工作区任务管理、目标和 revision 校验
│   └── persistent_tasks/goal.py    Goal 目标、预算记账与内部提示的纯应用规则
└── 会话执行与通信
    ├── runtime_reminder.py                     执行提醒的来源构造与提交，不读写 checkpoint
    ├── search/                  工作区具名搜索 Provider 与安全结算
    ├── session_navigation/      导航操作及目录状态
    ├── communication/           会话间通信
    └── job/                     Job状态和执行调度
```

新增能力优先放入已有职责子目录；若一个领域仍只能放在本目录根层，先确认它没有可复用的现有归属。物理迁移时要全量迁移所有生产和测试导入，删除旧路径，不留转发模块；同一批改动同步更新本树。

团队看板、成员及工作项的业务实现归随附插件 [`plugins/team/`](../../../plugins/team/)。

## 可修改内容

- 可以新增、修改、删除业务服务实现文件。
- 可以调整业务服务内部依赖，但应继续依赖 `app/abstractions/` 中的协议，而不是直接耦合容器或 API 层。

## 不可修改内容

- 不要把流程编排、事件推送、运行时组装放进这里。
- 不要把纯基础设施能力放进这里。

## 规范

- 保持每个文件单一职责。
- 出现业务失败时直接抛出明确错误，不要静默降级。
- Agent 列表只校验 Provider 本地配置及必要凭据，必须在线程中执行并保持逐 Provider 顺序及配置错误原文；SDK 初始化和构造校验留在执行入口。凭据可独立更新，不得按配置 revision 缓存可用状态，不阻塞工作区事件循环的健康检查。
- 冷读在 topology shared 下取得 Session shared guard 并确认 catalog active 后立即释放 topology；Session guard 覆盖全部读取句柄。SessionService 在同一次读准入中读取 Thread 目录、活动和原报告，团队目录由 API 持有读准入，内部查询不嵌套取得 topology。
- Thread 目录经 [SessionService](session_service.py) 分页、按 ID 补读或精确读取原报告。当前页与主线程摘要来自同一控制库快照，运行项按当前 Job 和审批核实。跨页成员或顺序变化须重取，单条报告可见已归档项。目录读取不访问 Rollout。观察期内的 generation、revision 与变化范围由 SessionControlStore 发布。
- 优先通过协议隔离依赖，避免循环引用。
- 派生策略由 Workspace 配置 owner 解析。静默时钟消费 Job 的精确 Thread 边界，摘要生成和采用依旧由原候选及 Saver owner 裁决。输入预测在派生服务里持有有限观察和瞬时结果，历史取材走 Saver，执行额度走原后台注册器。
- 上下文目录搜索只消费 catalog，不加载消息历史；目录命中 revision 只绑定目录数据，消息展开从 read_context 取得消息修订。混合来源搜索的续页同时绑定已选来源；effective_context 命中仍可用 record_index 和内容 revision 展开。正文搜索统一使用 regex 引擎，批量匹配在线程中执行；读取和匹配共用最长 15 秒的搜索期限，上游期限只能缩短，取消须等待 worker 结算后再释放准入。
