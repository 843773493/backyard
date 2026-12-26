## MODIFIED Requirements

### Requirement: [Ingestion] A normalized upstream delta is committed before live fanout

系统 MUST 在上游 raw chunk 与最终 `AIMessageChunk`/AIMessage 聚合之间产生规范化的模型 delta，并严格按 `raw chunk → NormalizedModelDelta → event/checkpoint commit → live fanout → AIMessageChunk → LangChain aggregation` 顺序处理。消息流和最终 AIMessage MUST 由同一份规范化结果派生；每个对外可见的 `block.delta` MUST 先按下述强度提交事件和能重建其展示状态的 checkpoint，再发送给在线订阅者。是否存在前端连接只影响 live fanout，不影响消息流提交。

仅限系统自动分配事件 ID、日志可无损回放、`operation=append` 且只追加普通文字的 `block.delta`，其载体为 `text`、`output_text`、`reasoning`、`reasoning_content` 或 `thinking`。此类记录 SHALL 完整写入原事件日志并成功 `flush` 到操作系统即可完成普通提交，除同步节点外 MUST NOT 逐片等待 `fsync`。不合并事件，不增加等待下一片的延迟。展示状态由可恢复的快照及后续日志共同表示，无须为每片另写快照。

其余事件 MUST 在提交完成前对同一事件日志执行 `fsync`，同时覆盖此前未同步的文字。包括结构化推理、密文、工具参数、显式幂等事件、工具执行与结果、控制、模型和流生命周期。原每 32 个事件的快照节点及裁剪前 MUST 同步日志，不能发布依赖未同步日志的磁盘快照。原文件关闭、索引和必要的裁剪步骤仍须成功才能确认提交。

#### Scenario: Backend task runs without a frontend subscriber

- **WHEN** 后台任务产生模型 delta 但当前没有前端连接
- **THEN** 系统仍持久化事件、block 投影和 stream 状态，不执行网络 fanout，稍后连接的客户端可以通过 replay 或 snapshot 获取状态

#### Scenario: A subscriber receives only committed events

- **WHEN** 一个规范化 delta 被处理
- **THEN** 只有在事件及可恢复投影按其要求提交后，在线订阅者才会收到它。写入、flush 或所需同步失败时不得作为成功事件推送

#### Scenario: A slow subscriber cannot stop model processing

- **WHEN** 在线订阅者的有界队列满了
- **THEN** 系统断开或暂停该订阅者并要求其使用 event_seq/snapshot 修复缺口，不能让模型上游无限等待该客户端

#### Scenario: Commit failure does not leak an uncommitted delta

- **WHEN** 规范化 delta 在 event/checkpoint 持久化完成前失败
- **THEN** 系统不得向在线订阅者发布该 event_seq，也不得继续把该未提交 delta 作为成功的 LangChain 流片段；AgentLoop 必须获得明确的失败

#### Scenario: Hook failure stops downstream aggregation

- **WHEN** raw chunk 规范化、TurnStream 提交或 checkpoint 持久化失败
- **THEN** provider 不得继续为该 chunk 生成 `AIMessageChunk` 或调用 LangChain 聚合；当前 ModelCall 进入明确的失败/恢复路径，不能由 `on_chat_model_stream` 补发第二份 delta

#### Scenario: A committed delta survives fanout failure

- **WHEN** event/checkpoint 已按本事件要求提交，但 live fanout 前后发生断线、队列溢出或仅应用进程退出，操作系统及存储保持正常
- **THEN** 已提交的 event_seq 保持不变，客户端通过 replay 或 snapshot 获取该 delta，fanout 失败不能回滚消息流

#### Scenario: Every production provider uses the pre-aggregation hook

- **WHEN** LiteLLM Chat、LiteLLM Responses 或 Anthropic provider 收到 raw chunk
- **THEN** provider 在生成 `AIMessageChunk` 和调用 LangChain callback/聚合前，先将该 chunk 规范化并提交到同一个消息流 hook；生产 provider 不得把 `on_chat_model_stream` 重新作为实时消息流的回退来源

