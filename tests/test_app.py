import asyncio
import os
import tempfile
from unittest.mock import AsyncMock, Mock, patch

import grpc
import pytest
from google.protobuf import wrappers_pb2
from pydantic import BaseModel

from fast_grpc import FastGRPC, ServerConfig
from fast_grpc.service import BoundService, Service


class RequestModel(BaseModel):
    message: str


class ResponseModel(BaseModel):
    reply: str


@pytest.fixture
def app(tmp_path):
    return FastGRPC(name="TestService", proto=str(tmp_path / "test.proto"))


@pytest.fixture
def mock_server():
    server = AsyncMock(spec=grpc.aio.Server)
    server.add_insecure_port = Mock(return_value=50051)
    server.start = AsyncMock()
    server.stop = AsyncMock()
    server.wait_for_termination = AsyncMock(return_value=None)
    return server


async def test_fastgrpc_initialization():
    app = FastGRPC(name="TestService", proto="test.proto")
    assert app.service.name == "TestService"
    assert app.service.proto == "test.proto"
    assert app._strict_field_numbers is False


async def test_fastgrpc_removed_runtime_compile_params_and_setup():
    assert not hasattr(FastGRPC, "setup")
    with pytest.raises(TypeError):
        FastGRPC(auto_gen_proto=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        FastGRPC(compile_proto=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        FastGRPC(generate_mypy=True)  # type: ignore[call-arg]


async def test_fastgrpc_default_initialization():
    app = FastGRPC()
    assert app.service.name == "FastGRPC"
    assert app.service.proto == "fast_grpc.proto"


async def test_add_middleware(app):
    async def test_middleware(call_next, request, context):
        return await call_next(request, context)

    app.add_middleware(test_middleware)
    assert app._middlewares == [test_middleware]

    with pytest.raises(TypeError):
        app.add_middleware(test_middleware, is_server_streaming=True)  # type: ignore[call-arg]


async def test_middleware_decorator(app):
    @app.middleware()
    async def test_middleware(call_next, request, context):
        return await call_next(request, context)

    assert app._middlewares == [test_middleware]

    with pytest.raises(TypeError):
        app.middleware(is_server_streaming=True)  # type: ignore[call-arg]


async def test_unary_unary_decorator(app):
    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    assert "TestMethod" in app.service.methods
    method = app.service.methods["TestMethod"]
    assert method.request_model == RequestModel
    assert method.response_model == ResponseModel


async def test_unary_stream_decorator(app):
    @app.unary_stream()
    async def test_stream(request: RequestModel):
        yield ResponseModel(reply=f"Stream: {request.message}")

    assert "TestStream" in app.service.methods
    method = app.service.methods["TestStream"]
    assert method.request_model == RequestModel


async def test_stream_unary_decorator(app):
    @app.stream_unary()
    async def test_stream_unary(requests):
        messages = []
        async for request in requests:
            messages.append(request.message)
        return ResponseModel(reply=f"Received: {', '.join(messages)}")

    assert "TestStreamUnary" in app.service.methods


async def test_stream_stream_decorator(app):
    @app.stream_stream()
    async def test_stream_stream(requests):
        async for request in requests:
            yield ResponseModel(reply=f"Echo: {request.message}")

    assert "TestStreamStream" in app.service.methods


async def test_add_service(app, tmp_path):
    proto = str(tmp_path / "test.proto")
    service = Service(name="AdditionalService", proto=proto)

    @service.unary_unary()
    async def additional_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Additional: {request.message}")

    app.add_service(service)
    assert len(app._services) == 2
    assert f"{proto}:AdditionalService" in app._services


async def test_timeout_resolution_method_level(app):
    @app.unary_unary(timeout=2.0)
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = app.service.methods["TestMethod"]
    assert method.timeout == 2.0


async def test_timeout_resolution_from_global():
    app = FastGRPC(name="TestService", proto="test.proto", timeout=30.0)

    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    assert app.service.methods["TestMethod"].timeout is None
    assert app._timeout == 30.0


async def test_timeout_resolution_chain_in_add_to_server(tmp_path):
    """add_to_server resolves timeouts (method > service > app) without mutating methods."""
    from fast_grpc.service import bind_service_with_descriptor

    app = FastGRPC(
        name="TestService",
        proto="test.proto",
        timeout=30.0,
    )

    @app.unary_unary(timeout=5.0)
    async def method_with(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    @app.unary_unary()
    async def method_without(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    mock_server = AsyncMock(spec=grpc.aio.Server)
    with patch(
        "fast_grpc.app.bind_service_with_descriptor",
        wraps=bind_service_with_descriptor,
    ) as mock_bind:
        bound = app.add_to_server(mock_server)

    assert len(bound) == 1
    assert mock_bind.call_args.kwargs["default_timeout"] == 30.0
    assert app.service.methods["MethodWith"].timeout == 5.0
    assert app.service.methods["MethodWithout"].timeout is None


async def test_timeout_none_when_no_defaults():
    app = FastGRPC(name="TestService", proto="test.proto")

    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = app.service.methods["TestMethod"]
    assert method.timeout is None
    assert app._timeout is None


async def test_health_check_param_default():
    import inspect

    sig = inspect.signature(FastGRPC.run)
    assert sig.parameters["health_check"].default is False


async def test_run_async_with_health_check(mock_server):
    """When health_check=True, HealthManager is registered onto server."""
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    with patch(
        "fast_grpc.health.health_pb2_grpc.add_HealthServicer_to_server"
    ) as mock_add_health:
        await app.run_async(
            host="127.0.0.1",
            port=50051,
            server=mock_server,
            reflection_enable=False,
            health_check=True,
        )

    mock_add_health.assert_called_once()
    assert mock_add_health.call_args.args[1] is mock_server


async def test_add_to_server_pure_in_memory_zero_disk_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = FastGRPC(name="MemSvc", proto="mem.proto")

    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    mock_server = Mock(spec=grpc.aio.Server)
    bound = app.add_to_server(mock_server)
    assert len(bound) == 1
    assert bound[0].pb_full_name == "mem.MemSvc"
    assert bound[0].descriptor_pool is not None
    assert bound[0].service_descriptor is not None
    mock_server.add_generic_rpc_handlers.assert_called_once()
    assert list(tmp_path.iterdir()) == []


async def test_export_and_compile_proto_nested_path_and_absolute_guard(tmp_path):
    app = FastGRPC(name="NestedSvc", proto="sub/greeter.proto")

    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    exported = app.export_proto(tmp_path)
    assert exported == [tmp_path / "sub" / "greeter.proto"]
    assert exported[0].exists()

    compiled = app.compile_proto(tmp_path)
    assert compiled == [
        tmp_path / "sub" / "greeter_pb2.py",
        tmp_path / "sub" / "greeter_pb2_grpc.py",
    ]
    assert all(p.exists() for p in compiled)

    abs_app = FastGRPC(name="AbsSvc", proto=str(tmp_path / "abs.proto"))

    @abs_app.unary_unary()
    async def p(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    with pytest.raises(ValueError, match="absolute"):
        abs_app.export_proto(tmp_path / "other_dir")


async def test_strict_field_numbers_on_app_and_export():
    app = FastGRPC(name="StrictSvc", proto="strict.proto", strict_field_numbers=True)

    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    with pytest.raises(ValueError, match="strict_field_numbers"):
        app.build_schemas()


@patch("fast_grpc.app.reflection")
async def test_enable_server_reflection(mock_reflection, app, mock_server):
    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    app.enable_server_reflection(mock_server)

    mock_reflection.enable_server_reflection.assert_called_once()


async def test_run_async_with_tls(mock_server):
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
        cert_path = f.name
    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n")
        key_path = f.name

    mock_server.add_secure_port = Mock(return_value=12345)

    try:
        with patch("fast_grpc.server.grpc.ssl_server_credentials") as mock_ssl_creds:
            mock_ssl_creds.return_value = Mock()
            await app.run_async(
                host="127.0.0.1",
                port=50051,
                server=mock_server,
                reflection_enable=False,
                ssl_certificate_chain=cert_path,
                ssl_private_key=key_path,
            )

        mock_server.add_secure_port.assert_called_once()
        mock_server.add_insecure_port.assert_not_called()
        mock_ssl_creds.assert_called_once()
    finally:
        os.unlink(cert_path)
        os.unlink(key_path)


async def test_run_async_with_mtls(mock_server):
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
        cert_path = f.name
    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----\n")
        key_path = f.name
    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
        ca_path = f.name

    mock_server.add_secure_port = Mock(return_value=12345)

    try:
        with patch("fast_grpc.server.grpc.ssl_server_credentials") as mock_ssl_creds:
            mock_ssl_creds.return_value = Mock()
            await app.run_async(
                host="127.0.0.1",
                port=50051,
                server=mock_server,
                reflection_enable=False,
                ssl_certificate_chain=cert_path,
                ssl_private_key=key_path,
                ca_certificate=ca_path,
            )

        assert mock_ssl_creds.call_args.kwargs["require_client_auth"] is True
    finally:
        os.unlink(cert_path)
        os.unlink(key_path)
        os.unlink(ca_path)


async def test_tls_missing_key_raises(mock_server):
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
        f.write("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
        cert_path = f.name

    try:
        with pytest.raises(ValueError, match="ssl_private_key"):
            await app.run_async(
                host="127.0.0.1",
                port=50051,
                server=mock_server,
                reflection_enable=False,
                ssl_certificate_chain=cert_path,
            )
    finally:
        os.unlink(cert_path)


async def test_run_async_with_graceful_timeout(mock_server):
    never = asyncio.Event()
    mock_server.wait_for_termination = AsyncMock(side_effect=never.wait)

    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    task = asyncio.create_task(
        app.run_async(
            host="127.0.0.1",
            port=50051,
            server=mock_server,
            reflection_enable=False,
            graceful_timeout=30.0,
        )
    )
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    mock_server.start.assert_called_once()
    mock_server.stop.assert_awaited_once_with(30.0)


async def test_run_async_no_graceful_timeout_uses_wait(mock_server):
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
    )

    await app.run_async(
        host="127.0.0.1",
        port=50051,
        server=mock_server,
        reflection_enable=False,
        graceful_timeout=None,
    )

    mock_server.wait_for_termination.assert_called_once()


async def test_fastgrpc_invalid_timeout_raises():
    with pytest.raises(ValueError, match="positive"):
        FastGRPC(timeout=0)
    with pytest.raises(ValueError, match="positive"):
        FastGRPC(timeout=-5.0)


async def test_add_service_does_not_mutate_input_and_preserves_timeout():
    app = FastGRPC(name="Main", proto="main.proto", timeout=30.0)
    srv = Service(name="Orders", timeout=5.0)
    app.add_service(srv)
    assert srv.proto == ""  # caller object untouched
    stored = app._services["main.proto:Orders"]
    assert stored.timeout == 5.0


async def test_add_service_merge_timeout_rules():
    app = FastGRPC(name="Main", proto="main.proto", timeout=30.0)
    assert app.service.timeout is None  # global fallback lives on app._timeout

    # Merging into default service adopts service timeout without conflicting with app._timeout
    srv1 = Service(name="Main", proto="main.proto", timeout=5.0)
    app.add_service(srv1)
    assert app._services["main.proto:Main"].timeout == 5.0

    # Conflicting non-None service timeouts raise ValueError
    srv2 = Service(name="Main", proto="main.proto", timeout=10.0)
    with pytest.raises(ValueError, match="Conflicting timeout"):
        app.add_service(srv2)


async def test_run_async_rejects_config_plus_shortcut_kwargs():
    app = FastGRPC()
    with pytest.raises(ValueError, match="config"):
        await app.run_async(host="0.0.0.0", config=ServerConfig())


async def test_run_uses_asyncio_run():
    app = FastGRPC()
    with patch("fast_grpc.app.asyncio.run") as mock_run:
        app.run(port=50052)
    mock_run.assert_called_once()
    mock_run.call_args.args[0].close()


async def test_run_async_external_server_port_binding_defaults():
    app = FastGRPC()
    ext = AsyncMock(spec=grpc.aio.Server)
    ext.add_insecure_port = Mock(return_value=50051)
    ext.wait_for_termination = AsyncMock(return_value=None)

    await app.run_async(server=ext, reflection_enable=False)
    ext.add_insecure_port.assert_not_called()

    await app.run_async(
        server=ext, host="127.0.0.1", port=50051, reflection_enable=False
    )
    ext.add_insecure_port.assert_called_once_with("127.0.0.1:50051")


async def test_enable_server_reflection_uses_bound_services_without_reimporting():
    app = FastGRPC(name="Main", proto="main.proto")
    bound = BoundService(
        service=app.service,
        pb_full_name="main.Main",
        servicer_class=object,
        servicer_instance=object(),
    )
    with (
        patch.object(
            app.service,
            "import_pb_modules",
            side_effect=AssertionError("should not reimport"),
        ),
        patch("fast_grpc.app.reflection.enable_server_reflection") as mock_refl,
    ):
        app.enable_server_reflection(
            Mock(),
            bound_services=[bound],
            extra_service_names=("grpc.health.v1.Health",),
        )
    service_names = mock_refl.call_args.args[0]
    assert service_names[:2] == ["main.Main", "grpc.health.v1.Health"]


async def test_public_exports():
    import fast_grpc

    for name in (
        "FastGRPC",
        "Service",
        "Pb2Service",
        "ServiceContext",
        "ServerConfig",
        "ServerRunner",
        "HealthManager",
        "BoundService",
        "ProtoField",
        "Sint32",
        "Sint64",
        "Float",
        "Timestamp",
        "GRPCError",
        "ResponseValidationError",
        "BaseMiddleware",
        "ExceptionMiddleware",
        "AccessLogMiddleware",
    ):
        assert hasattr(fast_grpc, name)


async def test_fastgrpc_debug_access_log_and_exception_handlers():
    from fast_grpc.exceptions import GRPCError
    from fast_grpc.middleware import AccessLogMiddleware, ExceptionMiddleware

    async def app_mw(call_next, req, ctx):
        return await call_next(req, ctx)

    async def svc_mw(call_next, req, ctx):
        return await call_next(req, ctx)

    async def app_err_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.INVALID_ARGUMENT, str(exc))

    async def svc_err_handler(exc, ctx):
        return GRPCError(grpc.StatusCode.FAILED_PRECONDITION, str(exc))

    app = FastGRPC(name="App", proto="app.proto", debug=True, access_log=True)
    app.add_middleware(app_mw)
    app.exception_handler(ValueError)(app_err_handler)

    svc = Service("Orders", "orders.proto")
    svc.add_middleware(svc_mw)
    svc.add_exception_handler(RuntimeError, svc_err_handler)

    stack = app._build_service_middlewares(svc)
    assert len(stack) == 4
    assert isinstance(stack[0], AccessLogMiddleware)
    assert isinstance(stack[1], ExceptionMiddleware)
    assert stack[1]._debug is True
    assert stack[1]._handler_scopes == (
        {RuntimeError: svc_err_handler},
        {ValueError: app_err_handler},
    )
    assert stack[2] is app_mw
    assert stack[3] is svc_mw

    # access_log=False omits AccessLogMiddleware
    app_no_log = FastGRPC(access_log=False)
    stack_no_log = app_no_log._build_service_middlewares(svc)
    assert len(stack_no_log) == 2
    assert isinstance(stack_no_log[0], ExceptionMiddleware)
    assert stack_no_log[1] is svc_mw

    # Custom AccessLogMiddleware instance is preserved directly
    custom_access = AccessLogMiddleware(log_payload=True)
    app_custom = FastGRPC(access_log=custom_access)
    assert app_custom._build_service_middlewares(svc)[0] is custom_access

    # Invalid access_log type rejected
    with pytest.raises(TypeError, match="access_log"):
        FastGRPC(access_log="yes")  # type: ignore[arg-type]

    # Invalid exception handler class rejected
    with pytest.raises(TypeError, match="Exception"):
        app.add_exception_handler(str, app_err_handler)  # type: ignore[arg-type]


async def test_add_service_preserves_and_merges_middlewares_and_exception_handlers():
    from fast_grpc.exceptions import GRPCError

    async def mw1(call_next, req, ctx):
        return await call_next(req, ctx)

    async def mw2(call_next, req, ctx):
        return await call_next(req, ctx)

    async def h1(exc, ctx):
        return GRPCError(grpc.StatusCode.INVALID_ARGUMENT, "h1")

    async def h2(exc, ctx):
        return GRPCError(grpc.StatusCode.FAILED_PRECONDITION, "h2")

    app = FastGRPC(name="Main", proto="main.proto")

    s1 = Service(name="Orders")  # empty proto -> inherits main.proto
    s1.add_middleware(mw1)
    s1.add_exception_handler(ValueError, h1)

    @s1.unary_unary()
    async def op1(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    app.add_service(s1)
    assert s1.proto == ""  # caller untouched
    stored = app._services["main.proto:Orders"]
    assert stored.middlewares == [mw1]
    assert stored.exception_handlers == {ValueError: h1}

    # Mutating caller after add_service does not mutate stored service
    s1.middlewares.append(mw2)
    s1.exception_handlers[RuntimeError] = h2
    assert stored.middlewares == [mw1]
    assert RuntimeError not in stored.exception_handlers

    # Merging another service with same full_name appends non-duplicate middlewares and updates handlers
    s2 = Service(name="Orders", proto="main.proto")
    s2.add_middleware(mw1)  # duplicate -> skipped
    s2.add_middleware(mw2)  # new -> appended
    s2.add_exception_handler(RuntimeError, h2)

    @s2.unary_unary()
    async def op2(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    app.add_service(s2)
    assert stored.middlewares == [mw1, mw2]
    assert stored.exception_handlers == {ValueError: h1, RuntimeError: h2}
    assert set(stored.methods.keys()) == {"Op1", "Op2"}


async def test_add_interceptor_and_public_exports_and_stdlib_logging():
    import logging
    from pathlib import Path

    import fast_grpc

    class DummyInterceptor(grpc.aio.ServerInterceptor):
        async def intercept_service(self, continuation, handler_call_details):
            return await continuation(handler_call_details)

    app = FastGRPC()
    ic = DummyInterceptor()
    app.add_interceptor(ic)
    assert app.interceptors == (ic,)

    pkg_logger = logging.getLogger("fast_grpc")
    assert any(isinstance(h, logging.NullHandler) for h in pkg_logger.handlers)

    pyproject_text = Path("pyproject.toml").read_text()
    assert "logzero" not in pyproject_text
    assert hasattr(fast_grpc, "GRPCError")
    assert hasattr(fast_grpc, "BaseMiddleware")


async def test_app_generate_and_export_client_zero_protoc(tmp_path):
    app = FastGRPC(name="NestedSvc", proto="sub/greeter.proto")

    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    with patch("subprocess.run", side_effect=AssertionError("protoc must not be called")):
        generated = app.generate_client(is_async=True)
        assert list(generated.keys()) == ["sub/greeter.proto"]
        assert "class NestedSvcClient(BaseAsyncClient):" in generated["sub/greeter.proto"]

        written = app.export_client(tmp_path, is_async=True)
        assert written == [tmp_path / "sub" / "greeter_client.py"]
        assert written[0].exists()
        assert written[0].read_text() == generated["sub/greeter.proto"]

    abs_app = FastGRPC(name="AbsSvc", proto=str(tmp_path / "abs.proto"))

    @abs_app.unary_unary()
    async def p(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    with pytest.raises(ValueError, match="absolute"):
        abs_app.export_client(tmp_path / "other_dir")


async def test_stage4_public_exports_and_jinja2_removed():
    from pathlib import Path

    import fast_grpc

    for name in ("BaseAsyncClient", "BaseSyncClient", "ClientConfig", "ClientGenerator"):
        assert hasattr(fast_grpc, name)

    pyproject_text = Path("pyproject.toml").read_text()
    assert "jinja2" not in pyproject_text
    for py_file in Path("fast_grpc").rglob("*.py"):
        assert "jinja2" not in py_file.read_text()
