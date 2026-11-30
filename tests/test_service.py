import pytest
from pydantic import BaseModel
from fast_grpc.service import Service, MethodMode, BaseService
from typing import AsyncIterator


# Test models
class RequestModel(BaseModel):
    message: str


class ResponseModel(BaseModel):
    reply: str


# Test fixtures
@pytest.fixture
def service():
    return Service("TestService", "test.proto")


# Test cases
async def test_service_creation(service):
    assert isinstance(service, BaseService)
    assert service.name == "TestService"
    assert service.proto == "test.proto"
    assert service.methods == {}


async def test_unary_unary_method(service):
    @service.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    assert "TestMethod" in service.methods
    method = service.methods["TestMethod"]
    assert method.mode == MethodMode.UNARY_UNARY
    assert method.request_model == RequestModel
    assert method.response_model == ResponseModel


async def test_unary_stream_method(service):
    @service.unary_stream()
    async def test_stream(request: RequestModel) -> AsyncIterator[ResponseModel]:
        for i in range(3):
            yield ResponseModel(reply=f"Stream {i}: {request.message}")

    assert "TestStream" in service.methods
    method = service.methods["TestStream"]
    assert method.mode == MethodMode.UNARY_STREAM
    assert method.request_model == RequestModel
    assert method.response_model == ResponseModel


async def test_stream_unary_method(service):
    @service.stream_unary()
    async def test_stream_unary(requests: AsyncIterator[RequestModel]) -> ResponseModel:
        messages = []
        async for request in requests:
            messages.append(request.message)
        return ResponseModel(reply=f"Received: {', '.join(messages)}")

    assert "TestStreamUnary" in service.methods
    method = service.methods["TestStreamUnary"]
    assert method.mode == MethodMode.STREAM_UNARY
    assert method.request_model == RequestModel
    assert method.response_model == ResponseModel


async def test_stream_stream_method(service):
    @service.stream_stream()
    async def test_stream_stream(
        requests: AsyncIterator[RequestModel],
    ) -> AsyncIterator[ResponseModel]:
        async for request in requests:
            yield ResponseModel(reply=f"Echo: {request.message}")

    assert "TestStreamStream" in service.methods
    method = service.methods["TestStreamStream"]
    assert method.mode == MethodMode.STREAM_STREAM
    assert method.request_model == RequestModel
    assert method.response_model == ResponseModel


async def test_invalid_request_model_raises_value_error(service):
    class NotAModel:
        pass

    with pytest.raises(ValueError, match="request_model must be a BaseModel subclass"):

        @service.unary_unary(request_model=NotAModel)
        async def test_method(request: RequestModel) -> ResponseModel:
            return ResponseModel(reply=f"Received: {request.message}")


async def test_invalid_response_model_raises_value_error(service):
    class NotAModel:
        pass

    with pytest.raises(ValueError, match="response_model must be a BaseModel subclass"):

        @service.unary_unary(response_model=NotAModel)
        async def test_method(request: RequestModel) -> ResponseModel:
            return ResponseModel(reply=f"Received: {request.message}")


async def test_serialize_response_with_from_attributes():
    """verify serialize_response uses from_attributes=True to accept objects with attributes"""
    from unittest.mock import Mock, patch
    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
    )

    mock_context = Mock()

    class DummyPBType:
        pass

    mock_context.output_type = DummyPBType

    class ArbitraryResponse:
        reply = "hello from attribute"

    with patch("fast_grpc.service.pydantic_to_message") as mock_convert:
        method.serialize_response(ArbitraryResponse(), mock_context)
        # If we reach here without ValidationError, from_attributes=True worked
        mock_convert.assert_called_once()
        validated = mock_convert.call_args[0][0]
        assert isinstance(validated, ResponseModel)
        assert validated.reply == "hello from attribute"


async def test_method_stores_timeout():
    """BaseMethod stores the timeout parameter."""
    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
        timeout=5.0,
    )
    assert method.timeout == 5.0


async def test_method_timeout_defaults_to_none():
    """BaseMethod timeout defaults to None when not specified."""
    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
    )
    assert method.timeout is None


async def test_service_stores_timeout():
    """Service stores timeout parameter."""
    srv = Service("TestService", "test.proto", timeout=10.0)
    assert srv.timeout == 10.0


