"""当前工作区的听写与实时通话入口。"""

from io import BytesIO
from typing import Annotated

from backyard_plugin_sdk.http import get_request_id
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api import voice_calls
from app.api.deps import get_config_service, verify_local_token
from app.protocol.http_operations import http_operation
from app.runtime.voice_transcription import transcribe_recording
from app.schemas.internal_v2.common import APIResponse
from app.services.infrastructure.attachment_blob_catalog.uploads import (
    MAX_ATTACHMENT_BYTES,
)
from app.services.infrastructure.config_service import ConfigService

router = APIRouter(prefix="/voice", tags=["voice"], dependencies=[Depends(verify_local_token)])
router.include_router(voice_calls.router)
MAX_RECORDING_BYTES = min(25_000_000, MAX_ATTACHMENT_BYTES)
_RECORDING_TYPES = {"audio/webm": "webm", "audio/mp4": "mp4", "audio/wav": "wav", "audio/mpeg": "mp3"}


@router.post("/transcriptions")
@http_operation("workspace", "write")
async def transcribe(
    request: Request, response: Response,
    config: Annotated[ConfigService, Depends(get_config_service)],
    request_id: Annotated[str, Depends(get_request_id)],
) -> APIResponse[dict[str, str]]:
    extension = _RECORDING_TYPES.get(request.headers.get("content-type", "").partition(";")[0].strip().lower())
    if not extension:
        raise HTTPException(415, "听写需要 WebM、MP4、WAV 或 MP3 音频")
    with BytesIO() as audio:
        audio.name = f"dictation.{extension}"
        async for chunk in request.stream():
            if audio.tell() + len(chunk) > MAX_RECORDING_BYTES:
                raise HTTPException(413, f"录音超过 {MAX_RECORDING_BYTES} 字节限制，请缩短后重试")
            audio.write(chunk)
        if not audio.tell():
            raise HTTPException(400, "没有收到录音")
        audio.seek(0)
        try:
            model = await config.prepare_voice_model("transcription")
            text = await transcribe_recording(model, audio)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        except TimeoutError as error:
            raise HTTPException(504, str(error)) from error
        except ConnectionError as error:
            raise HTTPException(502, str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return APIResponse(data={"text": text}, request_id=request_id)
