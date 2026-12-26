## Context

本变更基于以下实际实现，而非另建模型管理系统：

| 现行入口 | 已确认行为与需要替换的部分 |
| --- | --- |
| `configs/workspace_schema.jsonc`、`workspace_inline.jsonc` | Workspace v4 节点信封；目录位于 settings.workspace.llm.providers；Agent 的 model 同时包含 primary、fallbacks 和少量显式参数 |
| `config_service/config_agents.py` | `_agent_model_references` 把 primary／fallbacks 当完整允许集合；`resolve_agent_model` 拒绝其他模型；选中 fallback 时重新置首 |
| `config/llm_resolution.py` | Provider／Model 的 config_ref、参数、协议和凭据解析已有唯一 owner；默认展示模型仍直接读取 Agent primary |
| `business/agent_service.py` | `/api/v1/agents` 只返回上述候选，列表还展开 runtime 配置并检查凭据 |
| `config/session_defaults.py` | schema v2 JSON 中 model_by_agent 保存完整 ModelReference，另存默认 Agent |
| `business/session_service.py`、`core/session_catalog_store/` | Session catalog 的 current_model_json、创建 intent 和导航投影持有会话当前模型；不是每个 Thread 各存一份 |
| `agent_execution_service.py`、`runtime/agent_runtime.py`、`agent_factory.py` | 原准入和驻留代际绑定配置及凭据。prepare_agent_model／AgentModelSetup 构造实际候选，交 CapabilityRoutingMiddleware 逐请求路由；现行自动压缩须改为传入完整冻结方案及独立的实际目标约束 |
| `derived_execution_service.py`、`background_work/derived_execution.py`、`model_call_graph.py` | 普通派生现有输入只冻结单个 model_recipe，run_derived_agent 的单次绑定始终使用该模型，额度在原图调用处计数。接入方案时需扩充原绑定及计数边界 |
| `runtime/context_compaction.py`、`background_work/compaction.py`、`summarization/generation.py` | 压缩按现有 intent 冻结一个模型配方，按自身总额度和显式分块／合并计划生成。自动准备会传入本次真实目标配方 |
| `Composer.tsx`、`modelPicker.ts` | 打开选择器重新调用精确工作区 listAgents，再取当前 Agent.models；Workbench 存模型级收藏、最近和隐藏 |
| `session_messages.py`、`execution_queue.py`、`runtime_source_dispatcher.py` | 消息受理时在 ExecutionQueueInput 和内部 metadata 冻结所选模型，恢复／生成器派发消费原输入，不能改成出队时读取最新选择 |
| `session_generation/service.py`、`session_subagent_service.py`、`thread_initial_execution_service.py` | 生成会话走原 Session 与执行受理；委派子 Thread 走冻结种子、绑定与 Job。方案选择写入各自已有首次受理记录 |

2026-11-28 对运行中 home 的只读核验表明，新 Provider 的 gpt-6.1-sol／gpt-6-luna 已 active，Agent 列表仍只有旧 primary／fallbacks，复现了用户所报问题。该核验不构成发布或迁移基线。

## Goals / Non-Goals

**Goals:** Provider 接入、模型参数、执行候选和会话选择各有明确归属。模型方案可按来源继承、被多个 Agent 复用，并作为工作区所有业务生成的默认入口，包括独立派生和摘要压缩。

**Non-Goals:** 不做负载均衡、权重路由、自动成本优化、供应商健康轮询、任务调度分组、方案嵌套或独立方案插件。方案可以按成员覆盖请求参数。提示词、工具权限、压缩阈值和业务用途仍由原模块决定。Gateway 仍仅代理工作区业务；模型密钥继续归原 Gateway vault。

## Decisions

### 1. 模型方案是工作区配置里的轻量引用集合

用户中文“模型方案”，用户英文 Model Plan；代码、DTO 统一使用 ModelPlan，配置集合使用 model_plans，引用字段使用 model_plan_id，API 和 i18n 沿同一命名。既有 profiles 仅表示参数继承节点，与模型方案分开；不同时引入 task_group、route、policy 等同义身份。

以下是 v5 工作区业务片段，不是可独立运行的完整配置：

```jsonc
{
  "settings": {
    "workspace": {
      "llm": {
        "model_plans": {
          "daily": {
            "name": "日常编程",
            "primary": {
              "provider_id": "my-service",
              "model_id": "fast",
              "request_options": { "parameters": { "reasoning_effort": "low" } }
            },
            "fallbacks": [
              { "provider_id": "my-service", "model_id": "strong" },
              { "provider_id": "backup", "model_id": "general" }
            ]
          }
        }
      },
      "agents": {
        "coder": {
          "model_plan_id": "daily"
        }
      }
    }
  }
}
```

plan_id 遵循现有稳定目录键格式，name 是必需的非空显示名，可重命名但不改身份；新建默认生成稳定键。primary 必需，fallbacks 可省略并解释为空列表，支持显式 [] 清空继承列表；列表整体有序，完整 ModelReference 不得重复，primary 也不得在 fallbacks 重复。有效配置至少保留一个方案及每个 Agent 的合法默认引用。Provider 里可以存在不被任何方案引用的模型。