async def test_service_timeout_defaults_to_none():
    """Service timeout defaults to None."""
    srv = Service("TestService", "test.proto")
    assert srv.timeout is None


async def test_unary_timeout_aborts_when_exceeded():
    """Unary method aborts with DEADLINE_EXCEEDED when server timeout is exceeded."""
    from unittest.mock import AsyncMock, Mock, patch

    import grpc

    from fast_grpc.service import UnaryUnaryMethod

    called = False

    async def endpoint(request: RequestModel) -> ResponseModel:
        nonlocal called
        called = True
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
        timeout=5.0,
    )

    mock_context = Mock()
    mock_abort = AsyncMock()
    mock_context.abort = mock_abort
    mock_context.timeout = 5.0
    mock_context.elapsed_seconds = 5.1
    mock_context.elapsed_time = 5100
    mock_context.time_remaining.return_value = None
    mock_context.service_method = Mock()
    mock_context.service_method.name = "TestMethod"

    with patch("fast_grpc.service.message_to_pydantic") as mock_convert:
        mock_convert.return_value = RequestModel(message="hello")
        result = await method(Mock(), mock_context)

    assert called is False
    assert result is None
    mock_abort.assert_called_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 5.0s"
    )


async def test_unary_timeout_proceeds_when_not_exceeded():
    """Unary method proceeds normally when timeout is not exceeded."""
    from unittest.mock import AsyncMock, Mock, patch

    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
        timeout=5.0,
    )

    mock_context = Mock()
    mock_context.abort = AsyncMock()
    mock_context.timeout = 5.0
    mock_context.elapsed_seconds = 1.0
    mock_context.elapsed_time = 1000
    mock_context.time_remaining.return_value = None
    mock_context.service_method = Mock()
    mock_context.service_method.name = "TestMethod"

    with patch.object(method, "serialize_response", return_value=Mock()):
        with patch("fast_grpc.service.message_to_pydantic") as mock_convert:
            mock_convert.return_value = RequestModel(message="hello")
            result = await method(Mock(), mock_context)

    mock_context.abort.assert_not_called()
    assert result is not None


async def test_service_proto_validation():
    """Service raises ValueError when proto doesn't end with .proto."""
    with pytest.raises(ValueError, match="must end with '.proto'"):
        Service("Test", "not_a_valid_extension.txt")


async def test_pb2_service_full_name():
    """Pb2Service full_name uses module name and service name."""
    from fast_grpc.service import Pb2Service
    import types
    pb2_mod = types.ModuleType("test_mod_pb2")
    pb2_grpc_mod = types.ModuleType("test_mod_pb2_grpc")
    pb2_mod.__name__ = "test_mod_pb2"
    pb2_grpc_mod.__name__ = "test_mod_pb2_grpc"

    srv = Pb2Service("MyService", pb2_mod, pb2_grpc_mod)
    assert srv.name == "MyService"
    assert srv.full_name == "test_mod_pb2:MyService"


async def test_pb2_service_import_pb_modules():
    """Pb2Service returns stored modules on import_pb_modules."""
    from fast_grpc.service import Pb2Service
    import types
    pb2_mod = types.ModuleType("test_mod_pb2")
    pb2_grpc_mod = types.ModuleType("test_mod_pb2_grpc")

    srv = Pb2Service("MyService", pb2_mod, pb2_grpc_mod)
    result_pb2, result_pb2_grpc = srv.import_pb_modules()
    assert result_pb2 is pb2_mod
    assert result_pb2_grpc is pb2_grpc_mod


async def test_base_service_copy():
    """BaseService.copy creates independent copy with same name."""
    srv = Service("TestService", "test.proto")
    srv.methods["test"] = "dummy"
    copy = srv.copy()
    assert copy.name == srv.name
    assert copy.methods == {}

    # Modify copy doesn't affect original
    copy.name = "Other"
    assert srv.name == "TestService"


async def test_base_service_interface_name():
    """BaseService.interface_name is name + Servicer."""
    srv = Service("Greeter", "test.proto")
    assert srv.interface_name == "GreeterServicer"


