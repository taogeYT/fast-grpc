import asyncio
import logging
import signal
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import grpc

from fast_grpc.health import HealthManager
from fast_grpc.service import BoundService

logger = logging.getLogger("fast_grpc.server")


def _get_app_interceptors(app: Any) -> tuple[grpc.aio.ServerInterceptor, ...]:
    raw = getattr(app, "interceptors", ())
    if isinstance(raw, (tuple, list)):
        return tuple(raw)
    return ()


@dataclass
class ServerConfig:
    """Configuration for gRPC server transport, TLS, health, reflection, and shutdown."""

    host: str | None = "127.0.0.1"
    port: int | None = 50051
    ssl_certificate_chain: str | Path | None = None
    ssl_private_key: str | Path | None = None
    ca_certificate: str | Path | None = None
    reflection_enable: bool = True
    health_check: bool = False
    health_manager: HealthManager | None = None
    graceful_timeout: float | None = None
    graceful_drain_delay: float = 0.0
    options: Sequence[tuple[str, Any]] | None = None
    interceptors: Sequence[grpc.aio.ServerInterceptor] | None = None
    maximum_concurrent_rpcs: int | None = None
    compression: grpc.Compression | None = None

    def __post_init__(self) -> None:
        if bool(self.ssl_certificate_chain) != bool(self.ssl_private_key):
            raise ValueError(
                "Both ssl_certificate_chain and ssl_private_key must be provided together"
            )
        if self.ca_certificate and not (
            self.ssl_certificate_chain and self.ssl_private_key
        ):
            raise ValueError(
                "ca_certificate requires ssl_certificate_chain and ssl_private_key"
            )
        if self.graceful_timeout is not None and self.graceful_timeout < 0:
            raise ValueError("graceful_timeout must be non-negative")
        if self.graceful_drain_delay < 0:
            raise ValueError("graceful_drain_delay must be non-negative")
        if self.port is not None and not (0 <= self.port <= 65535):
            raise ValueError("port must be between 0 and 65535")
        if (
            self.maximum_concurrent_rpcs is not None
            and self.maximum_concurrent_rpcs <= 0
        ):
            raise ValueError("maximum_concurrent_rpcs must be positive")
        if self.health_manager is not None:
            self.health_check = True


