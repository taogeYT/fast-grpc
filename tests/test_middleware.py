import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, Mock

import grpc
import pytest
from google.protobuf import descriptor_pool, message_factory, wrappers_pb2
from pydantic import BaseModel, Field, ValidationError

from fast_grpc.context import ServiceContext
from fast_grpc.descriptor import register_file_schema
from fast_grpc.exceptions import GRPCError, ResponseValidationError
from fast_grpc.middleware import (
    DEFAULT_REDACT_FIELDS,
    AccessLogMiddleware,
    BaseMiddleware,
    ExceptionMiddleware,
    format_redacted_message,
)
from fast_grpc.schema import SchemaBuilder


def _make_context(
    *,
    is_server_streaming: bool = False,
    is_client_streaming: bool = False,
    abort_raises: bool = False,
    method_name: str = "DoWork",
    service_full_name: str = "pkg.Demo",
) -> tuple[ServiceContext, Mock]:
    grpc_ctx = Mock(spec=grpc.aio.ServicerContext)
    grpc_ctx.invocation_metadata.return_value = []
    grpc_ctx.time_remaining.return_value = 30.0
    grpc_ctx.peer.return_value = "ipv4:127.0.0.1:50000"
    if abort_raises:

        class FakeAbortError(BaseException):
            pass

        grpc_ctx.abort = AsyncMock(side_effect=FakeAbortError())
    else:
        grpc_ctx.abort = AsyncMock()

    md = Mock()
    md.input_type = wrappers_pb2.StringValue.DESCRIPTOR
    md.output_type = wrappers_pb2.StringValue.DESCRIPTOR
    md.name = method_name
    md.containing_service = Mock(full_name=service_full_name)

    method = Mock()
    method.name = method_name
    method.is_response_iterable = is_server_streaming
    method.is_request_iterable = is_client_streaming

    return ServiceContext(grpc_ctx, method, md), grpc_ctx


def _compile_pb_cls(model_cls: type[BaseModel]) -> type[Any]:
    builder = SchemaBuilder("test_mw", file_name="test_mw.proto")
    msg_schema = builder.convert_message(model_cls)
    pool = descriptor_pool.DescriptorPool()
    fd = register_file_schema(pool, builder.build())
    return message_factory.GetMessageClass(fd.message_types_by_name[msg_schema.name])


async def test_base_middleware_unified_dispatch_and_specialized_hooks():
    events: list[str] = []

    class UnifiedMW(BaseMiddleware):
        async def dispatch(self, call_next, request, context):
            events.append(f"unified:{context.is_server_streaming}")
            return await call_next(request, context)

    class SplitMW(BaseMiddleware):
        async def dispatch_unary(self, call_next, request, context):
            events.append("unary")
            return await call_next(request, context)

        async def dispatch_stream(self, call_next, request, context):
            events.append("stream")
            stream = await call_next(request, context)

            async def _wrap():
                async for item in stream:
                    yield f"wrapped:{item}"

            return _wrap()

    unary_ctx, _ = _make_context(is_server_streaming=False)
    stream_ctx, _ = _make_context(is_server_streaming=True)

    async def unary_next(req, ctx):
        return "ok"

    async def stream_next(req, ctx):
        async def _gen():
            yield "a"
            yield "b"

        return _gen()

    unified = UnifiedMW()
    split = SplitMW()

    assert await unified(unary_next, None, unary_ctx) == "ok"
    s1 = await unified(stream_next, None, stream_ctx)
    assert [x async for x in s1] == ["a", "b"]

    assert await split(unary_next, None, unary_ctx) == "ok"
    s2 = await split(stream_next, None, stream_ctx)
    assert [x async for x in s2] == ["wrapped:a", "wrapped:b"]
    assert events == ["unified:False", "unified:True", "unary", "stream"]


async def test_exception_middleware_grpc_error_and_trailing_metadata(caplog):
    ctx, grpc_ctx = _make_context()
    mw = ExceptionMiddleware()

    async def raise_not_found(req, c):
        raise GRPCError(
            grpc.StatusCode.NOT_FOUND,
            "gone",
            trailing_metadata=[("k", "v")],
        )

    with caplog.at_level(logging.ERROR, logger="fast_grpc.error"):
        await mw(raise_not_found, None, ctx)
    assert caplog.records == []
    grpc_ctx.set_trailing_metadata.assert_called_once_with((("k", "v"),))
    grpc_ctx.abort.assert_awaited_once_with(grpc.StatusCode.NOT_FOUND, "gone")

    ctx2, grpc_ctx2 = _make_context()

    async def raise_internal(req, c):
        raise GRPCError(grpc.StatusCode.INTERNAL, "boom")

    with caplog.at_level(logging.ERROR, logger="fast_grpc.error"):
        await mw(raise_internal, None, ctx2)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.ERROR
    grpc_ctx2.abort.assert_awaited_once_with(grpc.StatusCode.INTERNAL, "boom")