async def test_base_service_str():
    """BaseService.__str__ returns class name + full_name."""
    srv = Service("Greeter", "test.proto")
    s = str(srv)
    assert "Service" in s
    assert "test.proto:Greeter" in s


async def test_service_copy():
    """Service.copy preserves proto."""
    srv = Service("TestService", "test.proto")
    copy = srv.copy()
    assert isinstance(copy, Service)
    assert copy.proto == srv.proto
    assert copy.name == srv.name


async def test_make_grpc_service_from_methods():
    """make_grpc_service_from_methods creates dynamic servicer class."""
    from unittest.mock import MagicMock

    from google.protobuf import wrappers_pb2

    from fast_grpc.service import UnaryUnaryMethod, make_grpc_service_from_methods

    mock_pb2 = MagicMock()
    mock_method_desc = MagicMock()
    mock_method_desc.input_type = wrappers_pb2.StringValue.DESCRIPTOR
    mock_method_desc.output_type = wrappers_pb2.StringValue.DESCRIPTOR
    mock_service_desc = MagicMock()
    mock_service_desc.methods_by_name = {"Endpoint": mock_method_desc}
    mock_pb2.DESCRIPTOR.services_by_name = {"TestSvc": mock_service_desc}

    async def endpoint(request):
        return request

    method = UnaryUnaryMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
    )

    class DummyInterface:
        pass

    servicer_class = make_grpc_service_from_methods(
        mock_pb2,
        "TestSvc",
        DummyInterface,
        {"Endpoint": method},
        [],
        resolved_timeouts={"Endpoint": 2.0},
    )

    assert hasattr(servicer_class, "Endpoint")
    assert issubclass(servicer_class, DummyInterface)


async def test_unary_stream_timeout_aborts_mid_stream():
    """Unary-Stream aborts when timeout exceeded during streaming."""
    from unittest.mock import AsyncMock, Mock, patch

    import grpc

    from fast_grpc.service import UnaryStreamMethod

    async def endpoint(request: RequestModel):
        yield ResponseModel(reply="item1")
        yield ResponseModel(reply="item2")

    method = UnaryStreamMethod(
        endpoint=endpoint,
        request_model=RequestModel,
        response_model=ResponseModel,
        timeout=1.0,
    )

    mock_context = Mock()
    mock_abort = AsyncMock()
    mock_context.abort = mock_abort
    mock_context.timeout = 1.0
    mock_context.elapsed_seconds = 0.5
    mock_context.elapsed_time = 500
    mock_context.time_remaining.return_value = None

    with patch.object(method, "serialize_response", return_value=Mock()):
        with patch("fast_grpc.service.message_to_pydantic") as mock_convert:
            mock_convert.return_value = RequestModel(message="hello")

            gen = method(Mock(), mock_context)
            # First yield succeeds (elapsed=0.5s < 1.0s)
            await gen.__anext__()
            mock_abort.assert_not_called()

            # Simulate time passing past timeout
            mock_context.elapsed_seconds = 1.5
            mock_context.elapsed_time = 1500
            items = []
            async for item in gen:
                items.append(item)
            assert items == []

    mock_abort.assert_called_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 1.0s"
    )


async def test_non_positive_timeout_raises():
    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    for bad in (0, 0.0, -1.0):
        with pytest.raises(ValueError, match="positive"):
            UnaryUnaryMethod(endpoint=endpoint, timeout=bad)
        with pytest.raises(ValueError, match="positive"):
            Service("S", "s.proto", timeout=bad)


