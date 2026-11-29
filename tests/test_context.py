from unittest.mock import AsyncMock, Mock, patch

import grpc
import pytest
from google.protobuf import wrappers_pb2

from fast_grpc.context import ServiceContext


@pytest.fixture
def mock_grpc_context():
    context = Mock(spec=grpc.aio.ServicerContext)
    context.invocation_metadata.return_value = [("key1", "value1"), ("key2", "value2")]
    context.time_remaining.return_value = 30.0
    context.peer.return_value = "test_peer"
    return context


@pytest.fixture
def service_context(mock_grpc_context):
    method_descriptor = Mock()
    method_descriptor.input_type = wrappers_pb2.StringValue.DESCRIPTOR
    method_descriptor.output_type = wrappers_pb2.Int32Value.DESCRIPTOR

    return ServiceContext(
        grpc_context=mock_grpc_context,
        method=Mock(),
        method_descriptor=method_descriptor,
    )


async def test_service_context_initialization(service_context, mock_grpc_context):
    assert service_context.grpc_context == mock_grpc_context
    assert service_context.input_type is not None
    assert service_context.output_type is not None
    assert service_context._start_time > 0


async def test_elapsed_time_property(service_context):
    # Verify elapsed_time returns a value in milliseconds (non-negative int)
    elapsed = service_context.elapsed_time
    assert isinstance(elapsed, int)
    assert elapsed >= 0


async def test_metadata_property(service_context):
    metadata = service_context.metadata
    assert metadata == {"key1": "value1", "key2": "value2"}

    # Test caching - second call should return same result
    metadata2 = service_context.metadata
    assert metadata2 == metadata


async def test_time_remaining_property(service_context, mock_grpc_context):
    result = service_context.time_remaining()
    assert result == 30.0
    mock_grpc_context.time_remaining.assert_called_once()


async def test_peer_property(service_context, mock_grpc_context):
    result = service_context.peer()
    assert result == "test_peer"
    mock_grpc_context.peer.assert_called_once()


async def test_invocation_metadata_property(service_context, mock_grpc_context):
    result = service_context.invocation_metadata()
    assert result == [("key1", "value1"), ("key2", "value2")]
    mock_grpc_context.invocation_metadata.assert_called_once()


async def test_set_code_method(service_context, mock_grpc_context):
    service_context.set_code(grpc.StatusCode.NOT_FOUND)
    mock_grpc_context.set_code.assert_called_with(grpc.StatusCode.NOT_FOUND)


async def test_set_details_method(service_context, mock_grpc_context):
    service_context.set_details("Resource not found")
    mock_grpc_context.set_details.assert_called_with("Resource not found")


async def test_abort_method(service_context, mock_grpc_context):
    mock_grpc_context.abort = AsyncMock()
    await service_context.abort(grpc.StatusCode.NOT_FOUND, "Resource not found")
    mock_grpc_context.abort.assert_awaited_once_with(
        grpc.StatusCode.NOT_FOUND, "Resource not found"
    )


async def test_metadata_caching(service_context, mock_grpc_context):
    # First call should populate cache
    metadata1 = service_context.metadata

    # Second call should use cache, not call invocation_metadata again
    metadata2 = service_context.metadata

    assert metadata1 == metadata2
    mock_grpc_context.invocation_metadata.assert_called_once()


@patch("fast_grpc.context.time.monotonic")
async def test_elapsed_time_accuracy(mock_monotonic):
    # Test that elapsed_time calculates correctly using mocked monotonic clock
    mock_monotonic.return_value = 1000.0  # Start at 1000 seconds

    mock_grpc_context = Mock()
    method_descriptor = Mock()
    method_descriptor.input_type = wrappers_pb2.StringValue.DESCRIPTOR
    method_descriptor.output_type = wrappers_pb2.Int32Value.DESCRIPTOR

    context = ServiceContext(
        grpc_context=mock_grpc_context,
        method=Mock(),
        method_descriptor=method_descriptor,
    )

    # Advance time by 3.5 seconds
    mock_monotonic.return_value = 1003.5
    assert context.elapsed_seconds == pytest.approx(3.5)
    assert context.elapsed_time == 3500  # 3.5 seconds in ms


async def test_service_context_resolves_classes_via_message_factory(service_context):
    assert service_context.input_type is wrappers_pb2.StringValue
    assert service_context.output_type is wrappers_pb2.Int32Value


async def test_service_context_stores_timeout(mock_grpc_context):
    md = Mock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    ctx = ServiceContext(mock_grpc_context, Mock(), md, timeout=2.5)
    assert ctx.timeout == 2.5


async def test_metadata_empty_cached_and_defensive_copy(mock_grpc_context):
    mock_grpc_context.invocation_metadata.return_value = []
    md = Mock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    ctx = ServiceContext(mock_grpc_context, Mock(), md)
    assert ctx.metadata == {}
    assert ctx.metadata == {}
    assert ctx.metadata_all == {}
    mock_grpc_context.invocation_metadata.assert_called_once()

    mock_grpc_context.invocation_metadata.return_value = [
        ("x-tag", "a"),
        ("x-tag", "b"),
        ("trace-bin", b"\x01\x02"),
    ]
    ctx2 = ServiceContext(mock_grpc_context, Mock(), md)
    assert ctx2.metadata_all == {"x-tag": ["a", "b"], "trace-bin": [b"\x01\x02"]}
    assert ctx2.metadata == {"x-tag": "b", "trace-bin": b"\x01\x02"}
    tags = ctx2.get_metadata("x-tag")
    assert tags == ["a", "b"]
    tags.append("mutated")
    assert ctx2.get_metadata("x-tag") == ["a", "b"]
    assert ctx2.get_metadata("missing") == []


async def test_additional_servicer_context_delegations(
    service_context, mock_grpc_context
):
    mock_grpc_context.send_initial_metadata = AsyncMock()
    mock_grpc_context.cancelled.return_value = False
    mock_grpc_context.done.return_value = True

    await service_context.send_initial_metadata([("k", "v")])
    service_context.set_trailing_metadata([("t", "v")])
    assert service_context.cancelled() is False
    assert service_context.done() is True
    cb = Mock()
    service_context.add_done_callback(cb)
    service_context.set_compression(grpc.Compression.Gzip)

    mock_grpc_context.send_initial_metadata.assert_awaited_once_with([("k", "v")])
    mock_grpc_context.set_trailing_metadata.assert_called_once_with([("t", "v")])
    mock_grpc_context.add_done_callback.assert_called_once_with(cb)
    mock_grpc_context.set_compression.assert_called_once_with(grpc.Compression.Gzip)
