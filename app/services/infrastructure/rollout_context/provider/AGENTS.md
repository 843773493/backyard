# 目录用途

`provider/` 负责工具定义、Responses 原生请求及活动执行中的目标投影。

# 可修改内容

- 可以实现唯一的 ToolSetRef 到 chat-completions/responses tools bridge。
- `native_request.py` 从已选成员构造 Responses 输入。`target_projection.py` 按目标管理冻结消息、输入、来源和编码块的共享预算。
- 可以校验 provider schema、manifest hash、availability 和 capability loss。

# 不可修改内容

- 不得读取 rollout storage 或当前 provider registry 猜测工具定义。
- 不得在 agents/providers 或 mapping 目录复制 ToolSetRef wire projector。

# 规范

- 工具定义只能取自 Saver 提供的 sealed ToolSetRef。缺失或不可访问的正文必须显式失败。
- 投影在采用后发布。复用须核对目标资格与前驱位置，取消或淘汰后拒绝迟到发布。预算不足时独立冷建，不能裁掉历史。
- bridge 不拥有 canonical item、history 或 LangChain message 事实。
