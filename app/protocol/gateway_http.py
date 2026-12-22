"""Gateway HTTP 目标选路的线协议；目标校验与解析仍归 Gateway。"""

TARGET_GATEWAY_ID_HEADER = "X-Backyard-Target-Gateway-Id"

GATEWAY_ID_HEADER = "X-Backyard-Gateway-Id"
NAVIGATION_ACTOR_HEADER = "X-Backyard-Navigation-Actor"
MEMORY_ACTOR_HEADER = "X-Backyard-Memory-Actor"
MESSAGE_SUBMISSION_OUTCOME_HEADER = "X-Backyard-Message-Submission-Outcome"

WORKSPACE_COPY_SOURCE_PATH = "/api/gateway/internal/workspace-copy"
WORKSPACE_COPY_ROUTES_HEADER = "X-Backyard-Workspace-Copy-Routes"
