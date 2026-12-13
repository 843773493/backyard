"""工作区领域错误与调用方可读的原因。"""


class WorkspaceError(Exception):
    default_message = "internal server error"

    def __init__(self, details: object = None) -> None:
        super().__init__(str(details) if details else self.default_message)


class ForbiddenError(WorkspaceError):
    default_message = "forbidden"


class NotFoundError(WorkspaceError):
    default_message = "resource not found"