async def test_exception_middleware_request_vs_response_validation_error(caplog):
    class ReqModel(BaseModel):
        age: int = Field(ge=0)

    class RespModel(BaseModel):
        reply: str

    # Request ValidationError -> INVALID_ARGUMENT, no ERROR log
    ctx1, grpc_ctx1 = _make_context()
    mw = ExceptionMiddleware(debug=False)

    async def bad_request(req, c):
        ReqModel.model_validate({"age": -5})

    with caplog.at_level(logging.ERROR, logger="fast_grpc.error"):
        await mw(bad_request, None, ctx1)
    assert caplog.records == []
    grpc_ctx1.abort.assert_awaited_once()
    code1, details1 = grpc_ctx1.abort.call_args.args
    assert code1 == grpc.StatusCode.INVALID_ARGUMENT
    assert "age" in details1

    # ResponseValidationError -> INTERNAL masked when debug=False, detailed when debug=True
    with pytest.raises(ValidationError) as exc_info:
        RespModel.model_validate({"reply": None})
    resp_err = ResponseValidationError(exc_info.value)

    ctx2, grpc_ctx2 = _make_context()

    async def bad_response(req, c):
        raise resp_err

    with caplog.at_level(logging.ERROR, logger="fast_grpc.error"):
        await mw(bad_response, None, ctx2)
    assert len(caplog.records) == 1
    grpc_ctx2.abort.assert_awaited_once_with(
        grpc.StatusCode.INTERNAL, "Internal server error"
    )

    ctx3, grpc_ctx3 = _make_context()
    mw_debug = ExceptionMiddleware(debug=True)
    await mw_debug(bad_response, None, ctx3)
    code3, details3 = grpc_ctx3.abort.call_args.args
    assert code3 == grpc.StatusCode.INTERNAL
    assert "reply" in details3


async def test_exception_middleware_downstream_rpc_error():
    class FakeRpcError(grpc.RpcError):
        def __init__(self, code: grpc.StatusCode, details: str):
            self._code = code
            self._details = details

        def code(self):
            return self._code

        def details(self):
            return self._details

    mw = ExceptionMiddleware(debug=False)

    ctx1, grpc_ctx1 = _make_context()

    async def call_not_found(req, c):
        raise FakeRpcError(grpc.StatusCode.NOT_FOUND, "upstream missing")

    await mw(call_not_found, None, ctx1)
    grpc_ctx1.abort.assert_awaited_once_with(
        grpc.StatusCode.NOT_FOUND, "upstream missing"
    )

    ctx2, grpc_ctx2 = _make_context()

    async def call_internal(req, c):
        raise FakeRpcError(grpc.StatusCode.INTERNAL, "secret sql stack")

    await mw(call_internal, None, ctx2)
    grpc_ctx2.abort.assert_awaited_once_with(
        grpc.StatusCode.INTERNAL, "Internal server error"
    )


async def test_exception_middleware_unhandled_exception_debug_toggle(caplog):
    async def raise_runtime(req, c):
        raise RuntimeError("secret_db_password")

    req = wrappers_pb2.StringValue(value="user_payload_secret")

    ctx1, grpc_ctx1 = _make_context()
    mw_prod = ExceptionMiddleware(debug=False)
    with caplog.at_level(logging.ERROR, logger="fast_grpc.error"):
        await mw_prod(raise_runtime, req, ctx1)
    grpc_ctx1.abort.assert_awaited_once_with(
        grpc.StatusCode.INTERNAL, "Internal server error"
    )
    assert len(caplog.records) == 1
    assert "user_payload_secret" not in caplog.text

    ctx2, grpc_ctx2 = _make_context()
    mw_debug = ExceptionMiddleware(debug=True)
    await mw_debug(raise_runtime, req, ctx2)
    grpc_ctx2.abort.assert_awaited_once_with(
        grpc.StatusCode.INTERNAL, "secret_db_password"
    )