async def test_endpoint_async_validation_and_callable_unwrapping():
    from fast_grpc.service import (
        StreamStreamMethod,
        UnaryStreamMethod,
        UnaryUnaryMethod,
    )

    def sync_endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    async def async_unary(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    async def async_stream(request: RequestModel):
        yield ResponseModel(reply="ok")

    class CallableUnary:
        async def __call__(self, request: RequestModel) -> ResponseModel:
            return ResponseModel(reply="ok")

    with pytest.raises(TypeError, match="async"):
        UnaryUnaryMethod(endpoint=sync_endpoint)
    with pytest.raises(TypeError, match="async generator"):
        UnaryStreamMethod(endpoint=async_unary)
    with pytest.raises(TypeError, match="async generator"):
        StreamStreamMethod(endpoint=sync_endpoint)

    assert UnaryUnaryMethod(endpoint=CallableUnary()).name == "CallableUnary"
    assert UnaryStreamMethod(endpoint=async_stream).name == "AsyncStream"


async def test_invalid_non_class_model_raises_value_error():
    from typing import Union

    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    with pytest.raises(ValueError, match="request_model"):
        UnaryUnaryMethod(
            endpoint=endpoint, request_model=Union[RequestModel, ResponseModel]  # type: ignore[arg-type]
        )


async def test_service_decorators_accept_timeout_and_copy_preserves_timeout():
    import types

    from fast_grpc.service import Pb2Service

    srv = Service("S", "s.proto", timeout=10.0)

    @srv.unary_unary(timeout=2.5)
    async def u1(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    @srv.unary_stream(timeout=3.5)
    async def u2(req: RequestModel):
        yield ResponseModel(reply=req.message)

    @srv.stream_unary(timeout=4.5)
    async def s1(reqs: AsyncIterator[RequestModel]) -> ResponseModel:
        return ResponseModel(reply="ok")

    @srv.stream_stream(timeout=5.5)
    async def s2(reqs: AsyncIterator[RequestModel]):
        yield ResponseModel(reply="ok")

    assert srv.methods["U1"].timeout == 2.5
    assert srv.methods["U2"].timeout == 3.5
    assert srv.methods["S1"].timeout == 4.5
    assert srv.methods["S2"].timeout == 5.5
    assert srv.copy().timeout == 10.0

    pb2_srv = Pb2Service(
        "S", types.ModuleType("m_pb2"), types.ModuleType("m_pb2_grpc"), timeout=7.0
    )
    assert pb2_srv.copy().timeout == 7.0


async def test_unary_real_slow_endpoint_cancelled_by_timeout():
    import asyncio
    from unittest.mock import AsyncMock, Mock, patch

    import grpc

    from fast_grpc.service import UnaryUnaryMethod

    completed = False

    async def slow_endpoint(request: RequestModel) -> ResponseModel:
        nonlocal completed
        await asyncio.sleep(5.0)
        completed = True
        return ResponseModel(reply="late")

    method = UnaryUnaryMethod(endpoint=slow_endpoint, timeout=0.05)
    mock_ctx = Mock(timeout=0.05, elapsed_seconds=0.0, elapsed_time=0)
    mock_ctx.time_remaining.return_value = None
    mock_ctx.abort = AsyncMock()
    mock_ctx.service_method = method

    with patch(
        "fast_grpc.service.message_to_pydantic", return_value=RequestModel(message="hi")
    ):
        result = await method(Mock(), mock_ctx)

    assert completed is False
    assert result is None
    mock_ctx.abort.assert_awaited_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 0.05s"
    )


async def test_unary_client_deadline_tighter_than_server_timeout():
    import asyncio
    from unittest.mock import AsyncMock, Mock, patch

    import grpc

    from fast_grpc.service import UnaryUnaryMethod

    async def slow_endpoint(request: RequestModel) -> ResponseModel:
        await asyncio.sleep(5.0)
        return ResponseModel(reply="late")

    method = UnaryUnaryMethod(endpoint=slow_endpoint, timeout=10.0)
    mock_ctx = Mock(timeout=10.0, elapsed_seconds=0.0, elapsed_time=0)
    mock_ctx.time_remaining.return_value = 0.05
    mock_ctx.abort = AsyncMock()
    mock_ctx.service_method = method

    with patch(
        "fast_grpc.service.message_to_pydantic", return_value=RequestModel(message="hi")
    ):
        await method(Mock(), mock_ctx)

    mock_ctx.abort.assert_awaited_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Client deadline exceeded"
    )