对象／数组使用既有 schema 合并，不写方案专用 merge 函数：模型方案集合按 ID 合并，同 ID 的 name、primary、fallbacks 按字段继承。primary 成员对象使用 `x-merge: replace`，禁止子来源只改 provider_id 时偷偷继承旧 model_id；本地定义 primary 时必须写完整引用。fallbacks 数组整体替换；删除本地字段表示恢复父值，不增加 null 删除、tombstone 或级联修改祖先。没有新的 config_ref／profiles 节点体系。

Agent 默认通过 agents.<id>.model_plan_id 选择方案。成员可在原完整引用上附加 request_options.parameters，参数表复用模型 schema 和合并机制。默认链是内置 Workspace → 后端 Home 用户级 → 后端 Home 机器本地 → 当前工作区 → Provider → Model → 方案成员。持久节点按实际 extends 解析，方案参数合并进各成员配方，对话再叠加 Agent 和本次调用。

编辑继承来的主成员或备用列表参数时，先由用户明确复制该主成员或整个备用列表形成当前来源的原子覆盖。删除当前来源的 primary 或 fallbacks 恢复父来源对应字段。删除成员参数恢复所选模型的有效值；显式 null 在最终请求省略该字段。换模型使用新引用及其继承值，排序携带成员已有覆盖。重复项按完整模型引用判定。

内置配置直接把各 Agent 原有效有序引用移到明确命名的内置方案。只有首选和回退完整引用及顺序一致的 Agent 才可共用方案，单独定义的 Agent 请求参数仍各自保留。开发模板和 fixture 按同样原则迁齐；此处是仓库配置的显式改写，与用户持久数据迁移分开。

### 2. 一个配置 owner 解析，所有执行消费同一结果

在现有 ConfigService 的 Agent／LLM 解析职责内抽取方案解析：指定同一 ConfigSnapshot 和 plan_id，得到有序完整引用及已解析候选。底层继续调用 LlmResolution，按原时机展开凭据；不增 ModelPlanService 或跨进程注册器。

有效路径 `/llm/model_plans`、`/llm/model_plans/**` 和 `/agents/*/model_plan_id` 在现有 Workspace 热更新表及 schema manifest 登记为 `next_job`，避免新增路径落入默认 `restart_workspace`。仅改方案或 Agent 引用即可发布 active；同批另有要求重启的配置时沿现有候选完整性和发布规则。Agent 默认的作用域仍是新会话和无 Session 的准入，既有会话绑定不变。

原配置预检复用候选图解析方案成员和 Agent 默认，显式使用无凭据展开的选项解析。来源中新增的引用必须在声明它的来源及父链中成立，再在完整工作区候选检查最终引用；手改 JSONC 也不能把只存在于后代工作区的模型或方案变成共享上层默认。错误定位到实际来源和字段，借现有来源图完成检查，不枚举其它工作区。普通列表读取只访问同一次已发布快照的方案、Provider／Model 定义及已有诊断，不重新解析所有候选、凭据或构造客户端。凭据变化继续由原密钥 owner 处理，模型构造与实际调用在原执行边界完成。

SessionDefaults 文件独立于配置来源 CAS。设置／清除默认和配置最终生效都走已有配置发布屏障：前者基于当前 active 解析并完成同一次 defaults 读改写，后者在最终提交（包括重启激活 pending）时对照同一候选复核默认引用。只重查本工作区 defaults 及其索引引用，不重跑全图或持锁等待网络。两端并发时先完成的一端决定后续校验，另一端若产生悬空引用则明确冲突。已保存但应用冲突的来源仍按原状态机展示。默认变化经既有工作区配置事件通知 Agents 读取方，不生成假的配置 revision，也不新增独立订阅入口。

删除 Provider／Model 被有效方案引用时拒绝，并定位 plan_id／成员位置；删除方案被有效 Agent 默认或 SessionDefaults 引用时拒绝。不扫描所有会话、全部工作区、历史、Trace 或检查点；仅被历史 Session 引用的方案允许删除，后续显示失效选择并允许改选。定义引用无效会拒绝候选发布，不能因某个备用模型断网便拒绝本地配置；密钥或上游运行状态不与结构完整性混淆。

### 3. 会话选择、默认值和实际模型分离

| 数据 | 权威位置 | 语义 |
| --- | --- | --- |
| 方案定义 | 原配置图 llm.model_plans | 可继承的名称及候选顺序 |
| Agent 默认 | Agent.model_plan_id | 对应 Agent 没有工作区覆盖时，新会话和无 Session 业务执行采用的方案 |
| 工作区按 Agent 默认 | 原 SessionDefaults 的 model_plan_by_agent | 对应 Agent 的新会话及无 Session 执行默认覆盖 |
| 当前会话 | 原 catalog 的 current_model_plan_id | 当前 Session 的明确选择，所有 Thread 共享 |
| 执行冻结值 | 原 Job／Execution 快照、既有派生计划 | 本次真实采用的方案 ID、候选和选项 |
| 实际模型事实 | 原 model call／dispatch／usage | 真实 Provider＋Model 和实际尝试结果 |

