# -*- coding: utf-8 -*-
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterator,
    Callable,
    Optional,
    Sequence,
    Type,
    TypeVar,
)

import grpc
from grpc.aio import Server
from grpc_reflection.v1alpha import reflection
from logzero import logger
from pydantic import BaseModel

from fast_grpc.health import HealthManager
from fast_grpc.middleware import ServerErrorMiddleware, ServerStreamingErrorMiddleware
from fast_grpc.proto import ProtoBuilder
from fast_grpc.server import ServerConfig, ServerRunner
from fast_grpc.service import (
    BaseService,
    BoundService,
    Service,
    _validate_timeout,
)
from fast_grpc.types import ProtoTag
from fast_grpc.utils import protoc_compile

T = TypeVar("T")
R = TypeVar("R")


class FastGRPC:
    """
    `FastGRPC` app class, the main entrypoint to use FastGRPC.

    ## Example

    ```python
    from fast_grpc import FastGRPC

    app = FastGRPC(name="Greeter", proto="greeter.proto")
    ```
    """

    def __init__(
        self,
        *,
        name: str = "FastGRPC",
        proto: str = "fast_grpc.proto",
        auto_gen_proto: bool = True,
        type_mapping: Optional[dict[type, ProtoTag]] = None,
        compile_proto: bool = True,
        generate_mypy: bool = False,
        timeout: Optional[float] = None,
        lifespan: Optional[Callable[["FastGRPC"], AsyncContextManager[Any]]] = None,
    ):
        """
        Args:
            name: default grpc service name.
            proto: grpc proto file path.
            auto_gen_proto: Whether to automatically generate proto file or not.
            type_mapping: custom type mapping.
            compile_proto: Whether to compile proto file or not.
            generate_mypy: Whether to generate mypy stubs or not.
            timeout: default timeout in seconds for all methods (can be overridden per-service and per-method).
            lifespan: optional async context manager factory called with the app on server start/stop.
        """
        _validate_timeout(timeout)
        self.service = Service(name=name, proto=proto, timeout=None)
        self._services: dict[str, BaseService] = {self.service.full_name: self.service}
        self._auto_gen_proto = auto_gen_proto
        self._middlewares: list[Callable[..., Any]] = [ServerErrorMiddleware()]
        self._server_streaming_middlewares: list[Callable[..., Any]] = [
            ServerStreamingErrorMiddleware()
        ]
        self._type_mapping = type_mapping
        self._compile_proto = compile_proto
        self._generate_mypy = generate_mypy
        self._timeout = timeout
        self.lifespan = lifespan
        self.state = SimpleNamespace()

    def setup(self) -> None:
        builders: dict[Path, ProtoBuilder] = {}
        for service in self._services.values():
            if not service.methods or not isinstance(service, Service):
                continue
            path = Path(service.proto)
            if path not in builders:
                builders[path] = ProtoBuilder(
                    package=path.stem, type_mapping=self._type_mapping
                )
            builders[path].add_service(service)
        for proto, builder in builders.items():
            if self._auto_gen_proto:
                proto_define = builder.get_proto()
                content = proto_define.render_proto_file()
                proto.parent.mkdir(parents=True, exist_ok=True)
                proto.write_text(content)
                logger.info(f"Created {proto} file success")
            if self._compile_proto:
                protoc_compile(proto, generate_mypy=self._generate_mypy)

    def add_middleware(
        self, middleware: Callable[..., Any], is_server_streaming: bool = False
    ) -> None:
        if is_server_streaming:
            self._server_streaming_middlewares.append(middleware)
        else:
            self._middlewares.append(middleware)

    def middleware(
        self, is_server_streaming: bool = False
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.add_middleware(func, is_server_streaming)
            return func

        return decorator

    def unary_unary(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[T], R]], Callable[[T], R]]:
        return self.service.unary_unary(
            name=name,
            request_model=request_model,
            response_model=response_model,
            description=description,
            timeout=timeout,
        )

    def unary_stream(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[T], AsyncIterator[R]]], Callable[[T], AsyncIterator[R]]]:
        return self.service.unary_stream(
            name=name,
            request_model=request_model,
            response_model=response_model,
            description=description,
            timeout=timeout,
        )

    def stream_unary(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[AsyncIterator[T]], R]], Callable[[AsyncIterator[T]], R]]:
        return self.service.stream_unary(
            name=name,
            request_model=request_model,
            response_model=response_model,
            description=description,
            timeout=timeout,
        )

    def stream_stream(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[
        [Callable[[AsyncIterator[T]], AsyncIterator[R]]],
        Callable[[AsyncIterator[T]], AsyncIterator[R]],
    ]:
        return self.service.stream_stream(
            name=name,
            request_model=request_model,
            response_model=response_model,
            description=description,
            timeout=timeout,
        )

    def run(
        self,
        host: str | None = None,
        port: int | None = None,
        server: Optional[Server] = None,
        reflection_enable: bool = True,
        health_check: bool = False,
        health_manager: HealthManager | None = None,
        ssl_certificate_chain: str | Path | None = None,
        ssl_private_key: str | Path | None = None,
        ca_certificate: str | Path | None = None,
        graceful_timeout: float | None = None,
        graceful_drain_delay: float = 0.0,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[grpc.aio.ServerInterceptor] | None = None,
        maximum_concurrent_rpcs: int | None = None,
        compression: grpc.Compression | None = None,
        *,
        config: ServerConfig | None = None,
    ) -> None:
        asyncio.run(
            self.run_async(
                host=host,
                port=port,
                server=server,
                reflection_enable=reflection_enable,
                health_check=health_check,
                health_manager=health_manager,
                ssl_certificate_chain=ssl_certificate_chain,
                ssl_private_key=ssl_private_key,
                ca_certificate=ca_certificate,
                graceful_timeout=graceful_timeout,
                graceful_drain_delay=graceful_drain_delay,
                options=options,
                interceptors=interceptors,
                maximum_concurrent_rpcs=maximum_concurrent_rpcs,
                compression=compression,
                config=config,
            )
        )

    async def run_async(
        self,
        host: str | None = None,
        port: int | None = None,
        server: Optional[Server] = None,
        reflection_enable: bool = True,
        health_check: bool = False,
        health_manager: HealthManager | None = None,
        ssl_certificate_chain: str | Path | None = None,
        ssl_private_key: str | Path | None = None,
        ca_certificate: str | Path | None = None,
        graceful_timeout: float | None = None,
        graceful_drain_delay: float = 0.0,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[grpc.aio.ServerInterceptor] | None = None,
        maximum_concurrent_rpcs: int | None = None,
        compression: grpc.Compression | None = None,
        *,
        config: ServerConfig | None = None,
    ) -> None:
        if config is not None:
            has_shortcut = any(
                val is not None
                for val in (
                    host,
                    port,
                    health_manager,
                    ssl_certificate_chain,
                    ssl_private_key,
                    ca_certificate,
                    graceful_timeout,
                    options,
                    interceptors,
                    maximum_concurrent_rpcs,
                    compression,
                )
            ) or (
                reflection_enable is not True
                or health_check is not False
                or graceful_drain_delay != 0.0
            )
            if has_shortcut:
                raise ValueError(
                    "Cannot combine 'config' with individual server keyword arguments"
                )
            resolved_config = config
        else:
            resolved_host: str | None
            resolved_port: int | None
            if server is None:
                resolved_host = "127.0.0.1" if host is None else host
                resolved_port = 50051 if port is None else port
            else:
                resolved_host = host
                resolved_port = port
            resolved_config = ServerConfig(
                host=resolved_host,
                port=resolved_port,
                ssl_certificate_chain=ssl_certificate_chain,
                ssl_private_key=ssl_private_key,
                ca_certificate=ca_certificate,
                reflection_enable=reflection_enable,
                health_check=health_check,
                health_manager=health_manager,
                graceful_timeout=graceful_timeout,
                graceful_drain_delay=graceful_drain_delay,
                options=options,
                interceptors=interceptors,
                maximum_concurrent_rpcs=maximum_concurrent_rpcs,
                compression=compression,
            )

        await ServerRunner(self, resolved_config, server=server).serve()

    def add_service(self, service: BaseService) -> None:
        if isinstance(service, Service) and not service.proto:
            copied: BaseService = Service(
                name=service.name,
                proto=self.service.proto,
                timeout=service.timeout,
            )
        else:
            copied = service.copy()

        key = copied.full_name
        if key not in self._services:
            self._services[key] = copied
            self._services[key].methods.update(service.methods)
            return

        existing = self._services[key]
        if existing.timeout is None and service.timeout is not None:
            existing.timeout = service.timeout
        elif (
            existing.timeout is not None
            and service.timeout is not None
            and existing.timeout != service.timeout
        ):
            raise ValueError(
                f"Conflicting timeout for service '{key}': {existing.timeout} vs {service.timeout}"
            )
        existing.methods.update(service.methods)

    def add_to_server(self, server: Server) -> list[BoundService]:
        self.setup()
        bound: list[BoundService] = []
        for service in self._services.values():
            result = service.bind_to_server(
                server,
                self._middlewares,
                self._server_streaming_middlewares,
                default_timeout=self._timeout,
            )
            if result is not None:
                bound.append(result)
        return bound

    def enable_server_reflection(
        self,
        server: Server,
        bound_services: Sequence[BoundService] | None = None,
        extra_service_names: Sequence[str] = (),
    ) -> None:
        if bound_services is not None:
            service_names = [bs.pb_full_name for bs in bound_services]
        else:
            service_names = [
                service.get_pb_full_name()
                for service in self._services.values()
                if service.methods
            ]
        service_names.extend(extra_service_names)
        service_names.append(reflection.SERVICE_NAME)
        deduped = list(dict.fromkeys(service_names))
        reflection.enable_server_reflection(deduped, server)
