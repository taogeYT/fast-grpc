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
    assert app._auto_gen_proto is True


async def test_fastgrpc_default_initialization():
    app = FastGRPC()
    assert app.service.name == "FastGRPC"
    assert app.service.proto == "fast_grpc.proto"


async def test_add_middleware(app):
    async def test_middleware(call_next, request, context):
        return await call_next(request, context)

    app.add_middleware(test_middleware)
    assert len(app._middlewares) == 2

    app.add_middleware(test_middleware, is_server_streaming=True)
    assert len(app._server_streaming_middlewares) == 2


async def test_middleware_decorator(app):
    @app.middleware()
    async def test_middleware(call_next, request, context):
        return await call_next(request, context)

    assert len(app._middlewares) == 2

    @app.middleware(is_server_streaming=True)
    async def test_streaming_middleware(call_next, request, context):
        async for response in call_next(request, context):
            yield response

    assert len(app._server_streaming_middlewares) == 2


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
    from unittest.mock import MagicMock

    app = FastGRPC(
        name="TestService",
        proto=str(tmp_path / "test.proto"),
        timeout=30.0,
        auto_gen_proto=False,
        compile_proto=False,
    )

    @app.unary_unary(timeout=5.0)
    async def method_with(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    @app.unary_unary()
    async def method_without(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    mock_pb2 = MagicMock()
    mock_md = MagicMock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    mock_pb2.DESCRIPTOR.services_by_name = {
        "TestService": MagicMock(
            full_name="test.TestService",
            methods_by_name={"MethodWith": mock_md, "MethodWithout": mock_md},
        )
    }

    class DummyServicer:
        pass

    mock_pb2_grpc = MagicMock()
    mock_pb2_grpc.TestServiceServicer = DummyServicer

    mock_server = AsyncMock(spec=grpc.aio.Server)
    with (
        patch.object(
            app.service, "import_pb_modules", return_value=(mock_pb2, mock_pb2_grpc)
        ),
        patch("fast_grpc.service.make_grpc_service_from_methods") as mock_make,
    ):
        mock_make.return_value = DummyServicer
        bound = app.add_to_server(mock_server)

    assert len(bound) == 1
    assert mock_make.call_args.kwargs["resolved_timeouts"] == {
        "MethodWith": 5.0,
        "MethodWithout": 30.0,
    }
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
        auto_gen_proto=False,
        compile_proto=False,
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


@patch("fast_grpc.app.ProtoBuilder")
@patch("fast_grpc.app.protoc_compile")
async def test_setup(mock_protoc_compile, mock_proto_builder, app):
    mock_builder_instance = Mock()
    mock_builder_instance.get_proto.return_value.render_proto_file.return_value = (
        "proto content"
    )
    mock_proto_builder.return_value = mock_builder_instance

    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    app.setup()

    mock_proto_builder.assert_called_once()
    mock_protoc_compile.assert_called_once()


@patch("fast_grpc.app.ProtoBuilder")
@patch("fast_grpc.app.protoc_compile")
async def test_add_to_server(
    mock_protoc_compile, mock_proto_builder, app, mock_server
):
    mock_builder_instance = Mock()
    mock_builder_instance.get_proto.return_value.render_proto_file.return_value = ""
    mock_proto_builder.return_value = mock_builder_instance

    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    fake_bound = BoundService(
        service=app.service,
        pb_full_name="test.TestService",
        servicer_class=object,
        servicer_instance=object(),
    )
    with patch.object(
        app.service, "bind_to_server", return_value=fake_bound
    ) as mock_svc_bind:
        result = app.add_to_server(mock_server)

    mock_svc_bind.assert_called_once_with(
        mock_server,
        app._middlewares,
        app._server_streaming_middlewares,
        default_timeout=app._timeout,
    )
    assert result == [fake_bound]


@patch("fast_grpc.app.reflection")
async def test_enable_server_reflection(mock_reflection, app, mock_server):
    @app.unary_unary()
    async def test_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=f"Received: {request.message}")

    with patch.object(
        app.service, "get_pb_full_name", return_value="test.TestService"
    ):
        app.enable_server_reflection(mock_server)

    mock_reflection.enable_server_reflection.assert_called_once()


async def test_run_async_with_tls(mock_server):
    app = FastGRPC(
        name="TestService",
        proto="test.proto",
        auto_gen_proto=False,
        compile_proto=False,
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
        auto_gen_proto=False,
        compile_proto=False,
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
        auto_gen_proto=False,
        compile_proto=False,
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
        auto_gen_proto=False,
        compile_proto=False,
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
        auto_gen_proto=False,
        compile_proto=False,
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
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
    with pytest.raises(ValueError, match="config"):
        await app.run_async(host="0.0.0.0", config=ServerConfig())


async def test_run_uses_asyncio_run():
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
    with patch("fast_grpc.app.asyncio.run") as mock_run:
        app.run(port=50052)
    mock_run.assert_called_once()
    mock_run.call_args.args[0].close()


async def test_run_async_external_server_port_binding_defaults():
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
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
    app = FastGRPC(
        name="Main", proto="main.proto", auto_gen_proto=False, compile_proto=False
    )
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
    ):
        assert hasattr(fast_grpc, name)