新会话：显式方案（仅已有创建合同支持显式选择的入口）→原 SessionDefaults 中对应 Agent 默认→Agent.model_plan_id。创建首次受理时解析并持久化一个 plan_id，恢复和幂等重放沿原创建回执，后续默认变化不改绑。Composer 改选只更新当前 Session；在 Agent 设置中可为选定 Agent 设置或清除本工作区的默认覆盖，清除即按其配置默认创建后续新会话。

工作区全部有效方案对所有 Agent 可选，不再维护 Agent 方案白名单。仅切换 Agent 保留方案 ID。用户可显式切回新会话默认方案，由 Session owner 一次提交明确选择。Agent 与方案同时修改时原子校验并写 catalog，失败不出现半个新状态。配置失效时保留所选 ID 和不可用原因，能阅读历史且改选。现行格式的 Session 节点及创建 intent 均持有明确的方案 ID，读取／导航不再因存储缺值计算实时默认；缺值是数据错误，和有 ID 但方案已移除是不同情况。

其他客户端通过原会话事件获得完整后端投影，偏好和阅读状态各自独立。

业务请求在已有受理入口确定方案。入口允许显式 `model_plan_id` 时优先使用该值，并在真实目标工作区验证；显式失效直接拒绝。其余按以下来源取值，任何已选但失效的 ID 都必须明确失败。

| 业务入口 | 省略方案时的来源 | 冻结点 |
| --- | --- | --- |
| 已有 Session 的消息、无新消息的继续执行、内部唤醒及持续任务触发的 Turn | 本次受理时的所属 Session 方案，包括普通子 Thread | 原队列或内部受理冻结 ID，原 Job 准入冻结候选 |
| 新会话、生成会话和独立业务执行 | 目标工作区中对应 Agent 的有效默认，工作区覆盖优先于 Agent 默认。新会话或目标明确不同的派发按目标归属解析 | Session 创建或原业务受理冻结 ID，原执行准入冻结候选 |
| fork 与委派子 Thread 首次执行 | fork 新 Session 沿现有创建合同，以目标工作区为原创建入口选定的 Agent 解析有效默认。fork 到已有 Session 的 Thread 沿该目标 Session 选择。父执行发起的同 Session 委派以父执行的方案 ID 写入首次种子 | fork 创建、委派种子及队列保留首次选择的 ID，原 Job 准入再冻结候选 |
| 普通派生、HTTP 手动压缩 | 有明确发起执行的内部派生继承该执行完整冻结方案；HTTP 或没有发起执行的派生使用来源 Session 所选方案 | 原首次派生或压缩受理冻结完整方案，同键恢复使用原值 |
| 自动压缩、手动压缩工具 | 发起执行的完整冻结方案；实际目标模型单独提供应用约束 | 沿原压缩 intent 固定来源、方案与目标约束；已有任务复用和候选应用继续由压缩 owner 判定 |

没有 Session 的新调用只有在其原业务合同已有明确目标与执行身份时采用上述默认。本次不增加独立业务 API。未来的模型命名、记忆、提取和临时协作从同一准入拿方案。现有文本截断标题、生成名称模板等本地操作照旧。Provider／Model 测试、工具准确率评测、向量 embedding 和已经封存的内部派发继续消费实际目标合同。

排队消息沿原受理合同冻结所选 plan_id。原 ExecutionQueueInput 的 model 改为 model_plan_id，是已入队选择的权威值。内部唤醒及首次种子尚未形成队列记录时沿各自原受理记录保留该值；需要经过内部 metadata 时只传权威值的投影，恢复或派发只取原记录，不从消息编辑、排队列表、用户 metadata 或最新 Session 补值。迁齐历史消息投影、pending 队列显示和 checkpoint codec，内部注解不对外暴露。steer 注入到正在运行的执行，继续使用该执行已有绑定。入队至实际执行准入期间同 ID 定义变化按当时 active 采用，删除则明确失败。派生任务在首次受理就冻结完整方案。

### 4. 沿既有 API 和生成流程替换合同

