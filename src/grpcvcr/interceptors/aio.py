"""Async gRPC interceptors for recording and playback."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from functools import cached_property
from typing import TYPE_CHECKING, Any

import grpc
from grpc import aio

from grpcvcr.errors import RecordingDisabledError
from grpcvcr.interceptors._base import RecordingInterceptorBase, normalize_method
from grpcvcr.record_modes import RecordMode
from grpcvcr.serialization import (
    Interaction,
    InteractionRequest,
    InteractionResponse,
    StreamingInteractionResponse,
)

if TYPE_CHECKING:
    from grpcvcr.cassette import Cassette


class _AsyncFakeUnaryCall(aio.UnaryUnaryCall):  # type: ignore[misc]
    """Async fake call for unary response playback.

    Implements the gRPC async UnaryUnaryCall interface to return pre-recorded responses
    without making actual network calls.
    """

    def __init__(
        self,
        result: Any,
        code: grpc.StatusCode,
        details: str | None,
        trailing_metadata: tuple[tuple[str, str], ...],
    ) -> None:
        self._result = result
        self._code = code
        self._details = details
        self._trailing_metadata = trailing_metadata

    def __await__(self) -> Any:
        async def _get_result() -> Any:
            if self._code != grpc.StatusCode.OK:
                raise aio.AioRpcError(
                    self._code,
                    (),
                    self._trailing_metadata,
                    self._details,
                )
            return self._result

        return _get_result().__await__()

    async def code(self) -> grpc.StatusCode:
        return self._code

    async def details(self) -> str | None:
        return self._details

    async def trailing_metadata(self) -> tuple[tuple[str, str], ...]:
        return self._trailing_metadata

    async def initial_metadata(self) -> tuple[tuple[str, str], ...]:
        return ()

    def cancelled(self) -> bool:
        return False

    def done(self) -> bool:
        return True

    def add_done_callback(self, callback: Callable[..., Any]) -> None:
        callback(self)

    def cancel(self) -> bool:
        return False

    def time_remaining(self) -> float | None:
        return None

    async def wait_for_connection(self) -> None:
        pass


class _AsyncFakeStreamingCall(aio.Call):  # type: ignore[misc]
    """Async fake call for streaming response playback.

    Implements the gRPC async Call interface to iterate over pre-recorded
    streaming responses without making actual network calls.
    """

    def __init__(
        self,
        messages: list[Any],
        code: grpc.StatusCode,
        details: str | None,
        trailing_metadata: tuple[tuple[str, str], ...],
    ) -> None:
        self._messages = messages
        self._code = code
        self._details = details
        self._trailing_metadata = trailing_metadata

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[Any]:
        for msg in self._messages:
            yield msg
        if self._code != grpc.StatusCode.OK:
            raise aio.AioRpcError(
                self._code,
                (),
                self._trailing_metadata,
                self._details,
            )

    async def code(self) -> grpc.StatusCode:
        return self._code

    async def details(self) -> str | None:
        return self._details

    async def trailing_metadata(self) -> tuple[tuple[str, str], ...]:
        return self._trailing_metadata

    async def initial_metadata(self) -> tuple[tuple[str, str], ...]:
        return ()

    def cancelled(self) -> bool:
        return False

    def done(self) -> bool:
        return True

    def add_done_callback(self, callback: Callable[..., Any]) -> None:
        callback(self)

    def cancel(self) -> bool:
        return False

    def time_remaining(self) -> float | None:
        return None

    async def wait_for_connection(self) -> None:
        pass


class _AsyncPlaybackStreamingCall(_AsyncFakeStreamingCall, aio.UnaryStreamCall, aio.StreamStreamCall):  # type: ignore[misc]
    """Return a gRPC call for either response-streaming RPC during playback.

    gRPC delegates status and cancellation to the call returned by an interceptor.
    An iterator alone needs a call from the continuation, which playback never invokes.
    """

    @cached_property
    def _iterator(self) -> AsyncIterator[Any]:
        return self._iterate()

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iterator

    async def read(self) -> Any:
        return await anext(self._iterator, aio.EOF)

    async def write(self, request: Any) -> None:
        raise asyncio.InvalidStateError("RPC already finished.")

    async def done_writing(self) -> None:
        pass


class AsyncRecordingUnaryUnaryInterceptor(RecordingInterceptorBase, aio.UnaryUnaryClientInterceptor):  # type: ignore[misc]
    """Async interceptor for unary-unary RPCs (single request, single response)."""

    async def intercept_unary_unary(
        self,
        continuation: Callable[..., Any],
        client_call_details: aio.ClientCallDetails,
        request: Any,
    ) -> aio.Call:
        method = normalize_method(client_call_details.method)
        request_bytes = request.SerializeToString()
        metadata = client_call_details.metadata

        req = InteractionRequest.from_grpc(method, request_bytes, metadata, self.target)

        if self.cassette.record_mode != RecordMode.ALL:
            interaction = self.cassette.find_interaction(req)
            if interaction is not None:
                response = interaction.response
                assert isinstance(response, InteractionResponse)

                response_class = response.get_response_class()
                deserializer = response_class.FromString if response_class else type(request).FromString
                result = deserializer(response.get_body_bytes())

                return _AsyncFakeUnaryCall(
                    result=result,
                    code=grpc.StatusCode[response.code],
                    details=response.details,
                    trailing_metadata=tuple((k, v) for k, vs in response.trailing_metadata.items() for v in vs),
                )

        if not self.cassette.can_record:
            raise RecordingDisabledError(method)

        call = await continuation(client_call_details, request)

        try:
            result = await call
            response_bytes = result.SerializeToString()
            response_type = type(result)
            code = "OK"
            details = None
        except aio.AioRpcError as e:
            response_bytes = b""
            response_type = None
            code = e.code().name
            details = e.details()

        try:
            trailing = await call.trailing_metadata()
        except Exception:
            trailing = ()

        recorded = Interaction(
            request=req,
            response=InteractionResponse.from_grpc(
                body=response_bytes,
                code=code,
                details=details,
                trailing_metadata=trailing,
                response_type=response_type,
            ),
            rpc_type="unary",
        )
        self.cassette.record_interaction(recorded)

        return call


class AsyncRecordingUnaryStreamInterceptor(RecordingInterceptorBase, aio.UnaryStreamClientInterceptor):  # type: ignore[misc]
    """Async interceptor for server-streaming RPCs (single request, streaming response)."""

    async def intercept_unary_stream(
        self,
        continuation: Callable[..., Any],
        client_call_details: aio.ClientCallDetails,
        request: Any,
    ) -> aio.Call:
        method = normalize_method(client_call_details.method)
        request_bytes = request.SerializeToString()
        metadata = client_call_details.metadata

        req = InteractionRequest.from_grpc(method, request_bytes, metadata, self.target)

        if self.cassette.record_mode != RecordMode.ALL:
            interaction = self.cassette.find_interaction(req)
            if interaction is not None:
                response = interaction.response
                assert isinstance(response, StreamingInteractionResponse)

                response_class = response.get_response_class()
                deserializer = response_class.FromString if response_class else type(request).FromString
                messages = [deserializer(m) for m in response.get_messages_bytes()]

                return _AsyncPlaybackStreamingCall(
                    messages=messages,
                    code=grpc.StatusCode[response.code],
                    details=response.details,
                    trailing_metadata=tuple((k, v) for k, vs in response.trailing_metadata.items() for v in vs),
                )

        if not self.cassette.can_record:
            raise RecordingDisabledError(method)

        call = await continuation(client_call_details, request)

        messages_bytes: list[bytes] = []
        response_type: type | None = None
        code = "OK"
        details = None

        try:
            # coverage does not record the exit arc of an `async for` that finishes
            # inside a `try`, so its normal-completion branch reads as unvisited.
            async for msg in call:  # pragma: no branch
                messages_bytes.append(msg.SerializeToString())
                if response_type is None:
                    response_type = type(msg)
        except aio.AioRpcError as e:
            code = e.code().name
            details = e.details()

        try:
            trailing = await call.trailing_metadata()
        except Exception:
            trailing = ()

        recorded = Interaction(
            request=req,
            response=StreamingInteractionResponse.from_grpc(
                messages=messages_bytes,
                code=code,
                details=details,
                trailing_metadata=trailing,
                response_type=response_type,
            ),
            rpc_type="server_streaming",
        )
        self.cassette.record_interaction(recorded)

        response = recorded.response
        assert isinstance(response, StreamingInteractionResponse)
        response_class = response.get_response_class()
        deserializer = response_class.FromString if response_class else type(request).FromString

        return _AsyncFakeStreamingCall(
            messages=[deserializer(m) for m in response.get_messages_bytes()],
            code=grpc.StatusCode[response.code],
            details=response.details,
            trailing_metadata=trailing,
        )


class AsyncRecordingStreamUnaryInterceptor(RecordingInterceptorBase, aio.StreamUnaryClientInterceptor):  # type: ignore[misc]
    """Async interceptor for client-streaming RPCs (streaming request, single response)."""

    async def intercept_stream_unary(
        self,
        continuation: Callable[..., Any],
        client_call_details: aio.ClientCallDetails,
        request_iterator: Any,
    ) -> aio.Call:
        method = normalize_method(client_call_details.method)
        metadata = client_call_details.metadata

        requests = [r async for r in request_iterator]
        combined_request = b"".join(r.SerializeToString() for r in requests)

        req = InteractionRequest.from_grpc(method, combined_request, metadata, self.target)

        if self.cassette.record_mode != RecordMode.ALL:
            interaction = self.cassette.find_interaction(req)
            if interaction is not None:
                response = interaction.response
                assert isinstance(response, InteractionResponse)

                response_class = response.get_response_class()
                if response_class:
                    result = response_class.FromString(response.get_body_bytes())
                elif requests:
                    result = type(requests[0]).FromString(response.get_body_bytes())
                else:
                    result = response.get_body_bytes()

                return _AsyncFakeUnaryCall(
                    result=result,
                    code=grpc.StatusCode[response.code],
                    details=response.details,
                    trailing_metadata=tuple((k, v) for k, vs in response.trailing_metadata.items() for v in vs),
                )

        if not self.cassette.can_record:
            raise RecordingDisabledError(method)

        async def replay_requests() -> AsyncIterator[Any]:
            for r in requests:
                yield r

        call = await continuation(client_call_details, replay_requests())

        try:
            result = await call
            response_bytes = result.SerializeToString()
            response_type = type(result)
            code = "OK"
            details = None
        except aio.AioRpcError as e:
            response_bytes = b""
            response_type = None
            code = e.code().name
            details = e.details()

        try:
            trailing = await call.trailing_metadata()
        except Exception:
            trailing = ()

        recorded = Interaction(
            request=req,
            response=InteractionResponse.from_grpc(
                body=response_bytes,
                code=code,
                details=details,
                trailing_metadata=trailing,
                response_type=response_type,
            ),
            rpc_type="client_streaming",
        )
        self.cassette.record_interaction(recorded)

        return call


class AsyncRecordingStreamStreamInterceptor(RecordingInterceptorBase, aio.StreamStreamClientInterceptor):  # type: ignore[misc]
    """Async interceptor for bidirectional streaming RPCs."""

    async def intercept_stream_stream(
        self,
        continuation: Callable[..., Any],
        client_call_details: aio.ClientCallDetails,
        request_iterator: Any,
    ) -> aio.Call:
        method = normalize_method(client_call_details.method)
        metadata = client_call_details.metadata

        requests = [r async for r in request_iterator]
        combined_request = b"".join(r.SerializeToString() for r in requests)

        req = InteractionRequest.from_grpc(method, combined_request, metadata, self.target)

        if self.cassette.record_mode != RecordMode.ALL:
            interaction = self.cassette.find_interaction(req)
            if interaction is not None:
                response = interaction.response
                assert isinstance(response, StreamingInteractionResponse)

                response_class = response.get_response_class()
                if response_class:
                    messages = [response_class.FromString(m) for m in response.get_messages_bytes()]
                elif requests:
                    messages = [type(requests[0]).FromString(m) for m in response.get_messages_bytes()]
                else:
                    messages = response.get_messages_bytes()

                return _AsyncPlaybackStreamingCall(
                    messages=messages,
                    code=grpc.StatusCode[response.code],
                    details=response.details,
                    trailing_metadata=tuple((k, v) for k, vs in response.trailing_metadata.items() for v in vs),
                )

        if not self.cassette.can_record:
            raise RecordingDisabledError(method)

        async def replay_requests() -> AsyncIterator[Any]:
            for r in requests:
                yield r

        call = await continuation(client_call_details, replay_requests())

        messages_bytes: list[bytes] = []
        response_type: type | None = None
        code = "OK"
        details = None

        try:
            # coverage does not record the exit arc of an `async for` that finishes
            # inside a `try`, so its normal-completion branch reads as unvisited.
            async for msg in call:  # pragma: no branch
                messages_bytes.append(msg.SerializeToString())
                if response_type is None:
                    response_type = type(msg)
        except aio.AioRpcError as e:
            code = e.code().name
            details = e.details()

        try:
            trailing = await call.trailing_metadata()
        except Exception:
            trailing = ()

        recorded = Interaction(
            request=req,
            response=StreamingInteractionResponse.from_grpc(
                messages=messages_bytes,
                code=code,
                details=details,
                trailing_metadata=trailing,
                response_type=response_type,
            ),
            rpc_type="bidi_streaming",
        )
        self.cassette.record_interaction(recorded)

        response = recorded.response
        assert isinstance(response, StreamingInteractionResponse)
        response_class = response.get_response_class()
        if response_class:
            deserializer = response_class.FromString
        elif requests:
            deserializer = type(requests[0]).FromString
        else:
            deserializer = lambda x: x  # noqa: E731

        return _AsyncFakeStreamingCall(
            messages=[deserializer(m) for m in response.get_messages_bytes()],
            code=grpc.StatusCode[response.code],
            details=response.details,
            trailing_metadata=trailing,
        )


def create_async_interceptors(cassette: Cassette, target: str | None = None) -> list[aio.ClientInterceptor]:
    """Create all async interceptors for a cassette.

    Args:
        cassette: The cassette to use for recording/playback.
        target: The gRPC server address the channel is connected to.

    Returns:
        List of async interceptors covering all RPC types.
    """
    return [
        AsyncRecordingUnaryUnaryInterceptor(cassette, target),
        AsyncRecordingUnaryStreamInterceptor(cassette, target),
        AsyncRecordingStreamUnaryInterceptor(cassette, target),
        AsyncRecordingStreamStreamInterceptor(cassette, target),
    ]