async def test_exception_middleware_service_scope_beats_app_scope_across_mro():
    class BaseDomainError(Exception):
        pass

    class SubDomainError(BaseDomainError):
        pass

    async def svc_base_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.FAILED_PRECONDITION, f"svc:{exc}")

    async def app_sub_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.PERMISSION_DENIED, f"app:{exc}")

    # Service scope registers BaseDomainError, App scope registers SubDomainError:
    # Service scope MUST win!
    mw = ExceptionMiddleware(
        handler_scopes=(
            {BaseDomainError: svc_base_handler},
            {SubDomainError: app_sub_handler},
        )
    )
    ctx1, grpc_ctx1 = _make_context()

    async def raise_sub(req, c):
        raise SubDomainError("locked")

    await mw(raise_sub, None, ctx1)
    grpc_ctx1.abort.assert_awaited_once_with(
        grpc.StatusCode.FAILED_PRECONDITION, "svc:locked"
    )

    # Within a single scope, MRO matches SubDomainError before BaseDomainError
    async def single_base_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.ABORTED, "base")

    async def single_sub_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.ALREADY_EXISTS, "sub")

    mw_single = ExceptionMiddleware(
        exception_handlers={
            BaseDomainError: single_base_handler,
            SubDomainError: single_sub_handler,
        }
    )
    ctx2, grpc_ctx2 = _make_context()
    await mw_single(raise_sub, None, ctx2)
    grpc_ctx2.abort.assert_awaited_once_with(
        grpc.StatusCode.ALREADY_EXISTS, "sub"
    )


async def test_exception_middleware_custom_handler_missing_abort_safety_net():
    async def handler_returns_grpc_error(exc, ctx):
        return GRPCError(
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            "rate limit",
            trailing_metadata=[("retry-after", "5")],
        )

    async def handler_calls_abort(exc, ctx):
        await ctx.abort(grpc.StatusCode.UNAVAILABLE, "maintenance")
        return None

    async def handler_forgets_abort(exc, ctx):
        return None

    class E1(Exception):
        pass

    class E2(Exception):
        pass

    class E3(Exception):
        pass

    mw = ExceptionMiddleware(
        exception_handlers={
            E1: handler_returns_grpc_error,
            E2: handler_calls_abort,
            E3: handler_forgets_abort,
        }
    )

    ctx1, grpc_ctx1 = _make_context()
    await mw(lambda r, c: _raise(E1()), None, ctx1)
    grpc_ctx1.set_trailing_metadata.assert_called_once_with((("retry-after", "5"),))
    grpc_ctx1.abort.assert_awaited_once_with(
        grpc.StatusCode.RESOURCE_EXHAUSTED, "rate limit"
    )

    ctx2, grpc_ctx2 = _make_context()
    await mw(lambda r, c: _raise(E2()), None, ctx2)
    grpc_ctx2.abort.assert_awaited_once_with(grpc.StatusCode.UNAVAILABLE, "maintenance")

    ctx3, grpc_ctx3 = _make_context()
    await mw(lambda r, c: _raise(E3()), None, ctx3)
    grpc_ctx3.abort.assert_awaited_once_with(
        grpc.StatusCode.INTERNAL, "Internal server error"
    )


async def _raise(exc: BaseException):
    raise exc


async def test_exception_middleware_streaming_mid_stream_and_base_exception_passthrough():
    closed = False

    async def mid_stream_fail(req, ctx):
        async def _gen():
            nonlocal closed
            try:
                yield "item1"
                raise GRPCError(grpc.StatusCode.RESOURCE_EXHAUSTED, "quota")
            finally:
                closed = True

        return _gen()

    mw = ExceptionMiddleware()
    ctx, grpc_ctx = _make_context(is_server_streaming=True)
    stream = await mw(mid_stream_fail, None, ctx)
    items = [item async for item in stream]
    assert items == ["item1"]
    assert closed is True
    grpc_ctx.abort.assert_awaited_once_with(
        grpc.StatusCode.RESOURCE_EXHAUSTED, "quota"
    )

    # BaseException (AbortError / CancelledError) passes straight through untouched
    class FakeAbortError(BaseException):
        pass

    ctx_unary, grpc_ctx_abort = _make_context(is_server_streaming=False)

    async def raise_abort(req, c):
        raise FakeAbortError()

    with pytest.raises(FakeAbortError):
        await mw(raise_abort, None, ctx_unary)
    grpc_ctx_abort.abort.assert_not_awaited()

    async def raise_cancelled(req, c):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await mw(raise_cancelled, None, ctx_unary)
    grpc_ctx_abort.abort.assert_not_awaited()


async def test_access_log_default_metadata_only_hides_payload(caplog):
    class LoginReq(BaseModel):
        username: str
        password: str

    pb_cls = _compile_pb_cls(LoginReq)
    req = pb_cls(username="alice", password="top_secret_value_999")

    ctx, _ = _make_context(
        is_server_streaming=False,
        method_name="Login",
        service_full_name="auth.AuthService",
    )
    mw = AccessLogMiddleware()

    async def call_next(r, c):
        return wrappers_pb2.StringValue(value="ok")

    with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
        await mw(call_next, req, ctx)

    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert "/auth.AuthService/Login" in rec.message
    assert "[unary_unary]" in rec.message
    assert "status=OK" in rec.message
    assert "duration_ms=" in rec.message
    assert "peer=ipv4:127.0.0.1:50000" in rec.message
    assert "top_secret_value_999" not in rec.message
    assert "alice" not in rec.message
    assert rec.grpc_method == "/auth.AuthService/Login"  # type: ignore[attr-defined]
    assert rec.grpc_mode == "unary_unary"  # type: ignore[attr-defined]
    assert rec.grpc_status == "OK"  # type: ignore[attr-defined]
    assert isinstance(rec.grpc_duration_ms, int)  # type: ignore[attr-defined]
    assert rec.grpc_peer == "ipv4:127.0.0.1:50000"  # type: ignore[attr-defined]