#### Scenario: A shared cancelable reader stops a pending provider read

- **WHEN** LiteLLM Chat、LiteLLM Responses 或 Anthropic SDK raw stream 正在等待 `anext()`，且该 Turn 的 `CancellationSignal` 被触发
- **THEN** 统一读取器主动取消 pending `anext()` 任务，调用并等待 Provider 的 `aclose()`/`close()`，再等待读取任务真正结束后抛出结构化取消；Provider 不得只依赖 `aclose()` 是否恰好唤醒 `anext()`，也不得为每个 Provider 复制一套取消竞速实现

#### Scenario: Current chunk processing is not cut in half

- **WHEN** raw chunk 已经被读取，规范化、消息流提交或 `AIMessageChunk` 转换期间收到取消
- **THEN** 当前消费任务完成该 chunk 的处理边界，不由读取器调用 `task.cancel()` 打断；writer 按 delta 与 `interrupt.requested` 的线性化顺序决定该 delta 是否生效，处理结束后的下一次读取停止上游

#### Scenario: Provider cleanup waits for the read task

- **WHEN** Provider 流在读取任务 pending 时收到用户中断、Provider 异常、消费者提前退出或外层 task cancellation
- **THEN** 统一读取器执行幂等 close，并等待读取任务结束后再退出；close 或读取任务异常不能静默吞掉，AgentLoop 获得明确的取消、Provider error 或 execution_lost 事实

#### Scenario: Empty provider chunks do not create phantom deltas

- **WHEN** Provider 发送只包含 usage、finish reason、role 或其它 metadata 的空 chunk
- **THEN** 规范化器只推进 ModelCall/block 的完成状态，不产生空的可见 `block.delta`、新的 block 或新的 tool call

#### Scenario: Missing reasoning item IDs remain stable

- **WHEN** `reasoning_items` 的 Provider chunk 没有稳定 item ID，但后续 chunk 继续更新同一 reasoning item
- **THEN** 规范化器在该 ModelCall 内生成并复用稳定的本地 item key，不能每个 chunk 创建一个新的 item 或丢失已有 patch

#### Scenario: 连续文字跨过快照节点

- **WHEN** 从已同步的 32 倍数序号起，连续追加 33 条普通正文或思考片段，没有裁剪或其他事件
- **THEN** 每条按原序号及时交付，前 31 条只需 flush，第 32 条完成一次事件日志 fsync 后才允许发布对应磁盘快照，第 33 条恢复普通提交
- **AND** 首片不等待下一片，未连接客户端时采用相同提交规则

#### Scenario: 普通文字之后出现工具或打断

- **WHEN** 已交付多条尚未同步的文字，随后提交 `tool.started`、`interrupt.requested` 或模型结束事件
- **THEN** 原 writer 将关键事件及此前的文字一起同步。同步成功前不得放行该工具执行、确认该打断并传播取消或发布模型结束
- **AND** 打断先于迟到片段提交时继续拒绝迟到片段，不为清空待同步文字重开写入

#### Scenario: 新事件无需单独接入同步策略

- **WHEN** 原协议已允许一种新事件或新载体，调用方经原 writer 提交，存储层未将其纳入普通文字例外
- **THEN** 消息流存储 MUST 默认执行 `fsync`，无需补登记或传入同步选项。即使载荷带有 `text` 字段，也不能据此省略同步
- **AND** 新 Provider 使用已有的纯文字追加语义时自动复用同一例外。未通过协议校验的输入仍拒绝写入

#### Scenario: 同步边界与载荷投影
- **WHEN** 在序号 30 同步一个关键事件，随后连续追加序号 31、32、33 的纯文字，并分别送入多字节文字、转义文本、`refusal` 和带额外结构的追加
- **THEN** 第 32 条仍按原绝对序号同步。只有实际日志载荷无损且满足普通例外的片段允许弱同步，字符数相同不证明编码大小或恢复效果相同

