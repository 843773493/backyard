"""Gateway HTTP 目标选路的线协议；目标校验与解析仍归 Gateway。"""

TARGET_GATEWAY_ID_HEADER = "X-Backyard-Target-Gateway-Id"
ENTRY_GATEWAY_ID_HEADER = "X-Backyard-Entry-Gateway-Id"
GATEWAY_READ_DEADLINE_HEADER = "X-Backyard-Gateway-Read-Deadline"
# 仅本跳 Gateway 可证明请求尚未发出，代理响应不得转交此头。
DISPATCH_STAGE_HEADER = "X-Backyard-Dispatch-Stage"
GATEWAY_REGISTRATION_ID_HEADER = "X-Backyard-Gateway-Registration-Id"
REVERSE_DESKTOP_CHANNEL_HEADER = "X-Backyard-Reverse-Desktop-Channel"

GATEWAY_ID_HEADER = "X-Backyard-Gateway-Id"
NAVIGATION_ACTOR_HEADER = "X-Backyard-Navigation-Actor"
MEMORY_ACTOR_HEADER = "X-Backyard-Memory-Actor"
MEMORY_WORKSPACE_HEADER = "X-Backyard-Memory-Workspace-Id"
MESSAGE_SUBMISSION_OUTCOME_HEADER = "X-Backyard-Message-Submission-Outcome"

WORKSPACE_COPY_SOURCE_PATH = "/api/gateway/internal/workspace-copy"
WORKSPACE_COPY_ROUTES_HEADER = "X-Backyard-Workspace-Copy-Routes"

# 只向已登记需要执行归属的服务交付宿主身份，第三方 MCP 不接收。
EXECUTION_BOUND_MCP_SERVICE = ("backyard.cua-driver", "desktop", "mcp")