- 新增 `GET /api/v1/workspaces/{workspace_id}/model-plans`，返回该工作区身份、同一 active revision／digest 的方案列表和各成员完整引用及名称。工具准确率面板打开需要选模型时，经同一读取显式加 `include_models=true`，从同一快照补所有已配置模型的简要定义（稳定引用、显示名及服务端名），包含尚未加入方案的模型。目录直接投影定义，不借 LiteLLM 能力目录猜实际配置，也不用会展开凭据的全量接入解析。Composer 默认不读取额外模型。Settings 编辑者仍通过原来源文档读取父链、所选层及草稿。定义读取不构造 SDK／Graph、不展开密钥、不探测上游。
- 方案写入继续 `/api/v1/config/sources/{source_key}` 原来源草稿、预检、CAS、保存与 active／pending，不建另一组 CRUD 或独立数据库。
- 成员参数默认值通过 `GET /api/v1/config/sources/{source_key}/model-options` 读取所选来源及其祖先；有本地草稿时，使用同一路径的 POST 和原编辑基线预览。完整 Workspace 候选仍由原保存预检检查。
- SessionUpdateRequest 的 model 改为 model_plan_id；SessionDTO／导航投影的 current_model 改为 current_model_plan_id。原 Session API 路径不变，旧写字段拒绝，不双读写。
- AgentDTO 移除人工模型目录 models 及单个 model 字段，返回有效 default_model_plan_id 及可选 workspace_default_model_plan_id，后者仅在本工作区有覆盖时存在。Agent 定义的来源与配置默认继续从来源文档读。工具准确率选择器用已配置模型简表，选中后继续原单模型测试 API；单模型 inspection 仍是查询已知引用详情的入口。
- 工作区默认统一走 `/api/v1/agents/{agent_id}/workspace-default-model-plan`。PUT 带必需的 model_plan_id 设置覆盖，DELETE 清除该 Agent 的覆盖；两种操作走同一个 SessionDefaults 读改写并返回完整 Agent 列表。不用旧路由、空字符串或 Protobuf 无法区分的 null／缺省表示清除。
- 派生提交可选 model 改为 model_plan_id，缺省按第 3 节的受理合同；显式值不修改来源 Session。原幂等输入哈希包含显式方案 ID 或缺省标记，不用当下解析出的默认值替代原输入。先查同键同输入的首次计划，再解析新方案；定义变化和删除不改投已受理任务。
- ModelReferenceDTO 保留给方案成员、Provider／Model inspection、模型发现／测试、工具准确率测试、实际调用、上下文准备和私有 reasoning 来源。不能全仓把 model_ref 字段机械替换成 plan_id。
- `/api/v1/config` 既有 `default_model` 字符串只供显示，保留其 `ui.default_model` 文案覆盖合同；缺省时从同一快照内默认 Agent 定义所引用方案的首选读取服务端名称，无需展开模型选项或凭据。业务默认选择只看方案。
- Python DTO、proto、Web／SDK 生成结果、OpenAPI 和运行时校验器同批迁齐，删除的 proto 字段号／名称 reserved，新增字段不重用旧 ModelReference 的 wire 编号。

### 5. 在原模型调用边界接入方案

**候选来源在执行准入冻结。** 第一次真正准备执行时，在现有准入边界从队列中的 ID 和同一 active snapshot 解析一次候选。Runner 读取不含模型的 Agent 行为设置，模型池凭据、构造、代 key 和压缩观测都消费同一绑定，移除沿途再次解析 Agent 默认方案的调用。原执行在途或同一执行从已持久化的工具审批检查点恢复时使用原有序配方和相关选项，凭据仅保留引用。把恢复所需绑定留在原执行／检查点 owner；没有足够证据安全续接时沿既有恢复拒绝和操作结算，不另造续跑协议。尚未进入执行的队列记录只持有方案 ID。沿 `prepare_agent_model`／`AgentModelSetup` 构造候选并注册原生命周期，代 key 纳入 plan_id、实际配置／凭据身份与构造模型时采用的本次思考档位，再由 `CapabilityRoutingMiddleware` 处理。整次凭据准备失败及首选 SDK 构造失败沿原入口失败，可独立识别的备用构造失败沿既有规则跳过。此阶段不记上游模型调用，也不改写会话方案。