class ServerRunner:
    """Owns grpc.aio.Server construction, TLS/port binding, health, reflection, signals, and lifespan."""

    def __init__(
        self,
        app: Any,
        config: ServerConfig | None = None,
        *,
        server: grpc.aio.Server | None = None,
    ) -> None:
        self.app = app
        self.config = config or ServerConfig()
        self._external_server = server
        self.server: grpc.aio.Server | None = server
        self.health: HealthManager | None = None
        self.bound_services: list[BoundService] = []
        self.bound_port: int | None = None
        self._exit_stack: AsyncExitStack | None = None
        self._started: bool = False
        self._stopped: bool = False

        if server is not None:
            if any(
                opt is not None
                for opt in (
                    self.config.options,
                    self.config.interceptors,
                    self.config.maximum_concurrent_rpcs,
                    self.config.compression,
                )
            ) or _get_app_interceptors(self.app):
                raise ValueError(
                    "Cannot specify server construction options (options, interceptors, "
                    "maximum_concurrent_rpcs, compression) when passing an external server"
                )
            if (self.config.host is None) != (self.config.port is None):
                raise ValueError(
                    "host and port must either both be set or both be None when passing an external server"
                )
        elif self.config.host is None or self.config.port is None:
            raise ValueError(
                "host and port must both be provided when ServerRunner creates the server"
            )

    def _build_server(self) -> grpc.aio.Server:
        if self._external_server is not None:
            return self._external_server
        combined_interceptors = _get_app_interceptors(self.app) + tuple(
            self.config.interceptors or ()
        )
        return grpc.aio.server(
            interceptors=combined_interceptors or None,
            options=self.config.options,
            maximum_concurrent_rpcs=self.config.maximum_concurrent_rpcs,
            compression=self.config.compression,
        )

    def _load_tls_credentials(self) -> grpc.ServerCredentials | None:
        if not (self.config.ssl_certificate_chain and self.config.ssl_private_key):
            return None
        cert_chain = Path(self.config.ssl_certificate_chain).read_bytes()
        private_key = Path(self.config.ssl_private_key).read_bytes()
        root_certificates: bytes | None = None
        require_client_auth = False
        if self.config.ca_certificate:
            root_certificates = Path(self.config.ca_certificate).read_bytes()
            require_client_auth = True
        return grpc.ssl_server_credentials(
            [(private_key, cert_chain)],
            root_certificates=root_certificates,
            require_client_auth=require_client_auth,
        )

    def _bind_port(self, server: grpc.aio.Server) -> int | None:
        if self.config.host is None or self.config.port is None:
            return None
        address = f"{self.config.host}:{self.config.port}"
        credentials = self._load_tls_credentials()
        if credentials is not None:
            bound_port = server.add_secure_port(address, credentials)
        else:
            bound_port = server.add_insecure_port(address)
        if bound_port == 0:
            raise RuntimeError(f"Failed to bind gRPC server on {address}")
        return bound_port

    async def start(self) -> None:
        self._stopped = False
        self._started = False
        stack = AsyncExitStack()
        self._exit_stack = stack
        lifespan = getattr(self.app, "lifespan", None)
        if lifespan is not None:
            await stack.enter_async_context(lifespan(self.app))
        try:
            server = self._build_server()
            self.server = server
            self.bound_services = self.app.add_to_server(server)
            if self.config.health_check:
                self.health = self.config.health_manager or HealthManager()
                self.health.register_to_server(
                    server, [bs.pb_full_name for bs in self.bound_services]
                )
                await self.health.mark_all_not_serving()
            if self.config.reflection_enable:
                extra_service_names = (
                    (HealthManager.SERVICE_NAME,) if self.health is not None else ()
                )
                pool = next(
                    (
                        bs.descriptor_pool
                        for bs in self.bound_services
                        if bs.descriptor_pool is not None
                    ),
                    None,
                )
                self.app.enable_server_reflection(
                    server,
                    bound_services=self.bound_services,
                    extra_service_names=extra_service_names,
                    pool=pool,
                )
            self.bound_port = self._bind_port(server)
            await server.start()
            self._started = True
            if self.health is not None:
                await self.health.mark_all_serving()
            if self.bound_port is not None:
                logger.info(f"Running grpc on {self.config.host}:{self.bound_port}")
            else:
                logger.info("Running grpc on external server")
        except BaseException:
            self._started = False
            if self._external_server is None and self.server is not None:
                try:
                    await self.server.stop(0)
                except Exception:
                    pass
                self.server = None
            await stack.aclose()
            self._exit_stack = None
            raise

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            if self._started and self.server is not None:
                if self.health is not None:
                    await self.health.enter_graceful_shutdown()
                    if self.config.graceful_drain_delay > 0:
                        await asyncio.sleep(self.config.graceful_drain_delay)
                await self.server.stop(self.config.graceful_timeout)
                logger.info("Server stopped")
        finally:
            self._started = False
            if self._exit_stack is not None:
                stack = self._exit_stack
                self._exit_stack = None
                await stack.aclose()

    async def serve(self) -> None:
        await self.start()
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        registered_signals: list[signal.Signals] = []

        def _signal_handler() -> None:
            logger.info("Shutting down gracefully...")
            stop_event.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _signal_handler)
                registered_signals.append(sig)
            except NotImplementedError:
                logger.warning(
                    f"Signal handler for {sig.name} not supported on this platform"
                )

        assert self.server is not None
        stop_task = asyncio.create_task(stop_event.wait())
        wait_task = asyncio.create_task(self.server.wait_for_termination())
        try:
            done, pending = await asyncio.wait(
                {stop_task, wait_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            for task in done:
                task.result()
        except asyncio.CancelledError:
            for task in (stop_task, wait_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, wait_task, return_exceptions=True)
            raise
        finally:
            for sig in registered_signals:
                loop.remove_signal_handler(sig)
            await self.stop()

    async def __aenter__(self) -> "ServerRunner":
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.stop()