async def test_access_log_payload_redaction_nested_map_bytes_non_mutating(caplog):
    class Credentials(BaseModel):
        password: str
        hint: str

    class PayloadReq(BaseModel):
        creds: Credentials
        headers: dict[str, str]
        blob: bytes
        note: str

    pb_cls = _compile_pb_cls(PayloadReq)
    req = pb_cls(
        creds={"password": "nested_secret_password", "hint": "pet"},
        headers={"API_KEY": "k-12345", "x-region": "us-east"},
        blob=b"\x01\x02\x03\x04",
        note="hello world",
    )

    formatted = format_redacted_message(req, DEFAULT_REDACT_FIELDS, max_length=1024)
    assert "nested_secret_password" not in formatted
    assert "k-12345" not in formatted
    assert "***REDACTED***" in formatted
    assert "<bytes len=4>" in formatted
    assert "us-east" in formatted
    assert "hello world" in formatted

    # Truncation test
    long_req = pb_cls(
        creds={"password": "pw", "hint": "a" * 100},
        headers={},
        blob=b"",
        note="b" * 100,
    )
    truncated = format_redacted_message(long_req, DEFAULT_REDACT_FIELDS, max_length=32)
    assert len(truncated) == 32
    assert truncated.endswith("...")

    # AccessLogMiddleware(log_payload=True) logs redacted message and leaves request intact
    ctx, _ = _make_context()
    mw = AccessLogMiddleware(log_payload=True)
    with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
        await mw(lambda r, c: AsyncMock(return_value="ok")(), req, ctx)

    assert len(caplog.records) == 1
    assert "***REDACTED***" in caplog.text
    assert "<bytes len=4>" in caplog.text
    assert "nested_secret_password" not in caplog.text
    assert "k-12345" not in caplog.text
    assert req.creds.password == "nested_secret_password"
    assert req.headers["API_KEY"] == "k-12345"
    assert req.blob == b"\x01\x02\x03\x04"


async def test_access_log_streaming_cancellation_and_early_abort(caplog):
    mw = AccessLogMiddleware()

    # 1. Normal stream logs once at completion with items_sent=2
    ctx1, _ = _make_context(is_server_streaming=True)

    async def ok_stream(req, c):
        async def _gen():
            yield "a"
            yield "b"

        return _gen()

    with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
        stream1 = await mw(ok_stream, None, ctx1)
        assert caplog.records == []
        items = [x async for x in stream1]
    assert items == ["a", "b"]
    assert len(caplog.records) == 1
    assert "status=OK" in caplog.records[0].message
    assert "items_sent=2" in caplog.records[0].message
    assert caplog.records[0].grpc_items_sent == 2  # type: ignore[attr-defined]

    caplog.clear()

    # 2. Mid-stream CancelledError closes underlying stream, records CANCELLED, logs items_sent=1
    ctx2, grpc_ctx2 = _make_context(is_server_streaming=True)
    stream2_closed = False

    async def cancelling_stream(req, c):
        async def _gen():
            nonlocal stream2_closed
            try:
                yield "first"
                raise asyncio.CancelledError()
            finally:
                stream2_closed = True

        return _gen()

    with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
        stream2 = await mw(cancelling_stream, None, ctx2)
        seen = []
        with pytest.raises(asyncio.CancelledError):
            async for x in stream2:
                seen.append(x)

    assert seen == ["first"]
    assert stream2_closed is True
    assert ctx2.status_code == grpc.StatusCode.CANCELLED
    grpc_ctx2.set_code.assert_not_called()
    assert len(caplog.records) == 1
    assert "status=CANCELLED" in caplog.records[0].message
    assert "items_sent=1" in caplog.records[0].message

    caplog.clear()

    # 3. Early abort before stream creation logs UNAUTHENTICATED and items_sent=0
    ctx3, _ = _make_context(is_server_streaming=True, abort_raises=True)

    async def early_abort(req, c):
        await c.abort(grpc.StatusCode.UNAUTHENTICATED, "bad token")

    with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
        with pytest.raises(BaseException):
            await mw(early_abort, None, ctx3)

    assert len(caplog.records) == 1
    assert "status=UNAUTHENTICATED" in caplog.records[0].message
    assert "items_sent=0" in caplog.records[0].message
