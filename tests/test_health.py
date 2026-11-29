from unittest.mock import Mock, patch

import grpc
from grpc_health.v1 import health, health_pb2

from fast_grpc.health import HealthManager


async def test_health_manager_service_name():
    assert HealthManager.SERVICE_NAME == "grpc.health.v1.Health"


async def test_health_manager_lifecycle_statuses():
    mgr = HealthManager()
    mock_server = Mock(spec=grpc.aio.Server)
    with patch(
        "fast_grpc.health.health_pb2_grpc.add_HealthServicer_to_server"
    ) as mock_add:
        mgr.register_to_server(
            mock_server, ["pkg.Greeter", "pkg.Greeter", "pkg.Order"]
        )
    mock_add.assert_called_once_with(mgr.servicer, mock_server)
    assert isinstance(mgr.servicer, health.aio.HealthServicer)

    # Overrides aio.HealthServicer default "" -> SERVING before start
    await mgr.mark_all_not_serving()
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(
            health_pb2.HealthCheckRequest(service=name), Mock()
        )
        assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING

    await mgr.mark_all_serving()
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(
            health_pb2.HealthCheckRequest(service=name), Mock()
        )
        assert resp.status == health_pb2.HealthCheckResponse.SERVING

    # Dynamic programmatic override
    await mgr.set_not_serving("pkg.Order")
    resp = await mgr.servicer.Check(
        health_pb2.HealthCheckRequest(service="pkg.Order"), Mock()
    )
    assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING
    await mgr.set_serving("pkg.Order")
    resp = await mgr.servicer.Check(
        health_pb2.HealthCheckRequest(service="pkg.Order"), Mock()
    )
    assert resp.status == health_pb2.HealthCheckResponse.SERVING

    # Graceful shutdown flips all to NOT_SERVING permanently and is idempotent
    await mgr.enter_graceful_shutdown()
    await mgr.enter_graceful_shutdown()
    await mgr.set_serving("")
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(
            health_pb2.HealthCheckRequest(service=name), Mock()
        )
        assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING
