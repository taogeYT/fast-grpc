from __future__ import annotations

import asyncio
import logging
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from typing import Any

import grpc
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.message import Message
from pydantic import ValidationError

from fast_grpc.context import ServiceContext
from fast_grpc.exceptions import ExceptionHandler, GRPCError, ResponseValidationError

DEFAULT_REDACT_FIELDS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "authorization",
        "credential",
        "private_key",
    }
)

_REDACTED_VALUE = "***REDACTED***"


class _EmptyAsyncIterator:
    def __aiter__(self) -> AsyncIterator[Any]:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        return None


def _empty_async_iter() -> AsyncIterator[Any]:
    return _EmptyAsyncIterator()


async def _close_stream(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        await aclose()


def _is_map_field(field: FieldDescriptor) -> bool:
    return bool(
        field.label == FieldDescriptor.LABEL_REPEATED
        and field.type == FieldDescriptor.TYPE_MESSAGE
        and field.message_type is not None
        and field.message_type.GetOptions().map_entry
    )


def _redact_value(
    field: FieldDescriptor,
    value: Any,
    redact_set: frozenset[str],
) -> Any:
    if field.type == FieldDescriptor.TYPE_MESSAGE:
        return _redact_proto_message(value, redact_set)
    if field.type == FieldDescriptor.TYPE_BYTES:
        return f"<bytes len={len(value)}>"
    if field.type == FieldDescriptor.TYPE_ENUM and field.enum_type is not None:
        enum_val = field.enum_type.values_by_number.get(value)
        return enum_val.name if enum_val is not None else value
    return value


def _redact_proto_message(
    message: Message,
    redact_set: frozenset[str],
) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for field, value in message.ListFields():
        if field.name.lower() in redact_set:
            redacted[field.name] = _REDACTED_VALUE
            continue

        if _is_map_field(field):
            val_field = field.message_type.fields_by_name["value"]
            map_out: dict[Any, Any] = {}
            for k, v in value.items():
                if isinstance(k, str) and k.lower() in redact_set:
                    map_out[k] = _REDACTED_VALUE
                else:
                    map_out[k] = _redact_value(val_field, v, redact_set)
            redacted[field.name] = map_out
        elif field.label == FieldDescriptor.LABEL_REPEATED:
            redacted[field.name] = [
                _redact_value(field, item, redact_set) for item in value
            ]
        else:
            redacted[field.name] = _redact_value(field, value, redact_set)
    return redacted


def format_redacted_message(
    message_or_iter: Any,
    redact_fields: Collection[str] = DEFAULT_REDACT_FIELDS,
    max_length: int = 1024,
) -> str:
    """Format a protobuf Message with sensitive fields redacted and length capped."""
    if not isinstance(message_or_iter, Message):
        return "<StreamingRequest>"

    redact_set = frozenset(field.lower() for field in redact_fields)
    formatted = repr(_redact_proto_message(message_or_iter, redact_set))
    if max_length >= 0 and len(formatted) > max_length:
        if max_length <= 3:
            return formatted[:max_length]
        return formatted[: max_length - 3] + "..."
    return formatted


class BaseMiddleware:
    """Base class for unified FastGRPC middlewares supporting unary and streaming RPCs."""

    async def __call__(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await self.dispatch(call_next, request, context)

    async def dispatch(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        if context.is_server_streaming:
            return await self.dispatch_stream(call_next, request, context)
        return await self.dispatch_unary(call_next, request, context)

    async def dispatch_unary(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await call_next(request, context)

    async def dispatch_stream(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await call_next(request, context)


class ExceptionMiddleware(BaseMiddleware):
    """Maps application, validation, and downstream gRPC errors to gRPC statuses."""

    def __init__(
        self,
        handler_scopes: Sequence[Mapping[type[Exception], ExceptionHandler]] = (),
        *,
        exception_handlers: Mapping[type[Exception], ExceptionHandler] | None = None,
        debug: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        scopes = list(handler_scopes)
        if exception_handlers:
            scopes.append(exception_handlers)
        self._handler_scopes: tuple[
            Mapping[type[Exception], ExceptionHandler], ...
        ] = tuple(scopes)
        self._debug = debug
        self._logger = logger or logging.getLogger("fast_grpc.error")

    def _find_handler(self, exc: Exception) -> ExceptionHandler | None:
        for scope in self._handler_scopes:
            if not scope:
                continue
            for cls in type(exc).__mro__:
                if cls in (BaseException, object):
                    break
                handler = scope.get(cls)
                if handler is not None:
                    return handler
        return None

    async def _abort_from_grpc_error(
        self, exc: GRPCError, context: ServiceContext
    ) -> None:
        if exc.trailing_metadata:
            context.set_trailing_metadata(exc.trailing_metadata)
        await context.abort(exc.code, exc.details)

    async def _handle_exception(self, exc: Exception, context: ServiceContext) -> None:
        handler = self._find_handler(exc)
        if handler is not None:
            result = await handler(exc, context)
            if isinstance(result, GRPCError):
                await self._abort_from_grpc_error(result, context)
                return
            if context.status_code == grpc.StatusCode.OK:
                await context.abort(grpc.StatusCode.INTERNAL, "Internal server error")
            return

        if isinstance(exc, GRPCError):
            if exc.code == grpc.StatusCode.INTERNAL:
                self._logger.error(
                    "GRPCError(INTERNAL) in %s: %s",
                    context.full_method_name,
                    exc.details,
                )
            await self._abort_from_grpc_error(exc, context)
            return

        if isinstance(exc, ResponseValidationError):
            self._logger.exception(
                "Response validation failed in %s", context.full_method_name
            )
            details = (
                str(exc.validation_error) if self._debug else "Internal server error"
            )
            await context.abort(grpc.StatusCode.INTERNAL, details)
            return

        if isinstance(exc, ValidationError):
            summary = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                if err["loc"]
                else err["msg"]
                for err in exc.errors()
            )
            self._logger.debug(
                "Request validation failed in %s: %s",
                context.full_method_name,
                summary,
            )
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, summary)
            return

        if isinstance(exc, grpc.RpcError):
            raw_code = exc.code() if callable(getattr(exc, "code", None)) else None
            code = (
                raw_code
                if isinstance(raw_code, grpc.StatusCode)
                and raw_code != grpc.StatusCode.OK
                else grpc.StatusCode.INTERNAL
            )
            raw_details_fn = getattr(exc, "details", None)
            raw_details = raw_details_fn() if callable(raw_details_fn) else None
            details = raw_details if isinstance(raw_details, str) else str(exc)
            if code == grpc.StatusCode.INTERNAL and not self._debug:
                self._logger.exception(
                    "Downstream gRPC INTERNAL error in %s", context.full_method_name
                )
                details = "Internal server error"
            await context.abort(code, details)
            return

        self._logger.exception("Unhandled exception in %s", context.full_method_name)
        details = str(exc) if self._debug else "Internal server error"
        await context.abort(grpc.StatusCode.INTERNAL, details)

    async def dispatch_unary(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        try:
            return await call_next(request, context)
        except Exception as exc:
            await self._handle_exception(exc, context)
            return None

    async def dispatch_stream(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        try:
            stream = await call_next(request, context)
        except Exception as exc:
            await self._handle_exception(exc, context)
            return _empty_async_iter()

        async def _guarded() -> AsyncIterator[Any]:
            try:
                async for item in stream:
                    yield item
            except Exception as exc:
                await self._handle_exception(exc, context)
            finally:
                await _close_stream(stream)

        return _guarded()


class AccessLogMiddleware(BaseMiddleware):
    """Logs gRPC request metadata (and optionally redacted payloads) via stdlib logging."""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        level: int = logging.INFO,
        log_payload: bool = False,
        redact_fields: Collection[str] = DEFAULT_REDACT_FIELDS,
        max_payload_length: int = 1024,
    ) -> None:
        self._logger = logger or logging.getLogger("fast_grpc.access")
        self._level = level
        self._log_payload = log_payload
        self._redact_fields = frozenset(field.lower() for field in redact_fields)
        self._max_payload_length = max_payload_length

    @staticmethod
    def _rpc_mode(context: ServiceContext) -> str:
        req_stream = "stream" if context.is_client_streaming else "unary"
        resp_stream = "stream" if context.is_server_streaming else "unary"
        return f"{req_stream}_{resp_stream}"

    @staticmethod
    def _safe_peer(context: ServiceContext) -> str:
        try:
            return context.peer() or "-"
        except Exception:
            return "-"

    def _emit_log(
        self,
        context: ServiceContext,
        *,
        items_sent: int | None,
        payload: str | None,
    ) -> None:
        mode = self._rpc_mode(context)
        status = context.status_code.name
        duration_ms = context.elapsed_time
        peer = self._safe_peer(context)

        extra: dict[str, Any] = {
            "grpc_method": context.full_method_name,
            "grpc_mode": mode,
            "grpc_status": status,
            "grpc_duration_ms": duration_ms,
            "grpc_peer": peer,
        }

        parts = [
            f"{context.full_method_name} [{mode}]",
            f"status={status}",
            f"duration_ms={duration_ms}",
        ]
        if items_sent is not None:
            parts.append(f"items_sent={items_sent}")
            extra["grpc_items_sent"] = items_sent
        parts.append(f"peer={peer}")
        if payload is not None:
            parts.append(f"request={payload}")
            extra["grpc_request"] = payload

        self._logger.log(self._level, " ".join(parts), extra=extra)

    def _format_payload_if_enabled(self, request: Any) -> str | None:
        if not self._log_payload:
            return None
        return format_redacted_message(
            request, self._redact_fields, self._max_payload_length
        )

    async def dispatch_unary(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        payload_str = self._format_payload_if_enabled(request)
        try:
            return await call_next(request, context)
        except asyncio.CancelledError:
            if context.status_code == grpc.StatusCode.OK:
                context._record_status(grpc.StatusCode.CANCELLED, "Client cancelled")
            raise
        finally:
            self._emit_log(context, items_sent=None, payload=payload_str)

    async def dispatch_stream(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        payload_str = self._format_payload_if_enabled(request)
        try:
            stream = await call_next(request, context)
        except asyncio.CancelledError:
            if context.status_code == grpc.StatusCode.OK:
                context._record_status(grpc.StatusCode.CANCELLED, "Client cancelled")
            self._emit_log(context, items_sent=0, payload=payload_str)
            raise
        except BaseException:
            self._emit_log(context, items_sent=0, payload=payload_str)
            raise

        async def _logged() -> AsyncIterator[Any]:
            items_sent = 0
            try:
                async for item in stream:
                    items_sent += 1
                    yield item
            except asyncio.CancelledError:
                if context.status_code == grpc.StatusCode.OK:
                    context._record_status(
                        grpc.StatusCode.CANCELLED, "Client cancelled"
                    )
                raise
            finally:
                await _close_stream(stream)
                self._emit_log(context, items_sent=items_sent, payload=payload_str)

        return _logged()