**一个候选路由执行一张策略表。** 行为权威是 [模型方案规范中的候选回退与冷却要求](specs/model-plans/spec.md#requirement-模型方案必须统一执行候选回退与冷却)。以现有 `route_model_candidates` 为共同入口，保留同步和异步入口需要的派发及事件回调，收敛各自复制的候选决策。错误分类沿 `app/runtime/provider_errors.py` 和既有上游失败标记归一，适配器提供 SDK 异常类型、HTTP 状态、结构化错误码和可用的 `Retry-After`。上游时间建议收到后归一为截止点，避免 SDK、流事件和候选路由各自重新起算。代码内的同一张策略表决定本次动作和状态更新，未列出的结果落到默认规则。适配器新增兼容错误时优先归入现有分类，只有运行行为不同才新增表项。工具检查、发现及指定模型测试仍沿各自入口使用已有请求合同。

**参考实现的适用边界。** DeepSeek Harness（`2e39e70496`）先区分鉴权、硬配额和临时限流，再由共同的 `llm-retry` 消费统一错误。常规模式有重试额度，等待超过可接受范围时交回现有错误链。其按次数跳过的实现位于文件上传缓存未命中的路径。Codex（`970111f6cb`）从 HTTP 或 Responses 流携带上游建议，转交错误时保留原截止点，流式采样与远程压缩共享重试判定。Codex 的 WS 到 HTTPS 是同模型的传输切换。本项目采用结构化分类和截止点透传，跨请求继续按已有时间阶梯、冻结候选顺序和单探测规则运行。

`openai_responses.py` 在流内 `response.failed`／`error` 分支保留结构化字段，与 HTTP 异常一起交给统一分类。只剩诊断文本的失败沿默认规则结算。

**在现有重试边界消费同一决策。** 先由原执行边界判定回退安全性，再沿冻结顺序判断是否有尚未尝试且没有已知准入阻碍的后序候选。它的完整容量／能力检查仍在轮到它时执行。Chat 和 Responses 的真实重试边界须在下一次同候选发送前消费同一决策。SDK 若无法在第一次失败与重试之间交回决策，将该路径的重试控制移到现有可观察派发边界并关闭它的内部自动重试，沿用原限额及请求归属。派生和压缩原有零 SDK 重试继续适用，探测在任何协议中都至多发送一次。原封存、请求日志和结果接纳仍承载每次实际调用。上游流在工具参数未闭合时失败，后序候选仍须通过本次真实工具闭合检查。

**冷却属于工作区后端进程。** 在现有运行时生命周期内共享状态。键在模型构造时生成，使用实际 Provider／Model 和有效连接、协议、代理及已解析凭据的运行时指纹。更名、方案切换和无关配置发布复用原键，改变连接或凭据会得到新键。每个键只保存当前档位、慢档标记、单调时钟截止点和探测占用，并用代次核准同候选重试和结算。并发请求在真实发送边界原子取得探测占用，网络等待在临界区之外。重试等待期间代次发生变化时保留原错误，不再次派发。未派发、取消或结果未知释放本次占用。时间和探测按请求惰性推进，状态随运行时回收。所有候选均被跳过时沿现有失败通道报告原因，已知截止点随原错误诊断返回。候选跳过与探测结算写入现有工作区运行日志，实际发送沿原 Trace 进入模型调用和用量记录。进程重启由内存初始状态开始，冻结方案和历史继续使用其原有持久化合同。

每次通过原统一上下文准备、CSM 投影与封存入口，使用实际候选的 ModelReference、协议、网络／代理、能力、预算与来源身份。切换 Responses／Chat Completions 或缩小窗口时按新的实际目标重投影、重校验，沿原规则产生该次封存／请求身份。已封存的失败尝试可冷读，同候选的 overflow 恢复沿原限额并服从探测的单次派发约束。冻结列表持有本次候选身份及顺序，实际派发遵循原授权撤销合同。

**普通派生和压缩共用派生模型绑定。** 各原冻结输入消费同一方案解析结果，保存方案 ID、配置身份和有序 recipes，凭据保留引用。继承的是各成员合并了方案覆盖的 Provider／Model 选项，正式对话的 Agent 请求覆盖、提示词和工具授权继续由原业务 owner 绑定，不能随着方案进入另一个任务。执行时沿原模型构造、凭据准备与关闭边界展开。从现有候选路由提取或复用共同判定，接入 `run_derived_agent` 的单次模型绑定。候选在同一调用步骤基于当前冻结来源及已接纳的前序结果做自己的投影、能力／预算检查和封存。已有代码在 `aexecute_derived` 内写入 canonical 输出，接入时需在该提交前完成候选结果接纳判定，防止已被回退的候选写成成功输出或触发工具。失败尝试仍由原调用记录结算，压缩与普通派生的输入准备和最终结果发布继续由各自 owner 负责。

普通派生沿用首次冻结的来源、已选 ready 摘要和固定 deadline。每次真实候选派发在原 `max_model_calls` 额度内占一次，准备拒绝未派发则不占用。把现有计数从图节点入口接到实际派发边界，换候选和加入工具结果共用同一额度。候选发往上游前核额度和期限；耗尽保留已有失败记录，按原任务终态结算。维持派生／压缩构造时关闭 SDK 自动重试的既有规则。普通派生容量不适配时可检查下一个候选，仍不生成、等待新摘要或自行截断。取消或重启后结果未知的调用与工具沿原恢复和核实规则处理。

**摘要生成与应用各自核算。** 每块／合并先按方案顺序选择能处理下一最小合法单元的候选，沿现有切点和装箱规则确定该块。合并单元按现有相邻结果可缩减的边界计算；仅所有候选都装不下可分纯文本时沿原规则分片。这样保留首选正常时的分块，避免因为备选窗口更大便越过可用首选，也避免为每个候选重做整份规划。一旦开始尝试该块，回退重新核实际能力与预算，块边界和覆盖身份固定。较小备用若不适配则继续检查后一项，候选耗尽后明确失败，已有成功块不重跑。块和合并的每次实际派发共同消耗原任务最多 32 次调用额度和当前 attempt 的绝对期限，保留原规划下界检查，不能为每块或候选重新开额度。保留最多三层合并和原任务级一次有资格的外部失败补尝试。终态在原执行错误中保留是否允许补尝试，由任务读取同一记录。补尝试仅处理原失败块，复用冻结方案、块边界和累计调用数，并经同一派发准入。已知永久错误、容量超限及有效 Retry-After 直接结算，结果未知不自动重发。摘要仍禁止实际工具执行和递归压缩，输出须满足原缩减和完整覆盖合同。

原模型配方摘要改用影响执行的有序冻结配方；记录配置身份供诊断，显示名和无关配置 revision 不参与候选去重。实际目标约束继续由原压缩 owner 单独保存。比如主对话从大窗口 A 回退到小窗口 B，摘要仍可由 A 或方案内其他合适候选生成，但只能按 B 的真实预算、协议、工具闭合与完整后继输入判断能否应用。HTTP 手动压缩保留原来无实际后继目标时的约束，冻结生成方案和策略，等下一次采用时核真实目标；方案首选不替未来请求承诺容量。复用 ready 候选按原范围及适用性验证，方案更名或改选不会自动触发再生成。只读压缩预览和指定模型测试直接从原权威入口读取相关实际模型，不构造方案执行。

原执行记录可用方案 ID／当时名称和配置 revision 解释选择。每次真实模型调用仍有自己的 ModelReference、usage、失败及请求归属。主候选失败但备用成功时，原失败仍可查，Job 和历史沿原成功终态收敛。候选耗尽或触发明确终止时沿原错误链呈现原因。方案身份不能代替实际模型来源、缓存身份或私有 reasoning 同源判断，实际回退不回写 Session。

既有回归证据及迁移范围：

| 测试路径（相对仓库根目录） | 保留的断言与本次调整 |
| --- | --- |
| `tests/unit/agents/test_model_capability_routing.py` | 保留同步／异步的有序回退、reasoning-only、容量／媒体准备拒绝、错误身份、取消和本地未分类异常断言。直接构造候选的行为测试无需感知方案 DTO |
| `tests/integration/backend/agents/test_provider_fallback_boundary.py` | 现有产品消息入口覆盖 HTTP／流失败后换模、各目标代理、工具参数未闭合时只实际派发首选。检查新策略下的真实请求顺序与次数、Job／事件、模型调用事实、请求 hash 和冷读对账 |
| `tests/integration/backend/sessions/test_itemized_dispatch_contract.py::test_cross_protocol_fallback_keeps_frozen_context_through_tool_loop_and_restart` | 冻结候选顺序和真实协议路径保持，后续步骤按故障分类和时间决定是否跳过首选，一次工具结果、同一冻结来源及重启后读取原封存的断言继续适用 |
| `tests/integration/backend/sessions/rollout_context/test_compaction_preparation.py` 与 `tests/unit/services/infrastructure/rollout_context/test_model_source_seal.py` | 保留大窗回退小窗的二次准备、只采用一次有效摘要、不可容纳输入拒绝、媒体能力和私有 reasoning 来源断言 |
| `tests/integration/backend/config/test_provider_model_selection.py`、`tests/integration/backend/config/test_model_runtime_generation.py`、`tests/unit/runtime/test_agent_runtime.py` | 将入口和配置 fixture 改用方案，保留完整模型身份、队列冻结、快照／凭据代际及模型池释放的证明力；只替换确实被方案改变的选择预期 |
| `tests/integration/backend/sessions/rollout_context/test_derived_execution_preparation.py`、`tests/integration/backend/sessions/rollout_context/test_derived_execution_handler.py` | 在现有派生产品入口和 fixture 补方案变化场景，保留冻结来源、只读冷恢复、发布期限、原工具操作和结果隔离 |

### 6. 设置里组方案，Composer 里选方案

**Settings 采用列表和详情。** 原生分类树在“模型与 Provider”旁增加“模型方案”。Settings 的搜索、分类树、工作区／来源选择与尺寸保持稳定。“模型与 Provider”仍管理连接、模型与测试，避免让整个 `llm` 分类同时渲染方案设置。计划编辑区用原生主题的列表行、表单字段和工具栏。列表一行是名称和首选模型，选中行带主题选中态。顶部只有“新建方案”作为主操作，配置编辑仍用原来源“保存”，复制、查看 JSONC、定位来源及移除本层进入一个更多菜单。无自有方案时照常显示继承来的内置项；真正缺少可引用模型时，在模型字段旁给“添加模型”入口。列表或表单有问题时错误在所属区域出现。

下面是面板内内容的顺序示意。外层 Settings 搜索、分类与范围栏照常由 Workbench 管理。

```text
模型方案                                      ＋ 新建方案
┌───────────────────┬─────────────────────────────────────┐
│ 日常编程          │ 日常编程                          … │
│ Fast · Team       │ 名称  [ 日常编程                 ]  │
│                   │                                     │
│ 深度分析          │ 首选模型  [ Fast · Team          ▾ ]│
│ Pro · Research    │                                     │
│                   │ 备用模型                            │
│                   │ 1  Strong · Team              ↑ ↓ ⋯ │
│                   │ 2  Pro · Research             ↑ ↓ ⋯ │
│                   │ ＋ 添加备用                          │
│                   │                           [ 保存 ]  │
└───────────────────┴─────────────────────────────────────┘
```

备用顺序只在详情展示：首选单独置顶，备用逐行编号，行内提供可用的上移／下移和移除入口；键盘完成同样操作后焦点跟随该项。常态省略来源解释、稳定键及技术诊断，发生同名冲突时先补 Provider 归属，仍同名才补必要稳定键。继承字段默认显示有效值，只在有本层覆盖时提供恢复继承。有“清空备用”和“恢复继承”两种实际结果时，通过明确动作分别写空列表与删除本层字段。移除本层同 ID 后如果露出父级定义，保持该行及选中项并展示父级值。被默认引用的删除提示直接定位 Agent 的配置默认或工作区默认。

按实际 Settings 内容区宽度切换布局；容纳不下列表与字段最小宽度时，保留同一 Settings editor，把列表和详情切成两级，“返回模型方案”回到原选中项及滚动位置。编辑器内只有当前活动内容承担纵向滚动，长文本和长模型名在所属单元截断，焦点、保存和备用顺序动作可达。点击类别、来源或方案仅在原区域内更新；异步状态复用相同容器，不调整工作台搜索、分类树和范围栏。

**来源与生效分开。** 编辑区固定当前实际目标、来源键及 Monaco 文本模型。成员下拉沿同一已选来源的父链和当前文本草稿展示可引用模型，只合成稳定键、显示名和归属，不复制完整配置合并器。使用原 source document 的继承定义及当前文件里的新增／移除判断，不拿目录发现结果、其它工作区数据或后代层的 active 值填表；完整校验统一在原来源预检。手输文字只过滤，鼠标／键盘明确选中已有完整引用才写入草稿，失焦或 Esc 回到上次值。父链在草稿中改变后，旧父链候选不可继续冒充有效，沿原预检结果或重新加载确认后才启用相关选择。可解析的用户草稿持续写进同一文本模型，表单切换、JSONC 打开及预检错误保留草稿，不要求用户先补完整个方案才开始挑成员。

Provider 模型行的“用此模型创建方案”在该来源的**同一**文本草稿写入新方案并导航到详情。只有存在可写的同源草稿才允许带入未保存模型；跨来源时先让模型保存并能在目标来源解析，再创建方案。保存复用原预检、提交及冲突处理。整个状态区只显示与当前操作相关的结果，如“未保存”“已保存，待生效”“已生效”或具体失败。后端 active 快照才决定 Composer 可选项；CAS 冲突保留用户草稿和原目标。

**Composer 采用一个原生选择弹层。** 工具栏展示现选方案名和下拉箭头，窄分屏按 Composer 实际宽度只保留可识别的方案图标及完整可访问名称，发送／停止优先。点击展开 Workbench 锚定列表，键盘命令沿用原 Quick Input 同一数据和选择动作。每项只给名称和必要的首选模型，勾标当前方案；‘2 个备用’等信息放在有需要的行说明／悬停。单一列表按稳定顺序显示，键入匹配名称、成员模型及稳定键，不按 Provider 切一排分组，不重复列出同一项。可沿原行为展示收藏、最近及隐藏，但不因刚选择而把行移位；行级偏好统一进更多操作，底部只留“管理模型方案”，进入同一 Settings 分类并定位当前适用项。偏好仍按 Gateway／Workspace／plan_id 隔离，旧模型偏好不猜测迁移。

选择弹层区分首次读取中、查无匹配、读取失败及当前方案已删除四种情况；错误留在弹层并有重试。权威快照已确认当前方案失效时，Composer 保留输入、停止和阅读能力，给“选择方案”入口，重选后再接受普通发送。单次目录读取失败不足以断定已有方案失效。当前项即使隐藏也可辨认。列表打开时如收到新 active 数据，保留输入与焦点，已删除项不能继续提交。慢响应只回填发起 Session／工作区，关闭或切换分屏不抢焦点、不写到另一会话。弹层按实际锚点与可用区域滚动，避免遮挡发送和改变 Transcript 高度。

**三个控制点只管自己的值。** Composer 的选择只影响当前 Session。Agent 定义页的“默认模型方案”随当前 JSONC 来源保存；工作区范围的 Agent 详情另有“工作区默认方案”，影响新会话和无会话的业务生成，允许“使用 Agent 默认”，只经原默认值 owner 写入。Composer 的确切默认恢复动作若可见，标示将切换到哪一个方案，只替换当前会话。主对话结束后在原 Turn 详情看实际调用模型，回退不在 Composer 换标签，也不新增一组回退通知。

选择待确认时保留原选中值并原位显示进度。同一会话中发起改选的客户端，在收到并装载权威回执前不能提交新的普通消息或另一项切换，正文、附件与键盘焦点保留，已有执行的停止及 steer 仍遵守自己的生命周期。失败沿原 Session 读取恢复当前值，若不能确认则提供重读，不能静默按旧值发出。其它客户端按后端实际受理时已提交的选择，仍由现有业务事件同步。旧的列表或变更回执不能覆盖已观察到的较新会话／配置；并发变更沿原 owner 的提交顺序收敛。

### 7. 性能、观察和最小检查边界

复用现有配置事件和会话事件，通过统一 realtime WS 失效或替换镜像。以配置事件已应用路径判定相关变更，包括方案定义和目录实际显示的成员模型字段；事件只给 active revision 或断线恢复无法确认时允许合并补读一次。工作区默认值变化经原配置流发送成功写入后的默认值失效事件，使用原事件游标，不伪造配置 active revision 或来源应用成功。方案目录使用同一前端 Workbench 内按 Gateway／Workspace 的共享读取结果及在途合并，回执须核归属。只在目录有消费者时补读，pending、仅保存回执和只改工作区默认不重刷方案目录。已选名称随有效目录更新，会话改选由原 Session 事件同步，迟到结果不能覆盖较新观察。按需模型简表沿同一查询与失效机制读取，不另建订阅或轮询。

普通完整暖读取 p95≤500ms、单次≤1500ms；真实会话 Composer 可操作每次≤2000ms，冷数据≤3000ms，沿既有更严格标准。测量包含 Gateway 路由、队列、序列化和 UI，至少20个暖样本记录 p95／max 和 request_id；业务空闲零持续 HTTP，初始化和恢复单列。不得用延迟显示 loading 或扩大 timeout 冒充达标。

### 客户端模型方案状态和选择器的文件名

[工作区目录](../../../src/clients/web/src/api/workspaceDirectories.ts)共享已生效的模型方案与 Agent。`web/src/state/modelPlanState.ts` 维护偏好和改选的待确认状态。Composer、设置页和欢迎页共用其中的目录，发送入口消费改选状态。已打开的 Thread 标签持有共享目录观察，切换标签时 Composer 重新挂载仍使用原目录；关闭标签或失去原连接时释放该标签持有的观察。Workbench 的 `sessions/modelPicker.ts` 实现原生选择器。[共享状态](../../../src/clients/web/src/state/modelPlanState.ts) · [Workbench 选择器](../../../src/clients/workbench/src/sessions/modelPicker.ts#L51)

## Risks / Trade-offs

- 配置步骤增加 → 提供单模型方案及显式“用此模型创建方案”；不自动生成隐含方案。
- 合并后切断引用 → 候选发布核有效方案和本工作区默认，原子 ModelReference、回退数组覆盖及来源定位，避免混出不存在的模型。
- 会话与任务格式横跨多个 owner → 迁齐生产、生成类型、初始化与冷读，分别登记真实变更格式；不全仓无差别换名。
- 共享来源修改影响未知工作区 → 只展示已观察影响，保留原来源权限和 CAS，不引入跨工作区扫描及全局引用索引。
- 旧方案选择被删除 → 历史仍可读，显示明确不可用和原 ID，改选经 Session owner；不默认切到首项。
- 冷却到期时并发请求同时触发尝试 → 在真实派发边界只准入一个探测，其他请求继续检查其冻结候选。现有派生期限、调用额度和工具副作用约束继续守住实际派发与结果接纳。

## Migration Plan

`bun run release:policy list` 当前返回空集合，未取得已验收发布来源；这不是授权清理 dev 数据或为开发残留增加兼容。本规格定义目标结构，实施使用新隔离测试数据。只有取得支持基线或用户明确授权特定来源转换时才新增对应版本步骤，真实 Home 转换与服务同步另按授权执行。

1. Workspace 配置 v4→v5，模型方案定义、Agent 引用、schema、内置值和 source snapshot 格式一并评估；Gateway 配置版本不变。原 Agent 显式请求参数保留。
2. SessionDefaults schema v2→v3，model_by_agent 改为 model_plan_by_agent，保留默认 Agent。session catalog 的当前选择列、创建 intent 及其校验按该 owner 实施时的最新版本递增；不在设计阶段抢占正在并发演进的数据库版本号。
3. 盘点已存在的 ExecutionQueueInput、Job 参数、内部冻结注解、检查点 metadata、派生冻结计划、压缩 recipe 和相关序列化；仅实际改变格式的 owner 提升格式版本。历史模型调用／usage／ModelReference 事实不改写为方案，也不重写会话消息正文和日志。
4. 若确有获支持的旧来源转换：以原 Agent 有序候选生成稳定方案，原显式 preferred_model 形成“该模型置首、其余相对顺序不变”的方案，保持旧执行语义；不丢失同 Provider 的不同 Model。不按显示名去重，也不凭无法确认的来源补造身份。转换所需原配置与持久选择在原维护预检中确认，不能让正常配置保存扫描所有会话来生成方案。
5. 支持转换时复用既有维护入口、owner 锁、备份、事务与 journal，不新建转换服务；未知或缺失来源明确失败、保留原件。缺少支持来源时不实现猜测兼容或自动生成方案，报告环境数据不匹配。
6. 同批切换协议、前后端、SDK 和存储 owner，核全仓调用方后删除旧字段、旧路由与旧模型选择器语义。回退软件需恢复匹配的备份与二进制，禁止新旧 writer 同时写同一数据。

dev 单次授权来源为提交 `436395bfd48c5558ea8acdd14d7cfdeb11292f69` 的两个登记工作区。其 Agent 有序候选与新内置 `default` 完全相同，既有会话、创建回执和已结算队列均选用该首选模型，没有旧 SessionDefaults 文件。通过 `configs.maintenance.model_plans` 显式转换 Workspace 4→5、catalog 12→13、control 21→22 和 rollout 35→36。转换重新校验冻结配置和已结算队列的哈希，保留模型调用事实、消息正文和日志。遇到其他候选、旧默认值、未结算输入或未知版本则保留原件并报出来源。
