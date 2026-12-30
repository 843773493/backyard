"""工作区通话入口。"""

from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Response

from app.api.deps import get_voice_calls
from app.protocol.http_operations import http_operation
from app.schemas.internal_v2.common import APIResponse
from app.schemas.voice_calls import VoiceAnswer, VoiceCallRequest, VoicePreview
from app.services.orchestration.voice_calls import VoiceCalls

router = APIRouter(prefix="/calls", tags=["voice"])
Calls = Annotated[VoiceCalls, Depends(get_voice_calls)]
RequestId = Annotated[str, Depends(get_request_id)]


@router.get("/voices")
@http_operation("workspace", "read")
async def list_voices(request_id: RequestId, calls: Calls) -> APIResponse[dict[str, list[str]]]:
    try:
        voices = calls.voices()
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return APIResponse(data={"voices": voices}, request_id=request_id)


@router.post("")
@http_operation("workspace", "write")
async def start_call(
    payload: VoiceCallRequest, response: Response, request_id: RequestId, calls: Calls,
) -> APIResponse[VoiceAnswer]:
    return await _open(payload, response, request_id, calls)


@router.post("/preview")
@http_operation("workspace", "write")
async def preview_voice(
    payload: VoicePreview, response: Response, request_id: RequestId, calls: Calls,
) -> APIResponse[VoiceAnswer]:
    return await _open(payload, response, request_id, calls)


async def _open(payload: VoicePreview, response: Response, request_id: str, calls: VoiceCalls) -> APIResponse[VoiceAnswer]:
    response.headers["Cache-Control"] = "no-store"
    try:
        answer = await calls.open(payload)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except ConnectionError as error:
        raise HTTPException(502, str(error)) from error
    except TimeoutError as error:
        raise HTTPException(504, "语音会话建立超时") from error
    return APIResponse(data=answer, request_id=request_id)


@router.delete("/{call_id}")
@http_operation("workspace", "write")
async def hang_up(call_id: str, request_id: RequestId, calls: Calls) -> APIResponse[dict[str, bool]]:
    await calls.hang_up(call_id)
    return APIResponse(data={"closed": True}, request_id=request_id)
