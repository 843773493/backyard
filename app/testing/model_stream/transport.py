from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from hashlib import sha256
from os import environ
from pathlib import Path

import httpx

from app.core.filesystem import atomic_write
from app.core.phase_observer import observe_phase, observe_phase_sync

from .assets import (
    ModelStreamCassette,
    StreamFrame,
    StreamScenario,
    build_cassette,
)
from .context import ModelCallIdentity, current_model_call_identity
from .errors import ModelStreamAssetError, ModelStreamError
from .matcher import redact_url_for_asset, safe_request_match_fields
from .protocols import StreamProtocolCodec, get_protocol_codec
from .recording import (
    Attempt,
    RecordSession,
    diagnostic_request,
    reported_usage,
    validate_capture,
)
from .replay import ReplayCoordinator


class _ReplayByteStream(httpx.AsyncByteStream, httpx.SyncByteStream):
    def __init__(
        self, frames: tuple[StreamFrame, ...], codec: StreamProtocolCodec,
        model_call_id: str | None, attempt: Attempt | None,
    ) -> None:
        self._frames = enumerate(frames)
        self._frame_count = len(frames)
        self._codec = codec
        self._model_call_id = model_call_id
        self._attempt = attempt
        self._closed = False

    def _encode(self, frame: StreamFrame) -> bytes:
        chunk = self._codec.encode(frame)
        if self._attempt and self._codec.is_terminal(frame):
            self._attempt.receipt["status"] = "complete"
        return chunk

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, frame in self._frames:
            if self._closed:
                return
            if self._model_call_id is not None:
                await observe_phase(self._model_call_id, f"model.response_frame/{index}",
                                    details={"frameCount": self._frame_count})
            yield self._encode(frame)

    async def aclose(self) -> None:
        self._closed = True

    def __iter__(self) -> Iterator[bytes]:
        for index, frame in self._frames:
            if self._closed:
                return
            if self._model_call_id is not None:
                observe_phase_sync(self._model_call_id, f"model.response_frame/{index}",
                                   details={"frameCount": self._frame_count})
            yield self._encode(frame)

    def close(self) -> None:
        self._closed = True


class _SSEFrameRecorder:
    def __init__(self, codec: StreamProtocolCodec) -> None:
        self._buffer = bytearray()
        self._codec = codec
        self.frames: list[StreamFrame] = []
        self.saw_done = False

    def feed(self, chunk: bytes) -> None:
        self._buffer.extend(chunk)
        while True:
            end = self._frame_end()
            if end is None:
                return
            raw_frame = bytes(self._buffer[:end])
            del self._buffer[: end + self._delimiter_length(end)]
            self._parse_frame(raw_frame)

    def finish(self) -> None:
        if self._buffer:
            raise ModelStreamAssetError(
                "recorded response 结束时存在未完成的 SSE frame"
            )
        if not self.saw_done:
            raise ModelStreamAssetError(
                f"recorded response 缺少 protocol={self._codec.protocol_id!r} terminal frame"
            )
        self._codec.validate_stream(
            self.frames,
            label=f"recorded response protocol={self._codec.protocol_id!r}",
        )

    def _frame_end(self) -> int | None:
        lf_end = self._buffer.find(b"\n\n")
        crlf_end = self._buffer.find(b"\r\n\r\n")
        positions = [position for position in (lf_end, crlf_end) if position >= 0]
        return min(positions) if positions else None

    def _delimiter_length(self, end: int) -> int:
        return 4 if self._buffer[end : end + 4] == b"\r\n\r\n" else 2

    def _parse_frame(self, raw_frame: bytes) -> None:
        text = raw_frame.decode("utf-8")
        data_lines: list[str] = []
        event_name: str | None = None
        for line in text.replace("\r\n", "\n").split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line[6:].removeprefix(" ")
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].removeprefix(" "))
        if not data_lines:
            return
        data = "\n".join(data_lines)
        frame = self._codec.decode(event_name=event_name, data=data)
        self.frames.append(frame)
        if self._codec.is_terminal(frame):
            self.saw_done = True


class _RecordingByteStream(httpx.AsyncByteStream, httpx.SyncByteStream):
    def __init__(
        self,
        upstream: httpx.AsyncByteStream | httpx.SyncByteStream,
        recorder: _SSEFrameRecorder,
        complete: Callable[[], None],
        incomplete: Callable[[str], None],
    ) -> None:
        self._upstream = upstream
        self._recorder = recorder
        self._complete = complete
        self._incomplete = incomplete
        self._finished = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._upstream:
                self._feed(chunk)
                yield chunk
            self._finish()
        except BaseException:
            self._interrupt()
            raise

    async def aclose(self) -> None:
        try:
            self._close_recording()
        finally:
            await self._upstream.aclose()

    def __iter__(self) -> Iterator[bytes]:
        try:
            for chunk in self._upstream:
                self._feed(chunk)
                yield chunk
            self._finish()
        except BaseException:
            self._interrupt()
            raise

    def close(self) -> None:
        try:
            self._close_recording()
        finally:
            self._upstream.close()

    def _feed(self, chunk: bytes) -> None:
        if not self._finished:
            try:
                self._recorder.feed(chunk)
            except Exception as error:  # noqa: BLE001 — 录制旁路故障只结算到收据，不能触发业务重试。
                self._interrupt(type(error).__name__)

    def _finish(self) -> None:
        if not self._finished:
            try:
                self._recorder.finish()
                self._complete()
                self._finished = True
            except Exception as error:  # noqa: BLE001 — 录制旁路故障只结算到收据，不能触发业务重试。
                self._interrupt(type(error).__name__)

    def _interrupt(self, reason: str = "interrupted") -> None:
        if not self._finished:
            self._finished = True
            self._incomplete(reason)

    def _close_recording(self) -> None:
        # SDK 可在终止帧后主动关闭，无需等待上游连接读尽才承认完成。
        if self._recorder.saw_done:
            self._finish()
        else:
            self._interrupt()


def _request_body(request: httpx.Request) -> dict[str, object]:
    try:
        parsed: object = json.loads(request.content)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _safe_response_headers(headers: httpx.Headers) -> dict[str, str]:
    safe_names = {"content-type", "cache-control", "x-request-id"}
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in safe_names
    }


def _recorded_cassette(
    *,
    request: httpx.Request,
    response: httpx.Response,
    frames: tuple[StreamFrame, ...],
    asset_id: str,
    protocol: str,
    attempt: Attempt | None,
) -> ModelStreamCassette:
    body = _request_body(request)
    model = body.get("model")
    if attempt:
        if response.status_code != 200:
            raise ModelStreamAssetError("仅支持完整成功的 SSE 响应")
        validate_capture(request, frames)
    match = attempt.match(frames) if attempt else safe_request_match_fields(request)
    if "stream" not in match:
        match["stream"] = body.get("stream") is True
    if isinstance(model, str) and "model" not in match:
        match["model"] = model
    cassette = build_cassette(
        asset_id=asset_id,
        url=redact_url_for_asset(str(request.url)),
        model=str(model or "recorded-model"),
        match={key: value for key, value in match.items() if key != "model"},
        frames=frames,
        protocol=protocol,
        source="recorded",
        status=response.status_code,
        headers={} if attempt else _safe_response_headers(response.headers),
        identity=attempt.request.identity if attempt else None,
        replay=attempt.replay if attempt else None,
    )
    return cassette


def _write_json_atomically(path: Path, payload: Mapping[str, object]) -> str:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode()
    atomic_write(path, encoded)
    return sha256(encoded).hexdigest()