#### Scenario: 结构化片段和同步失败

- **WHEN** 输入结构化推理、工具参数、显式事件 ID 或无法无损重放的片段，或者工具结果、流终态的同步失败
- **THEN** 这些事件不得使用弱同步。同步错误明确返回，原记录可能已经写入，重读到记录本身不能证明同步成功。按原身份对账，不重做已发生的工具副作用或覆盖权威终态

### Requirement: [Recovery] Stream state is recoverable across arbitrary crash boundaries

系统 MUST 将事件和能重建当前展示状态的 checkpoint 作为同一提交边界，按上述同步强度从实际完整的连续日志及匹配快照恢复。系统 MUST NOT 依赖后端在崩溃前发送 `backend.crashed` 事件，也 MUST NOT 在完成该事件要求的提交前 fanout。仅操作系统崩溃或断电允许丢失最近一次成功同步之后已交付的普通文字尾部，最多 31 条。该例外不适用于已同步的关键事实、原 Rollout 记录或已提交终态。

#### Scenario: Crash before event commit

- **WHEN** raw delta 尚未提交或仅分配了 event_seq，恢复时没有对应完整记录
- **THEN** 恢复状态不包含该 delta，也不伪造一个不存在的事件

#### Scenario: Crash after event commit but before fanout

- **WHEN** 事件与 checkpoint 已按其要求提交，系统正常运行而后端进程在 live fanout 前退出
- **THEN** 重连通过 replay 或 snapshot 补回该事件，且其 event_seq 不会改变

#### Scenario: Running state has no safe continuation proof

- **WHEN** 恢复扫描发现消息流仍处于运行中，但没有足够检查点证明模型或工具可以安全续接
- **THEN** 系统发布或在 snapshot 中表达 `stream.failed`，failure code 为 `execution_lost`，并将 `resumable` 设为 false

#### Scenario: Recovery does not silently replay side effects

- **WHEN** 崩溃发生在模型请求或工具执行边界
- **THEN** 系统恢复已知的 attempt 和工具事实，但默认不自动重放模型调用或可能有副作用的工具调用

#### Scenario: The interrupt gate rejects late model deltas

- **WHEN** `interrupt.requested` 已按顺序持久化，而 provider 随后才到达新的模型 delta 或 `stream.completed`
- **THEN** writer 拒绝新的 block/tool/model 产生事件和完成事件；已开始的 block/tool 只允许提交收尾事实，最终只能进入 `stream.interrupted` 或 `stream.failed`

#### Scenario: Repeated interrupt does not replace the first request

- **WHEN** stream 已处于 `interrupting`，用户再次点击中断
- **THEN** 系统返回 `interrupt.rejected(reason=already_interrupting)`，保留第一次的 `interrupt_request_id` 和请求状态

#### Scenario: 整机掉电丢失普通文字尾部

- **WHEN** 最近一次同步后部分普通文字仍完整、余下尾文丢失或只留下不完整的末条记录
- **THEN** 恢复完整连续的前缀，保留实际存在的完整文字及序号，沿原规则截断未完成的尾记录，不用前端缓存或 Trace 补写文字，不自动重发模型或工具
- **AND** 不能用该例外跳过日志中间损坏、归属错误、快照超前或不可补齐的缺口

#### Scenario: 末条文字跨字节断开或缺少换行
- **WHEN** 最后一条日志分别在多字节字符内、完整 JSON 后换行前中断，或最后一条带换行的记录已经损坏
- **THEN** 只修复可确认的未完成尾部。完整记录保留，追加下一事件再重开时两条各出现一次。已结束的坏记录或修复失败明确报错，不能继续追加

#### Scenario: 裁剪与快照同步交错

- **WHEN** 普通片段触发日志裁剪，上一版异步快照仍在写入
- **THEN** 先同步覆盖当前记录的日志并结清旧快照，确认当前快照与必要的幂等事实已发布后才替换旧日志。任一步失败不得丢弃唯一可恢复的前缀
