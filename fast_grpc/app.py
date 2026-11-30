# -*- coding: utf-8 -*-
import asyncio
import logging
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
from google.protobuf import descriptor_pool
from grpc.aio import Server
from grpc_health.v1 import health_pb2
from grpc_reflection.v1alpha import reflection, reflection_pb2
from pydantic import BaseModel

from fast_grpc.client_gen import ClientGenerator
from fast_grpc.descriptor import register_file_schema, seed_file_descriptor
from fast_grpc.exceptions import ExceptionHandler
from fast_grpc.health import HealthManager
from fast_grpc.middleware import AccessLogMiddleware, ExceptionMiddleware
from fast_grpc.proto import render_proto_file
from fast_grpc.schema import FileSchema, SchemaBuilder
from fast_grpc.server import ServerConfig, ServerRunner
from fast_grpc.service import (
    BaseService,
    BoundService,
    Pb2Service,
    Service,
    _validate_timeout,
    bind_service_with_descriptor,
)
from fast_grpc.types import ProtoTag
from fast_grpc.utils import protoc_compile

logger = logging.getLogger("fast_grpc.app")

T = TypeVar("T")
R = TypeVar("R")


def _resolve_export_target(
    proto_path: Path,
    output_dir: str | Path,
    filename: str | None = None,
) -> Path:
    base_out = Path(output_dir)
    target_rel = proto_path.parent / filename if filename is not None else proto_path
    if proto_path.is_absolute():
        if base_out != Path("."):
            raise ValueError(
                f"Cannot export absolute service.proto '{proto_path}' into output_dir '{output_dir}'"
            )
        return target_rel
    return base_out / target_rel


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
        type_mapping: Optional[dict[type, ProtoTag]] = None,
        timeout: Optional[float] = None,
        lifespan: Optional[Callable[["FastGRPC"], AsyncContextManager[Any]]] = None,
        strict_field_numbers: bool = False,
        debug: bool = False,
        access_log: bool | AccessLogMiddleware = True,
    ):
        """
        Args:
            name: default grpc service name.
            proto: grpc proto file path.
            type_mapping: custom type mapping.
            timeout: default timeout in seconds for all methods (can be overridden per-service and per-method).
            lifespan: optional async context manager factory called with the app on server start/stop.
            strict_field_numbers: require explicit ProtoField numbers on all model fields.
            debug: expose detailed exception strings to gRPC clients when True.
            access_log: enable metadata access logging (True/False or custom AccessLogMiddleware).
        """
        _validate_timeout(timeout)
        if not isinstance(access_log, (bool, AccessLogMiddleware)):
            raise TypeError(
                f"access_log must be a bool or AccessLogMiddleware, got {type(access_log).__name__}"
            )
        self.service = Service(name=name, proto=proto, timeout=None)
        self._services: dict[str, BaseService] = {self.service.full_name: self.service}
        self._middlewares: list[Callable[..., Any]] = []
        self._exception_handlers: dict[type[Exception], ExceptionHandler] = {}
        self._interceptors: list[grpc.aio.ServerInterceptor] = []
        self._type_mapping = type_mapping
        self._timeout = timeout
        self._strict_field_numbers = strict_field_numbers
        self._debug = debug
        self._access_log = access_log
        self.lifespan = lifespan
        self.state = SimpleNamespace()

    def _group_services_by_proto(self) -> dict[Path, list[Service]]:
        groups: dict[Path, list[Service]] = {}
        for service in self._services.values():
            if not service.methods or not isinstance(service, Service):
                continue
            path = Path(service.proto or f"{service.name}.proto")
            groups.setdefault(path, []).append(service)
        return groups

    def build_schemas(
        self, *, strict_field_numbers: bool | None = None
    ) -> list[FileSchema]:
        use_strict = (
            self._strict_field_numbers
            if strict_field_numbers is None
            else strict_field_numbers
        )
        schemas: list[FileSchema] = []
        for path, services in self._group_services_by_proto().items():
            builder = SchemaBuilder(
                package=path.stem,
                file_name=path.as_posix(),
                type_mapping=self._type_mapping,
                strict_field_numbers=use_strict,
            )
            for svc in services:
                builder.add_service(svc)
            schemas.append(builder.build())
        return schemas

    def export_proto(
        self,
        output_dir: str | Path = ".",
        *,
        strict_field_numbers: bool | None = None,
    ) -> list[Path]:
        written: list[Path] = []
        for file_schema in self.build_schemas(
            strict_field_numbers=strict_field_numbers
        ):
            target = _resolve_export_target(Path(file_schema.name), output_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(render_proto_file(file_schema))
            logger.info(f"Created {target} file success")
            written.append(target)
        return written

    def generate_client(
        self,
        *,
        is_async: bool = True,
        strict_field_numbers: bool | None = None,
    ) -> dict[str, str]:
        """Generate self-contained Python client source keyed by proto file name (zero protoc)."""
        return {
            file_schema.name: ClientGenerator.from_file_schema(file_schema).render(
                is_async=is_async
            )
            for file_schema in self.build_schemas(
                strict_field_numbers=strict_field_numbers
            )
        }

    def export_client(
        self,
        output_dir: str | Path = ".",
        *,
        is_async: bool = True,
        strict_field_numbers: bool | None = None,
    ) -> list[Path]:
        """Export self-contained Python client module(s) into output_dir (zero protoc)."""
        generated = self.generate_client(
            is_async=is_async, strict_field_numbers=strict_field_numbers
        )
        written: list[Path] = []
        for schema_name, source in generated.items():
            proto_path = Path(schema_name)
            target = _resolve_export_target(
                proto_path, output_dir, f"{proto_path.stem}_client.py"
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
            logger.info(f"Created {target} file success")
            written.append(target)
        return written

    def compile_proto(
        self,
        output_dir: str | Path = ".",
        *,
        python_out: str | Path | None = None,
        grpc_python_out: str | Path | None = None,
        proto_paths: Sequence[str | Path] = (),
        generate_mypy: bool = False,
        strict_field_numbers: bool | None = None,
    ) -> list[Path]:
        base_out = Path(output_dir)
        resolved_python_out = Path(python_out) if python_out is not None else base_out
        resolved_grpc_python_out = (
            Path(grpc_python_out)
            if grpc_python_out is not None
            else resolved_python_out
        )
        exported = self.export_proto(
            base_out, strict_field_numbers=strict_field_numbers
        )
        resolved_python_out.mkdir(parents=True, exist_ok=True)
        resolved_grpc_python_out.mkdir(parents=True, exist_ok=True)

        compiled: list[Path] = []
        include_roots: tuple[str | Path, ...] = (base_out, *proto_paths)
        for proto_path in exported:
            protoc_compile(
                proto_path,
                python_out=resolved_python_out,
                grpc_python_out=resolved_grpc_python_out,
                proto_paths=include_roots,
                generate_mypy=generate_mypy,
            )
            try:
                rel_dir = proto_path.relative_to(base_out).parent
            except ValueError:
                rel_dir = Path(".")
            stem = proto_path.stem
            compiled.append(resolved_python_out / rel_dir / f"{stem}_pb2.py")
            compiled.append(resolved_grpc_python_out / rel_dir / f"{stem}_pb2_grpc.py")
            if generate_mypy:
                compiled.append(resolved_python_out / rel_dir / f"{stem}_pb2.pyi")
        return compiled

    def add_middleware(self, middleware: Callable[..., Any]) -> None:
        self._middlewares.append(middleware)

    def middleware(self) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self.add_middleware(func)
            return func

        return decorator

    def add_exception_handler(
        self, exc_class: type[Exception], handler: ExceptionHandler
    ) -> None:
        if not isinstance(exc_class, type) or not issubclass(exc_class, Exception):
            raise TypeError(
                f"exc_class must be an Exception subclass, got {exc_class!r}"
            )
        self._exception_handlers[exc_class] = handler

    def exception_handler(
        self, exc_class: type[Exception]
    ) -> Callable[[ExceptionHandler], ExceptionHandler]:
        def decorator(func: ExceptionHandler) -> ExceptionHandler:
            self.add_exception_handler(exc_class, func)
            return func

        return decorator

    def add_interceptor(self, interceptor: grpc.aio.ServerInterceptor) -> None:
        self._interceptors.append(interceptor)

    @property
    def interceptors(self) -> tuple[grpc.aio.ServerInterceptor, ...]:
        return tuple(self._interceptors)

    def _build_service_middlewares(
        self, service: BaseService
    ) -> list[Callable[..., Any]]:
        stack: list[Callable[..., Any]] = []
        if self._access_log is True:
            stack.append(AccessLogMiddleware())
        elif isinstance(self._access_log, AccessLogMiddleware):
            stack.append(self._access_log)
        stack.append(
            ExceptionMiddleware(
                (service.exception_handlers, self._exception_handlers),
                debug=self._debug,
            )
        )
        stack.extend(self._middlewares)
        stack.extend(service.middlewares)
        return stack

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
            copied.middlewares = list(service.middlewares)
            copied.exception_handlers = dict(service.exception_handlers)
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
        for mw in service.middlewares:
            if mw not in existing.middlewares:
                existing.middlewares.append(mw)
        existing.exception_handlers.update(service.exception_handlers)
        existing.methods.update(service.methods)

    def add_to_server(self, server: Server) -> list[BoundService]:
        pool = descriptor_pool.DescriptorPool()
        bound: list[BoundService] = []

        for path, services in self._group_services_by_proto().items():
            builder = SchemaBuilder(
                package=path.stem,
                file_name=path.as_posix(),
                type_mapping=self._type_mapping,
                strict_field_numbers=self._strict_field_numbers,
            )
            for svc in services:
                builder.add_service(svc)
            file_schema = builder.build()
            fd = register_file_schema(pool, file_schema)
            for svc in services:
                service_descriptor = fd.services_by_name[svc.name]
                result = bind_service_with_descriptor(
                    svc,
                    server,
                    service_descriptor,
                    pool,
                    self._build_service_middlewares(svc),
                    default_timeout=self._timeout,
                )
                if result is not None:
                    bound.append(result)

        for service in self._services.values():
            if not service.methods:
                logger.info(f"{service} bind_to_server [Ignored] -> no methods")
                continue
            if isinstance(service, Service):
                continue
            service_middlewares = self._build_service_middlewares(service)
            if isinstance(service, Pb2Service):
                result = service.bind_to_server(
                    server,
                    service_middlewares,
                    default_timeout=self._timeout,
                    descriptor_pool=pool,
                )
            else:
                result = service.bind_to_server(
                    server,
                    service_middlewares,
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
        pool: descriptor_pool.DescriptorPool | None = None,
    ) -> None:
        if bound_services is not None:
            service_names = [bs.pb_full_name for bs in bound_services]
        else:
            service_names = [
                service.get_pb_full_name()
                for service in self._services.values()
                if service.methods
            ]

        resolved_pool = pool
        if resolved_pool is None and bound_services is not None:
            for bs in bound_services:
                if bs.descriptor_pool is not None:
                    resolved_pool = bs.descriptor_pool
                    break
        if resolved_pool is None:
            resolved_pool = descriptor_pool.Default()

        if resolved_pool is not descriptor_pool.Default():
            seed_file_descriptor(resolved_pool, reflection_pb2.DESCRIPTOR)
            if HealthManager.SERVICE_NAME in extra_service_names:
                seed_file_descriptor(resolved_pool, health_pb2.DESCRIPTOR)

        service_names.extend(extra_service_names)
        service_names.append(reflection.SERVICE_NAME)
        deduped = list(dict.fromkeys(service_names))
        reflection.enable_server_reflection(deduped, server, pool=resolved_pool)