class ModelStreamHTTPTransport(httpx.AsyncBaseTransport, httpx.BaseTransport):
    """LiteLLM 使用的 HTTPX transport：replay 不触网，record 旁路采集。"""

    def __init__(
        self,
        *,
        scenario: StreamScenario,
        mode: str,
        replay_policy: str,
        artifact_root: Path,
        matching_policy: str = "strict",
        purpose: str = "agent",
        live_transport: httpx.AsyncBaseTransport | None = None,
        sync_live_transport: httpx.BaseTransport | None = None,
    ) -> None:
        if mode not in {"record", "replay"} and not (mode == "off" and replay_policy == "semantic"):
            raise ModelStreamError(f"不支持的 model stream transport mode: {mode!r}")
        if matching_policy != "strict":
            raise ModelStreamError(
                f"不支持的 model stream matching policy: {matching_policy!r}"
            )
        if replay_policy not in {"request_reusable", "call_identity", "semantic"}:
            raise ModelStreamError(f"不支持的 replay policy: {replay_policy!r}")
        protocol = scenario.cassette.metadata.get("protocol")
        if not isinstance(protocol, str):
            raise ModelStreamError("model stream cassette 缺少有效 protocol metadata")
        codec = None if protocol == "mixed" else get_protocol_codec(protocol)
        if codec is not None:
            codec.require_runtime()
        elif mode == "record":
            raise ModelStreamError(
                "model stream mixed cassette 仅支持 replay；record 必须为单一 protocol"
            )
        self._scenario = scenario
        self._codec = codec
        self._mode = mode
        self._artifact_root = artifact_root
        self._coordinator = ReplayCoordinator(
            cassette=scenario.cassette,
            scenario_id=scenario.scenario_id,
            policy=replay_policy,  # type: ignore[arg-type]
        )
        self._live_transport = live_transport if mode != "replay" else None
        self._sync_live_transport = sync_live_transport if mode != "replay" else None
        self._call_count = 0
        self._request_urls: list[str] = []
        self._incomplete_artifacts: list[Path] = []
        self._replay_policy = replay_policy
        self._session = RecordSession(scenario.cassette, mode, purpose) if replay_policy == "semantic" else None
        self._closed = False
        self._diagnostic_error: OSError | None = None
        self.observe_response: Callable[[ModelCallIdentity, tuple[StreamFrame, ...]], None] | None = None

    @property
    def call_count(self) -> int:
        return self._call_count

    @property
    def request_urls(self) -> tuple[str, ...]:
        return tuple(self._request_urls)

    @property
    def hit_counts(self) -> dict[int, int]:
        return self._coordinator.hit_counts()

    @property
    def incomplete_artifacts(self) -> tuple[Path, ...]:
        return tuple(self._incomplete_artifacts)

    async def handle_async_request(
        self, request: httpx.Request, *, live_transport: httpx.AsyncBaseTransport | None = None,
    ) -> httpx.Response:
        attempt = self._start(request)
        if self._mode == "replay":
            if self._replay_policy == "call_identity":
                await observe_phase(current_model_call_identity().model_call_id, "model.request_received",
                                    details={"requestBytes": len(request.content)})
            response, model_call_id = self._replay_response(request, attempt)
            if model_call_id is not None:
                await observe_phase(model_call_id, "model.response_ready")
            return response
        live = live_transport if live_transport is not None else self._live_transport
        if live is None:
            raise ModelStreamError("缺少已授权的异步模型路由")
        try:
            upstream = await live.handle_async_request(request)
        except BaseException:
            if attempt:
                attempt.receipt["status"] = "upstream_failure"
            raise
        return self._record_response(request, upstream, attempt)

    def handle_request(
        self, request: httpx.Request, *, live_transport: httpx.BaseTransport | None = None,
    ) -> httpx.Response:
        attempt = self._start(request)
        if self._mode == "replay":
            if self._replay_policy == "call_identity":
                observe_phase_sync(current_model_call_identity().model_call_id, "model.request_received",
                                   details={"requestBytes": len(request.content)})
            response, model_call_id = self._replay_response(request, attempt)
            if model_call_id is not None:
                observe_phase_sync(model_call_id, "model.response_ready")
            return response
        live = live_transport if live_transport is not None else self._sync_live_transport
        if live is None:
            raise ModelStreamError("缺少已授权的同步模型路由")
        try:
            upstream = live.handle_request(request)
        except BaseException:
            if attempt:
                attempt.receipt["status"] = "upstream_failure"
            raise
        return self._record_response(request, upstream, attempt)

    def _start(self, request: httpx.Request) -> Attempt | None:
        if self._closed:
            raise ModelStreamError("模型路由已关闭")
        attempt = self._session.start(request) if self._session else None
        self._call_count += 1
        self._request_urls.append(redact_url_for_asset(str(request.url)))
        return attempt

    def _replay_response(self, request: httpx.Request, attempt: Attempt | None) -> tuple[httpx.Response, str | None]:
        interaction = self._coordinator.select(request, attempt.request if attempt else None)
        if attempt:
            if self.observe_response:
                self.observe_response(attempt.request.identity, interaction.response.frames)
            attempt.receipt.update(status="replaying", interaction=interaction.index,
                                   historical_usage=reported_usage(interaction.response.frames))
        model_call_id = None
        if self._replay_policy == "call_identity" or (
            self._replay_policy == "request_reusable" and environ.get("BACKYARD_TEST_MODEL_STREAM_RECEIVER") == "1"
        ):
            identity = current_model_call_identity()
            model_call_id = identity.model_call_id
            _write_json_atomically(self._artifact_root / f"{model_call_id}.json", {
                "identity": identity.to_dict(), "interaction_index": interaction.index,
                "scenario_id": self._scenario.scenario_id,
                "request": diagnostic_request(request, _request_body(request)),
            })
        codec = get_protocol_codec(interaction.protocol)
        codec.require_runtime()
        return httpx.Response(
            status_code=interaction.response.status,
            headers=interaction.response.headers,
            stream=_ReplayByteStream(interaction.response.frames, codec, model_call_id, attempt),
            request=request,
        ), model_call_id

    def _record_response(self, request: httpx.Request, upstream: httpx.Response, attempt: Attempt | None) -> httpx.Response:
        if self._codec is None:
            raise RuntimeError("record transport 缺少单一 protocol codec")
        recorder = _SSEFrameRecorder(self._codec)
        asset_id = str(self._scenario.cassette.metadata["asset_id"])

        def complete() -> None:
            if attempt:
                attempt.receipt.update(http_status=upstream.status_code, usage=reported_usage(tuple(recorder.frames)))
                if self._mode == "off":
                    if self.observe_response:
                        self.observe_response(attempt.request.identity, tuple(recorder.frames))
                    attempt.receipt["status"] = "complete" if upstream.is_success else "upstream_failure"
                    return
            cassette = _recorded_cassette(
                request=request,
                response=upstream,
                frames=tuple(recorder.frames),
                asset_id=asset_id,
                protocol=self._codec.protocol_id,
                attempt=attempt,
            )
            if attempt and self.observe_response:
                self.observe_response(attempt.request.identity, tuple(recorder.frames))
            output_path = self._artifact_root / f"{asset_id}-{time.time_ns()}.json"
            digest = _write_json_atomically(output_path, cassette.raw)
            if attempt:
                attempt.receipt.update(status="complete", asset=output_path.name, asset_sha256=digest)

        def incomplete(reason: str) -> None:
            if attempt:
                attempt.receipt.update(status="recording_failed", reason=reason)
                return
            output_path = self._artifact_root / f"{asset_id}-{time.time_ns()}.incomplete.json"
            diagnostic: dict[str, object] = {
                "schema_version": 1,
                "kind": "model_stream_incomplete",
                "scenario_id": self._scenario.scenario_id,
                "asset_id": asset_id,
                "reason": reason,
                "frame_count": len(recorder.frames),
                "saw_done": recorder.saw_done,
            }
            self._incomplete_artifacts.append(output_path)
            try:
                _write_json_atomically(output_path, diagnostic)
            except OSError as error:
                self._diagnostic_error = error

        stream = _RecordingByteStream(
            upstream.stream,
            recorder,
            complete,
            incomplete,
        )
        return httpx.Response(
            status_code=upstream.status_code,
            headers=upstream.headers,
            stream=stream,
            request=request,
            extensions=upstream.extensions,
        )

    async def aclose(self) -> None:
        try:
            if self._live_transport is not None:
                await self._live_transport.aclose()
                self._live_transport = None
        finally:
            self.close()

    def close(self) -> None:
        if self._sync_live_transport is not None:
            self._sync_live_transport.close()
            self._sync_live_transport = None
        if self._closed:
            return
        if self._diagnostic_error:
            raise ModelStreamError("模型录制诊断写入失败") from self._diagnostic_error
        if self._session:
            remaining = len(self._scenario.cassette.interactions) - len(self.hit_counts) if self._mode == "replay" else 0
            receipt = self._session.receipt(remaining)
            _write_json_atomically(self._artifact_root / "receipt.json", receipt)
        self._closed = True
