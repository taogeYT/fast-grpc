"""Integration tests for production features."""
import grpc
from unittest.mock import AsyncMock, Mock, patch
from pydantic import BaseModel
from fast_grpc import FastGRPC


class RequestModel(BaseModel):
    message: str


class ResponseModel(BaseModel):
    reply: str


async def test_full_production_config():
    """All production features can be configured together."""
    app = FastGRPC(
        name="ProdService",
        proto="prod.proto",
        timeout=30.0,
        auto_gen_proto=False,
        compile_proto=False,
    )

    @app.unary_unary(timeout=5.0)
    async def fast_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    @app.unary_unary()
    async def slow_method(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    assert app.service.methods["FastMethod"].timeout == 5.0
    assert app.service.methods["SlowMethod"].timeout is None


async def test_server_timeout_aborts_request():
    """Server-side timeout aborts request with DEADLINE_EXCEEDED."""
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
        timeout=1.0,
    )

    mock_context = Mock()
    mock_context.abort = AsyncMock()
    mock_context.timeout = 1.0
    mock_context.elapsed_seconds = 2.0
    mock_context.elapsed_time = 2000
    mock_context.time_remaining.return_value = None
    mock_context.service_method = Mock()
    mock_context.service_method.name = "TestMethod"

    with patch("fast_grpc.service.message_to_pydantic") as mock_convert:
        mock_convert.return_value = RequestModel(message="test")
        result = await method(Mock(), mock_context)

    assert called is False
    assert result is None
    mock_context.abort.assert_called_once_with(
        grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 1.0s"
    )


# Timeout resolution is tested in test_app.py via test_timeout_resolution_chain_in_add_to_server
