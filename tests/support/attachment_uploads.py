"""构造真实消息入口接受的内联附件。"""

from __future__ import annotations

import base64

from app.schemas.internal_v2.message import (
    AttachmentRef,
)


def upload(data: bytes, *, mime: str = "text/plain") -> AttachmentRef:
    return AttachmentRef(file_id="inline:input", name="输入文件", content_type=mime,
                         data_url="data:" + mime + ";base64," + base64.b64encode(data).decode())
