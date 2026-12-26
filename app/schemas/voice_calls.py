"""工作台与目标工作区之间的 WebRTC 协商，不公开上游会话身份。"""

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.canonical_params import CanonicalSessionId, CanonicalThreadId


class VoicePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sdp: str = Field(min_length=1, max_length=131072, repr=False)
    voice: str | None = Field(default=None, min_length=1, max_length=64)


class VoiceCallRequest(VoicePreview):
    session_id: CanonicalSessionId
    thread_id: CanonicalThreadId


class VoiceAnswer(BaseModel):
    call_id: str
    sdp: str = Field(repr=False)
