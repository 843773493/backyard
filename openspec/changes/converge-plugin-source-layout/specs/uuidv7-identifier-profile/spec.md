## MODIFIED Requirements

### Requirement: JS 服务进程与浏览器前端的 v7 可用性边界必须显式声明

系统 MUST 显式声明并区分各运行面的 v7 可用性，MUST NOT 伪造统一：

- `plugins/developer-tools/src/browser/server/` 与 `plugins/developer-tools/src/terminal/server/` 的后端进程由 **Node** 启动（`BACKYARD_NODE_BIN`，见 `app/gateway/runtime/workspace_process.py`）；实测 Node 22 无 `crypto.randomUUIDv7`。其另行生成的 id（`screenshot_` / `download_` / `page_` / `preset_` 等）MUST 被声明为**非 canonical 身份**，允许继续使用 v4。
- `src/clients/web` 是浏览器构建产物，**其生产代码**没有任何 `Bun.*` 引用（浏览器运行时并不提供 `Bun`，注释或测试中的提及不代表运行时依赖）；其生成的附件 file id（`inline:{uuid}:{name}`）MUST 被声明为**非 canonical 身份**，允许继续使用 v4。
- Workspace 资源 owner（`app/services/business/workspace_resources/owner.py`）通过统一 `create_uuid_hex()` 分配 `term_`、`browser_` 身份，Node 只接受并使用该身份；两者不属于上述 Node 自行分配 UUIDv4 的豁免，且其资源命名空间仍不得充当 Session/Thread。
- 上述非 canonical id MUST NOT 被当作 session/thread 身份，MUST NOT 进入 canonical 校验器所在的命名空间。

#### Scenario: 非 canonical id 明确豁免
- **WHEN** Node 服务进程或浏览器前端生成一个本地 id
- **THEN** 该 id MUST 被标注为非 canonical 身份，MUST NOT 断言其已满足 v7 profile，也 MUST NOT 让 canonical 校验器接受它作为 session/thread 身份

#### Scenario: 前端不得假装可用 Bun
- **WHEN** `src/clients/web` 需要生成 id
- **THEN** 它 MUST NOT 依赖 `Bun.randomUUIDv7`（浏览器无 `Bun`），并 MUST 按上述非 canonical 边界处理

### Requirement: canonical 与豁免身份的边界必须显式且豁免不得扩张

系统 MUST 显式枚举哪些 id 属于 **canonical 身份（受 UUIDv7 位 profile 约束）**、哪些属于**明确豁免（允许继续 UUIDv4）**，MUST NOT 只把该区分留在设计散文中。

- **canonical 身份（MUST 满足 v7 位 profile）**：由唯一 id 工厂产出的 `session_id`（`ses_`）、`thread_id`（`thr_`），以及任何进入 canonical 校验器命名空间、被持久化为目录叶名 / SQLite 主键 / typed ref owner key 的 id。
- **明确豁免（MAY 继续 UUIDv4，且 MUST 标注为非 canonical）**：`plugins/developer-tools/src/browser/server/` 与 `plugins/developer-tools/src/terminal/server/` 在 **Node** 运行时（`BACKYARD_NODE_BIN`）生成的 `screenshot_` / `download_` / `page_` / `preset_` 等本地 id；`src/clients/web` 在**浏览器**（无 `Bun.*`）生成的 `inline:` 附件 file id。

豁免理由 MUST 是可验证的事实：Node 22 无 `crypto.randomUUIDv7`，浏览器无 `Bun.randomUUIDv7`；这些 id 非 session/thread 身份、不进入 canonical 校验器命名空间。

豁免 MUST NOT 被扩张到 canonical id 面：任何 session/thread 身份（含新建的、含由 JS/TS 侧传递进来的）MUST NOT 借本豁免继续使用 v4。

#### Scenario: 豁免枚举可机械核对
- **WHEN** 审计豁免范围
- **THEN** 每个豁免 id 都能对应到一个 Node 服务进程或浏览器生成点，且每个 canonical 身份都能对应到唯一 id 工厂或 canonical 校验器调用点

#### Scenario: 豁免不得扩张到 canonical id
- **WHEN** 某个 session_id 或 thread_id 由 JS/TS 侧（Node 服务进程或浏览器）生成或被提交到 canonical 校验器
- **THEN** 它 MUST 被拒绝，MUST NOT 以「Node/浏览器拿不到 v7」为由复用本豁免
