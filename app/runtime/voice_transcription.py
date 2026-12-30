"""用本次显式选择的模型和出口转写录音，不进入对话录放与附件存储。"""

import asyncio
from io import BytesIO

import httpx

from app.runtime.http_tls import auxiliary_service_tls_context


async def transcribe_recording(model: dict, recording: BytesIO) -> str:
    from openai import APIError, AsyncOpenAI

    from app.runtime.litellm_runtime import litellm

    routes = model["proxy_routes"]
    key = model["api_key"]
    if not key:
        raise ValueError("听写模型未配置有效凭据")
    verify = auxiliary_service_tls_context(http2=True)
    async with httpx.AsyncClient(
        verify=verify, trust_env=False, http2=True, mounts=routes.async_mounts(verify=verify, http2=True),
    ) as http:
        client = AsyncOpenAI(base_url=model["endpoint"], api_key=key, http_client=http, max_retries=0,
                             default_headers=model.get("request_options", {}).get("default_headers"))
        try:
            async with asyncio.timeout(60):
                result = await litellm.atranscription(
                    model=model["model"], file=recording, custom_llm_provider="openai", api_key=key,
                    api_base=model["endpoint"], client=client, timeout=60, max_retries=0,
                )
        except (litellm.Timeout, TimeoutError):
            raise TimeoutError("听写服务响应超时") from None
        except (APIError, httpx.HTTPError) as error:
            # SDK 异常可能直接包含密钥和录音内容，只返回可定位的类别与状态。
            status = getattr(error, "status_code", None)
            detail = f"HTTP {status}" if isinstance(status, int) else type(error).__name__
            raise ConnectionError(f"听写服务请求失败（{detail}）") from None
    if not isinstance(result.text, str) or not result.text.strip():
        raise ConnectionError("听写服务未返回有效文字，请重新录制")
    return result.text
