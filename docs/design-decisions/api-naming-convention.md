# API 接口命名与数据流规范

## 1. 概述

以下是 HTTP 边界 Pydantic 请求和响应的命名约定。内部业务模型沿用所属模块的名称，公开 Protobuf 类型以 [协议定义](../../proto/)为准。

**核心原则**：

- **客户端 → 服务器**：请求数据使用 `Request` 后缀
- **服务器 → 客户端**：响应数据使用 `DTO` 后缀
- **业务实体**：完整的数据对象使用 `{Entity}DTO` 模式
- **操作响应**：非CRUD操作的响应使用 `{Action}ResponseDTO` 模式

---

## 2. 数据流方向定义

### 2.1 客户端 → 服务器（入方向）

客户端发送给服务器的数据，用于创建、更新、控制等操作。

**命名规则**：`{Purpose}Request`

**常见场景**：

- 创建资源：`SessionCreateRequest`、`MessageCreateRequest`
- 更新资源：`SessionUpdateRequest`、`ConfigUpdateRequest`
- 执行操作：`JobControlRequest`、`ToolInvokeRequest`
- 发起请求：`MessageRunRequest`

### 2.2 服务器 → 客户端（出方向）

服务器返回给客户端的数据，包含查询结果、状态、确认等。

**命名规则**：`{Purpose}DTO`

**常见场景**：

- 查询结果：`JobDTO`、`SessionDTO`、`MessageDTO`
- 批量列表：通过 `CursorPage[T]` 包装
- 状态对象：`RuntimeStatusDTO`
- 操作响应：`JobControlResponseDTO`、`ConfigDTO`

---

## 3. 命名模式分类

### 3.1 业务实体 DTO

**模式**：`{Entity}DTO`

**说明**：代表系统中核心业务对象的完整数据表示。

**示例**：

```python
class JobDTO(BaseModel):          # 作业实体
class StepDTO(BaseModel):         # 步骤实体
class SessionDTO(BaseModel):      # 会话实体
class MessageDTO(BaseModel):      # 消息实体
class AgentDTO(BaseModel):        # Agent实体
class ConfigDTO(BaseModel):       # 配置实体
class ToolDTO(BaseModel):         # 工具实体
class ArtifactDTO(BaseModel):     # 产物实体
class WorkspaceDTO(BaseModel):    # 工作区实体
```

**特点**：

- 包含实体的所有关键字段（id、状态、时间戳等）
- 用于 GET 查询、列表返回、嵌套响应等场景
- 独立于特定API端点，是通用数据载体

---

### 3.2 创建/更新请求

**模式**：`{Entity}{Action}Request`

**说明**：客户端发起创建或更新操作的请求体。

**示例**：

```python
class SessionCreateRequest(BaseModel):    # 创建会话
class SessionUpdateRequest(BaseModel):    # 更新会话
class MessageCreateRequest(BaseModel):    # 创建消息
```

**字段特点**：

- 使用 `Optional` 字段表示可更新属性
- 创建请求通常包含必填字段，更新请求字段多为可选
- 不包含系统生成的字段（如 `id`、`created_at`）

---

### 3.3 操作请求（非CRUD）

**模式**：`{Action}Request`

**说明**：执行特定业务操作的控制类请求。

**示例**：

```python
class JobControlRequest(BaseModel):        # 作业控制（暂停/恢复/取消等）
class ToolInvokeRequest(BaseModel):       # 工具调用
class SessionGoalSetRequest(BaseModel):           # 设置会话目标
```

**特点**：

- 动词开头或包含动作关键词（`Control`、`Invoke`、`Start`、`Stop`）
- 参数与操作语义匹配
- 通常包含 `agent_id`、`step_id` 等目标标识

---

### 3.4 操作响应 DTO

**模式**：`{Action}ResponseDTO` 或 `{Action}ResultDTO`

**说明**：非CRUD操作的服务器响应数据。

**示例**：

```python
class JobControlResponseDTO(BaseModel):    # 控制操作结果
# 可能的其他响应类型：
# class SessionResetResponseDTO(BaseModel):
# class JobRetryResponseDTO(BaseModel):
```

**特点**：

- 明确标注 `ResponseDTO` 以区分业务实体 DTO
- 返回操作结果、影响的对象、执行状态
- 可能包含 `job_id`、`status`、`control_state` 等结果字段

---

### 3.5 状态/配置 DTO

**模式**：`{Entity}{Status}DTO` 或 `{Config}DTO`

**说明**：表示特定状态集合或配置信息。

**示例**：

```python
class RuntimeStatusDTO(BaseModel):               # 运行时状态
class ConfigDTO(BaseModel):                     # 系统配置
```

---

### 3.6 事件相关类（独立模式）

**说明**：事件系统使用独立的命名模式，不受 Request/DTO 约束。

**模式**：

```python
# 基类
class BaseEvent(BaseModel): ...

# Payload（纯数据载体，无后缀）
class MessageCreatedPayload(BaseModel): ...
class JobCreatedPayload(BaseModel): ...
class JobStartedPayload(BaseModel): ...
class AgentStartPayload(BaseModel): ...
class ErrorPayload(BaseModel): ...

# 具体事件（带type字面量）
class MessageCreatedEvent(BaseEvent): ...
class JobCreatedEvent(BaseEvent): ...
class AgentStartEvent(BaseEvent): ...
# 事件类型采用 PascalCase 动词过去式，type 字段为 snake_case

# Discriminated Union
Event = Union[MessageCreatedEvent, JobCreatedEvent, ...]
```

**命名逻辑**：

- `Payload` — 事件携带的数据，纯数据结构
- `Event` — 完整事件（含 `event_id`、`timestamp`、`type`、`payload`）
- `type` 字段使用 snake_case 字符串字面量（如 `"message_created"`）

---

## 4. 当前端点与协议

以实际实例的 `/api/v1/docs` 和 `/api/gateway/docs` 核对路径、请求、响应和状态码。会话消息使用精确 Thread 路由。Goal 保留会话 API，设置和清除交给持久任务运行时。[消息路由](../../app/api/messages.py) · [会话 Goal 路由](../../app/api/sessions.py)

运行受理使用一次性 JSON 回执，事件观察使用独立订阅。常驻业务 HTTP 事件源以 NDJSON 交付，页面通过共享 `/api/gateway/realtime` 接收 JSON 文本事件。有限请求流沿用各自的 HTTP 合同。消息的现行 DTO、状态码和路由见[消息受理](../../app/api/messages.py)、[消息流](../../app/api/message_stream.py)及服务的 OpenAPI。[页面实时订阅](../architecture/runtime-distribution.md#页面实时订阅)

---

## 5. 命名一致性检查清单

创建新的 Schema 类时，请确认：

- [ ] 数据流向是 **客户端 → 服务器**？ → 使用 `Request` 后缀
- [ ] 数据流向是 **服务器 → 客户端**？ → 使用 `DTO` 后缀
- [ ] 是 **业务实体** 的完整表示？ → 使用 `{Entity}DTO` 模式
- [ ] 是 **操作响应** 而非业务实体？ → 使用 `{Action}ResponseDTO` 模式
- [ ] 是 **事件 Payload**？ → 使用 `{EventName}Payload`（无后缀）
- [ ] 是 **事件本身**？ → 继承 `BaseEvent`，类名以 `Event` 结尾
- [ ] 类名是否与已有命名模式一致？（如 `Create`/`Update`/`Control`/`Invoke`）

---

## 6. 反面示例（应避免）

```python
# ❌ 模糊不清：不知道是请求还是响应
class JobControlData(BaseModel): ...

# ❌ 错误方向：Response 应该是服务器→客户端，但未使用 DTO 后缀
class JobControlResponse(BaseModel): ...  # 应改为 JobControlResponseDTO

# ❌ 错误方向：Create 应该是客户端→服务器，但未使用 Request 后缀
class MessageCreate(BaseModel): ...  # 应改为 MessageCreateRequest

# ❌ 冗余：ResponseDTO 重复（Response 已隐含响应语义）
class JobControlResponseResponseDTO(BaseModel): ...

# ❌ 不一致：其他都用 Request，这个用 Form
class SessionCreateForm(BaseModel): ...
```

---

## 7. 与事件系统的区别

注意：**事件（Event）系统**独立于 API 请求/响应流：

- **API Schema**：`Request` / `DTO` — 用于 HTTP 接口
- **Event Schema**：`Event` / `Payload` — 描述领域事件与事件正文

两者数据结构和用途不同：

```python
# API：客户端与服务器间
MessageCreateRequest  → 创建消息（HTTP POST）
MessageDTO            ← 查询消息（HTTP GET）

# 事件：领域事件及其正文
MessageCreatedEvent   → 消息已创建事件（事件总线）
MessageCreatedPayload → 事件负载
```

---

现用事件类型及派生结构见 [事件模型](../../app/schemas/event/__init__.py)。
