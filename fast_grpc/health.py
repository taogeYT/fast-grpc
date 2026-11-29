from typing import ClassVar, Sequence, cast

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc


class HealthManager:
    """Manages gRPC Health Checking (`grpc.health.v1.Health`) for `grpc.aio.Server`."""

    SERVICE_NAME: ClassVar[str] = health.SERVICE_NAME

    def __init__(self) -> None:
        self._servicer = health.aio.HealthServicer()
        self._service_names: list[str] = [health.OVERALL_HEALTH]

    @property
    def servicer(self) -> health.aio.HealthServicer:
        return self._servicer

    def register_to_server(
        self,
        server: grpc.aio.Server,
        service_names: Sequence[str] = (),
    ) -> None:
        """Mount `aio.HealthServicer` onto server and track overall '' + service_names."""
        self._service_names = list(
            dict.fromkeys([health.OVERALL_HEALTH, *service_names])
        )
        health_pb2_grpc.add_HealthServicer_to_server(self._servicer, server)

    async def mark_all_not_serving(self) -> None:
        """Mark '' and all registered service names as NOT_SERVING."""
        for name in self._service_names:
            await self._servicer.set(name, health_pb2.HealthCheckResponse.NOT_SERVING)

    async def mark_all_serving(self) -> None:
        """Mark '' and all registered service names as SERVING."""
        for name in self._service_names:
            await self._servicer.set(name, health_pb2.HealthCheckResponse.SERVING)

    async def set_status(self, service: str, status: int) -> None:
        """Set explicit serving status for a specific service (or '' for overall)."""
        await self._servicer.set(
            service,
            cast(health_pb2.HealthCheckResponse.ServingStatus, status),
        )

    async def set_serving(self, service: str = "") -> None:
        """Mark a service (or overall '') as SERVING."""
        await self.set_status(service, health_pb2.HealthCheckResponse.SERVING)

    async def set_not_serving(self, service: str = "") -> None:
        """Mark a service (or overall '') as NOT_SERVING."""
        await self.set_status(service, health_pb2.HealthCheckResponse.NOT_SERVING)

    async def enter_graceful_shutdown(self) -> None:
        """Atomically transition '' and all services to NOT_SERVING and lock against SERVING."""
        await self._servicer.enter_graceful_shutdown()