async def test_unary_stream_timeout_cancels_hung_generator_and_closes():
    import asyncio
    from unittest.mock import AsyncMock, Mock, patch

    import grpc

    from fast_grpc.middleware import ExceptionMiddleware
    from fast_grpc.service import UnaryStreamMethod

    cleaned_up = False

    async def hung_stream(request: RequestModel):
        nonlocal cleaned_up
        try:
            yield ResponseModel(reply="first")
            await asyncio.sleep(5.0)
            yield ResponseModel(reply="never")
        finally:
            cleaned_up = True

    method = UnaryStreamMethod(endpoint=hung_stream, timeout=0.08)
    mock_ctx = Mock(
        timeout=0.08,
        elapsed_seconds=0.0,
        elapsed_time=0,
        is_server_streaming=True,
        full_method_name="/S/HungStream",
    )
    mock_ctx.time_remaining.return_value = float("inf")
    mock_ctx.service_method = method

    class FakeAbortError(BaseException):
        pass

    async def fake_abort(code, details):
        raise FakeAbortError(code, details)

    mock_ctx.abort = AsyncMock(side_effect=fake_abort)
    mw = ExceptionMiddleware()

    async def invoke_stream(req, ctx):
        return method(req, ctx)

    with (
        patch(
            "fast_grpc.service.message_to_pydantic",
            return_value=RequestModel(message="hi"),
        ),
        patch.object(method, "serialize_response", side_effect=lambda r, c: r),
    ):
        items = []
        with pytest.raises(FakeAbortError):
            stream = await mw(invoke_stream, Mock(), mock_ctx)
            async for item in stream:
                items.append(item)

    assert len(items) == 1
    assert cleaned_up is True
    mock_ctx.abort.assert_awaited_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 0.08s"
    )


async def test_bind_to_server_stateless_reusable_and_pure_in_memory():
    from unittest.mock import Mock, patch

    srv = Service("Greeter", "greeter.proto", timeout=10.0)

    @srv.unary_unary()
    async def say_hello(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    with patch.object(
        srv,
        "import_pb_modules",
        side_effect=AssertionError("Service.bind_to_server must not import pb2"),
    ):
        server1 = Mock()
        server2 = Mock()
        bound1 = srv.bind_to_server(server1, default_timeout=30.0)
        bound2 = srv.bind_to_server(server2, default_timeout=30.0)

    assert bound1 is not None and bound2 is not None
    assert bound1.pb_full_name == "greeter.Greeter"
    assert bound1.servicer_class is None
    assert bound1.descriptor_pool is not None
    assert bound2.descriptor_pool is not None
    assert bound1.descriptor_pool is not bound2.descriptor_pool
    assert bound1.service_descriptor is not None
    assert bound1.servicer_instance is not bound2.servicer_instance
    server1.add_generic_rpc_handlers.assert_called_once()
    server2.add_generic_rpc_handlers.assert_called_once()
    assert srv.methods["SayHello"].timeout is None  # never mutated!
    assert not hasattr(srv, "grpc_servicer")


async def test_pb2_service_bind_to_server_seeds_descriptor_pool():
    import types
    from unittest.mock import MagicMock, Mock
    from google.protobuf import descriptor_pool
    from fast_grpc.descriptor import register_file_schema
    from fast_grpc.schema import SchemaBuilder
    from fast_grpc.service import Pb2Service

    class DummyServicer:
        pass

    src_srv = Service("Pb2Svc", "pb2pkg.proto")

    @src_srv.unary_unary()
    async def ping_src(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    file_schema = SchemaBuilder("pb2pkg", file_name="pb2pkg.proto").add_service(src_srv).build()
    src_fd = register_file_schema(descriptor_pool.DescriptorPool(), file_schema)

    mock_pb2 = types.ModuleType("pb2pkg_pb2")
    mock_pb2.DESCRIPTOR = src_fd  # type: ignore[attr-defined]
    mock_pb2_grpc = MagicMock()
    mock_pb2_grpc.Pb2SvcServicer = DummyServicer

    srv = Pb2Service("Pb2Svc", mock_pb2, mock_pb2_grpc)

    @srv.unary_unary()
    async def ping_src(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    pool = descriptor_pool.DescriptorPool()
    bound = srv.bind_to_server(Mock(), descriptor_pool=pool)

    assert bound is not None
    assert bound.descriptor_pool is pool
    assert bound.service_descriptor is src_fd.services_by_name["Pb2Svc"]
    assert pool.FindFileByName("pb2pkg.proto").name == "pb2pkg.proto"


async def test_serialize_response_skips_revalidation_for_matching_model():
    from unittest.mock import Mock, patch

    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(endpoint=endpoint)
    resp = ResponseModel(reply="already-valid")
    mock_ctx = Mock(output_type=type("DummyPB", (), {}))

    with (
        patch.object(
            ResponseModel,
            "model_validate",
            side_effect=AssertionError("should not revalidate"),
        ),
        patch("fast_grpc.service.pydantic_to_message", return_value="pb_msg") as mock_p2m,
    ):
        assert method.serialize_response(resp, mock_ctx) == "pb_msg"
    mock_p2m.assert_called_once_with(resp, mock_ctx.output_type)


async def test_service_middleware_and_exception_handler_registration_and_copy():
    import types

    from fast_grpc.exceptions import GRPCError
    from fast_grpc.service import Pb2Service

    srv = Service("AuthSvc", "auth.proto")

    @srv.middleware()
    async def mw1(call_next, req, ctx):
        return await call_next(req, ctx)

    async def mw2(call_next, req, ctx):
        return await call_next(req, ctx)

    srv.add_middleware(mw2)

    @srv.exception_handler(ValueError)
    async def handle_value_err(exc, ctx):
        return GRPCError(code=srv_code(), details=str(exc))

    def srv_code():
        import grpc

        return grpc.StatusCode.INVALID_ARGUMENT

    with pytest.raises(TypeError, match="Exception"):
        srv.add_exception_handler(int, handle_value_err)  # type: ignore[arg-type]

    assert srv.middlewares == [mw1, mw2]
    assert srv.exception_handlers == {ValueError: handle_value_err}

    copied = srv.copy()
    assert copied.middlewares == [mw1, mw2]
    assert copied.middlewares is not srv.middlewares
    assert copied.exception_handlers == {ValueError: handle_value_err}
    assert copied.exception_handlers is not srv.exception_handlers

    copied.middlewares.append(lambda *a: None)
    copied.exception_handlers[RuntimeError] = handle_value_err
    assert len(srv.middlewares) == 2
    assert RuntimeError not in srv.exception_handlers

    pb2_srv = Pb2Service(
        "AuthSvc", types.ModuleType("a_pb2"), types.ModuleType("a_pb2_grpc")
    )
    pb2_srv.add_middleware(mw1)
    pb2_srv.add_exception_handler(ValueError, handle_value_err)
    pb2_copy = pb2_srv.copy()
    assert pb2_copy.middlewares == [mw1]
    assert pb2_copy.middlewares is not pb2_srv.middlewares
    assert pb2_copy.exception_handlers == {ValueError: handle_value_err}
    assert pb2_copy.exception_handlers is not pb2_srv.exception_handlers


async def test_serialize_response_wraps_validation_error_in_response_validation_error():
    from unittest.mock import Mock

    from pydantic import ValidationError

    from fast_grpc.exceptions import ResponseValidationError
    from fast_grpc.service import UnaryUnaryMethod

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(endpoint=endpoint)
    mock_ctx = Mock(output_type=type("DummyPB", (), {}))

    with pytest.raises(ResponseValidationError) as exc_info:
        method.serialize_response({"reply": 123}, mock_ctx)
    assert isinstance(exc_info.value.validation_error, ValidationError)


async def test_unified_middleware_wraps_both_unary_and_streaming_via_single_list():
    from unittest.mock import MagicMock, Mock

    from google.protobuf import descriptor_pool

    from fast_grpc.descriptor import register_file_schema
    from fast_grpc.schema import SchemaBuilder
    from fast_grpc.service import bind_service_with_descriptor, make_grpc_service_from_methods

    calls: list[str] = []

    async def unified_mw(call_next, request, context):
        calls.append(f"mw:{context.service_method.name}:{context.is_server_streaming}")
        return await call_next(request, context)

    srv = Service("UnifiedSvc", "unified.proto")

    @srv.unary_unary()
    async def echo(request: RequestModel) -> ResponseModel:
        calls.append("endpoint:echo")
        return ResponseModel(reply=request.message)

    @srv.unary_stream()
    async def watch(request: RequestModel) -> AsyncIterator[ResponseModel]:
        calls.append("endpoint:watch")
        yield ResponseModel(reply=request.message)

    file_schema = (
        SchemaBuilder("unified", file_name="unified.proto").add_service(srv).build()
    )
    pool = descriptor_pool.DescriptorPool()
    fd = register_file_schema(pool, file_schema)
    sd = fd.services_by_name["UnifiedSvc"]
    req_cls = pool.FindMessageTypeByName("unified.RequestModel")
    from google.protobuf import message_factory

    pb_req_cls = message_factory.GetMessageClass(req_cls)

    fake_server = Mock()
    bound = bind_service_with_descriptor(
        srv, fake_server, sd, pool, middlewares=[unified_mw]
    )
    assert bound is not None
    handlers = fake_server.add_generic_rpc_handlers.call_args.args[0][0]._method_handlers

    grpc_ctx = MagicMock()
    grpc_ctx.invocation_metadata.return_value = []
    grpc_ctx.time_remaining.return_value = None

    unary_resp = await handlers["/unified.UnifiedSvc/Echo"].unary_unary(
        pb_req_cls(message="hi"), grpc_ctx
    )
    assert unary_resp.reply == "hi"

    stream_items = [
        item
        async for item in handlers["/unified.UnifiedSvc/Watch"].unary_stream(
            pb_req_cls(message="stream"), grpc_ctx
        )
    ]
    assert [x.reply for x in stream_items] == ["stream"]
    assert calls == [
        "mw:Echo:False",
        "endpoint:echo",
        "mw:Watch:True",
        "endpoint:watch",
    ]

    # Also verify make_grpc_service_from_methods with single middlewares argument
    calls.clear()
    mock_pb2 = MagicMock()
    mock_pb2.DESCRIPTOR = fd

    class DummyInterface:
        pass

    servicer_cls = make_grpc_service_from_methods(
        mock_pb2,
        "UnifiedSvc",
        DummyInterface,
        srv.methods,
        middlewares=[unified_mw],
    )
    inst = servicer_cls()
    unary_resp2 = await inst.Echo(pb_req_cls(message="hi2"), grpc_ctx)
    assert unary_resp2.reply == "hi2"
    stream_items2 = [
        item async for item in inst.Watch(pb_req_cls(message="stream2"), grpc_ctx)
    ]
    assert [x.reply for x in stream_items2] == ["stream2"]
    assert calls == [
        "mw:Echo:False",
        "endpoint:echo",
        "mw:Watch:True",
        "endpoint:watch",
    ]


async def test_method_call_does_not_log_request_payload(caplog):
    import logging
    from unittest.mock import Mock

    from google.protobuf import descriptor_pool, message_factory

    from fast_grpc.context import ServiceContext
    from fast_grpc.descriptor import register_file_schema
    from fast_grpc.schema import SchemaBuilder

    srv = Service("LogSvc", "logsvc.proto")

    @srv.unary_unary()
    async def secret_unary(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    @srv.unary_stream()
    async def secret_stream(request: RequestModel) -> AsyncIterator[ResponseModel]:
        yield ResponseModel(reply="ok")

    fd = register_file_schema(
        descriptor_pool.DescriptorPool(),
        SchemaBuilder("logsvc", file_name="logsvc.proto").add_service(srv).build(),
    )
    sd = fd.services_by_name["LogSvc"]
    req_pb_cls = message_factory.GetMessageClass(sd.methods_by_name["SecretUnary"].input_type)
    grpc_ctx = Mock()
    grpc_ctx.time_remaining.return_value = None

    with caplog.at_level(logging.INFO, logger="fast_grpc"):
        u_ctx = ServiceContext(
            grpc_ctx, srv.methods["SecretUnary"], sd.methods_by_name["SecretUnary"]
        )
        await srv.methods["SecretUnary"](
            req_pb_cls(message="TOP_SECRET_PASSWORD_123"), u_ctx
        )

        s_ctx = ServiceContext(
            grpc_ctx, srv.methods["SecretStream"], sd.methods_by_name["SecretStream"]
        )
        _ = [
            x
            async for x in srv.methods["SecretStream"](
                req_pb_cls(message="TOP_SECRET_PASSWORD_456"), s_ctx
            )
        ]

    assert "TOP_SECRET_PASSWORD_123" not in caplog.text
    assert "TOP_SECRET_PASSWORD_456" not in caplog.text
    assert "GRPC invoke" not in caplog.text
