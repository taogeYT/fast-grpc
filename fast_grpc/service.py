import asyncio
import functools
import inspect
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Callable,
    Dict,
    Optional,
    Type,
    TypeVar,
    Union,
)

import grpc
from google.protobuf import message_factory
from google.protobuf.descriptor import ServiceDescriptor
from google.protobuf.descriptor_pool import DescriptorPool
from google.protobuf.message import Message
from logzero import logger
from pydantic import BaseModel

from fast_grpc.context import ServiceContext
from fast_grpc.descriptor import register_file_schema, seed_file_descriptor
from fast_grpc.schema import SchemaBuilder
from fast_grpc.utils import (
    dict_to_message,
    get_param_annotation_model,
    get_typed_signature,
    import_proto_file,
    message_to_pydantic,
    message_to_str,
    pydantic_to_message,
    snake_to_camel,
)

T = TypeVar("T")
R = TypeVar("R")


def _validate_timeout(timeout: float | None) -> None:
    if timeout is not None and timeout <= 0:
        raise ValueError("timeout must be positive")


def _unwrap_callable(endpoint: Callable[..., Any]) -> tuple[Callable[..., Any], str]:
    target: Any = endpoint
    while isinstance(target, functools.partial):
        target = target.func
    raw_name: str = getattr(target, "__name__", None) or type(target).__name__
    if (
        not inspect.isfunction(target)
        and not inspect.ismethod(target)
        and callable(target)
    ):
        target = target.__call__
    return target, raw_name


def _default_method_name(raw_name: str) -> str:
    if raw_name[:1].isupper() and "_" not in raw_name:
        return raw_name
    return snake_to_camel(raw_name)


class MethodMode(Enum):
    UNARY_UNARY = "unary_unary"
    UNARY_STREAM = "unary_stream"
    STREAM_UNARY = "stream_unary"
    STREAM_STREAM = "stream_stream"


class BaseMethod(ABC):
    mode: MethodMode

    def __init__(
        self,
        endpoint: Callable[..., Any],
        *,
        name: Optional[str] = None,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ):
        _validate_timeout(timeout)
        unwrapped, raw_name = _unwrap_callable(endpoint)
        if self.is_response_iterable:
            if not inspect.isasyncgenfunction(unwrapped):
                raise TypeError(
                    f"Streaming endpoint '{raw_name}' must be an async generator function"
                )
        else:
            if not inspect.iscoroutinefunction(unwrapped):
                raise TypeError(f"Endpoint '{raw_name}' must be an async function")

        self.name = name or _default_method_name(raw_name)
        self.endpoint = endpoint
        self.request_model = request_model
        self.response_model = response_model
        self.description = description
        self.timeout = timeout

        sig_target = (
            endpoint
            if isinstance(endpoint, functools.partial)
            or inspect.isfunction(endpoint)
            or inspect.ismethod(endpoint)
            else unwrapped
        )
        endpoint_signature = get_typed_signature(sig_target)
        if not (0 < len(endpoint_signature.parameters) <= 2):
            raise NotImplementedError("service method only supports 2 parameters")
        request, *keys = endpoint_signature.parameters.keys()
        self.request_param = endpoint_signature.parameters[request]
        self.context_param = endpoint_signature.parameters[keys[0]] if keys else None
        if self.request_param.annotation is not inspect.Signature.empty:
            request_param_model = get_param_annotation_model(
                self.request_param.annotation, self.is_request_iterable
            )
            self.request_model = self.request_model or request_param_model
        if endpoint_signature.return_annotation is not inspect.Signature.empty:
            response_param_model = get_param_annotation_model(
                endpoint_signature.return_annotation, self.is_response_iterable
            )
            self.response_model = self.response_model or response_param_model
        if self.response_model is not None and (
            not isinstance(self.response_model, type)
            or not issubclass(self.response_model, BaseModel)
        ):
            raise ValueError("response_model must be a BaseModel subclass")
        if self.request_model is not None and (
            not isinstance(self.request_model, type)
            or not issubclass(self.request_model, BaseModel)
        ):
            raise ValueError("request_model must be a BaseModel subclass")

    @property
    def is_request_iterable(self) -> bool:
        return self.mode in (MethodMode.STREAM_UNARY, MethodMode.STREAM_STREAM)

    @property
    def is_response_iterable(self) -> bool:
        return self.mode in (MethodMode.UNARY_STREAM, MethodMode.STREAM_STREAM)

    def _resolve_deadline(self, context: ServiceContext) -> tuple[float | None, str]:
        configured = getattr(context, "timeout", None)
        if configured is None:
            configured = self.timeout
        server_rem = (
            configured - context.elapsed_seconds if configured is not None else None
        )
        raw_client = context.time_remaining()
        client_rem = (
            float(raw_client)
            if isinstance(raw_client, (int, float))
            and not isinstance(raw_client, bool)
            and not math.isinf(raw_client)
            else None
        )
        if server_rem is None and client_rem is None:
            return None, ""
        if client_rem is None or (server_rem is not None and server_rem <= client_rem):
            return server_rem, f"Server timeout: {configured}s"
        return client_rem, "Client deadline exceeded"

    def solve_params(self, request: Any, context: ServiceContext) -> dict[str, Any]:
        values: dict[str, Any] = {}
        if self.context_param:
            values[self.context_param.name] = context

        request_model = self.request_model
        if not request_model:
            values[self.request_param.name] = request
            return values
        if isinstance(request, AsyncIterator):

            async def validate_async_iterator_request() -> AsyncGenerator[Any, None]:
                async for item in request:
                    yield message_to_pydantic(item, request_model)

            values[self.request_param.name] = validate_async_iterator_request()
        else:
            values[self.request_param.name] = message_to_pydantic(
                request, request_model
            )
        return values

    def serialize_response(self, response: Any, context: ServiceContext) -> Any:
        if isinstance(response, context.output_type):
            return response

        if self.response_model:
            if isinstance(response, self.response_model):
                return pydantic_to_message(response, context.output_type)
            validated_response = self.response_model.model_validate(
                response, from_attributes=True
            )
            return pydantic_to_message(validated_response, context.output_type)
        if isinstance(response, dict):
            return dict_to_message(response, context.output_type)
        return response


class UnaryUnaryMethod(BaseMethod):
    mode = MethodMode.UNARY_UNARY

    async def __call__(
        self, request: Union[Message, AsyncIterable[Message]], context: ServiceContext
    ) -> Any:
        remaining, detail = self._resolve_deadline(context)
        if remaining is not None and remaining <= 0:
            await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail)
            return None
        values = self.solve_params(request, context)
        try:
            if remaining is not None:
                result = await asyncio.wait_for(
                    self.endpoint(**values), timeout=remaining
                )
            else:
                result = await self.endpoint(**values)
        except asyncio.TimeoutError:
            await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail)
            return None
        response = self.serialize_response(result, context)
        logger.info(
            f"GRPC invoke {context.service_method.name}({message_to_str(request)}) [OK] {context.elapsed_time} ms"
        )
        return response


class StreamUnaryMethod(UnaryUnaryMethod):
    mode = MethodMode.STREAM_UNARY


class UnaryStreamMethod(BaseMethod):
    mode = MethodMode.UNARY_STREAM

    async def __call__(
        self, request: Union[Message, AsyncIterable[Message]], context: ServiceContext
    ) -> AsyncGenerator[Message, None]:
        remaining, detail = self._resolve_deadline(context)
        if remaining is not None and remaining <= 0:
            await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail)
            return
        values = self.solve_params(request, context)
        iterator_response = self.endpoint(**values)
        try:
            while True:
                remaining, detail = self._resolve_deadline(context)
                if remaining is not None and remaining <= 0:
                    await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail)
                    return
                try:
                    if remaining is not None:
                        response = await asyncio.wait_for(
                            iterator_response.__anext__(), timeout=remaining
                        )
                    else:
                        response = await iterator_response.__anext__()
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail)
                    return
                yield self.serialize_response(response, context)
        finally:
            if hasattr(iterator_response, "aclose"):
                await iterator_response.aclose()
        logger.info(
            f"GRPC invoke {context.service_method.name}({message_to_str(request)}) [OK] {context.elapsed_time} ms"
        )


class StreamStreamMethod(UnaryStreamMethod):
    mode = MethodMode.STREAM_STREAM


MethodType = Union[
    UnaryUnaryMethod, UnaryStreamMethod, StreamUnaryMethod, StreamStreamMethod
]


@dataclass(frozen=True)
class BoundService:
    service: "BaseService"
    pb_full_name: str
    servicer_class: type | None
    servicer_instance: Any
    descriptor_pool: DescriptorPool | None = None
    service_descriptor: ServiceDescriptor | None = None


def bind_service_with_descriptor(
    service: "BaseService",
    server: Any,
    service_descriptor: ServiceDescriptor,
    pool: DescriptorPool,
    middlewares: list[Callable[..., Any]],
    server_streaming_middlewares: list[Callable[..., Any]],
    default_timeout: float | None = None,
) -> BoundService | None:
    if not service.methods:
        logger.info(f"{service} bind_to_server [Ignored] -> no methods")
        return None

    rpc_method_handlers: dict[str, grpc.RpcMethodHandler] = {}
    for method in service.methods.values():
        if method.name not in service_descriptor.methods_by_name:
            raise RuntimeError(f"Method '{method.name}' not found")
        method_descriptor = service_descriptor.methods_by_name[method.name]
        input_cls = message_factory.GetMessageClass(method_descriptor.input_type)
        output_cls = message_factory.GetMessageClass(method_descriptor.output_type)

        effective_timeout: float | None
        if method.timeout is not None:
            effective_timeout = method.timeout
        elif service.timeout is not None:
            effective_timeout = service.timeout
        else:
            effective_timeout = default_timeout

        if method.is_response_iterable:
            rpc_method: Any = method.__call__
            for middleware in reversed(server_streaming_middlewares):
                rpc_method = functools.partial(middleware, rpc_method)

            async def _stream_handler(
                request: Any,
                context: Any,
                _rpc_method: Any = rpc_method,
                _method: MethodType = method,
                _md: Any = method_descriptor,
                _timeout: float | None = effective_timeout,
            ) -> AsyncGenerator[Any, None]:
                srv_context = ServiceContext(context, _method, _md, timeout=_timeout)
                async for response in _rpc_method(request, srv_context):
                    yield response

            if method.is_request_iterable:
                handler = grpc.stream_stream_rpc_method_handler(
                    _stream_handler,
                    request_deserializer=input_cls.FromString,
                    response_serializer=output_cls.SerializeToString,
                )
            else:
                handler = grpc.unary_stream_rpc_method_handler(
                    _stream_handler,
                    request_deserializer=input_cls.FromString,
                    response_serializer=output_cls.SerializeToString,
                )
        else:
            rpc_method = method.__call__
            for middleware in reversed(middlewares):
                rpc_method = functools.partial(middleware, rpc_method)

            async def _unary_handler(
                request: Any,
                context: Any,
                _rpc_method: Any = rpc_method,
                _method: MethodType = method,
                _md: Any = method_descriptor,
                _timeout: float | None = effective_timeout,
            ) -> Any:
                srv_context = ServiceContext(context, _method, _md, timeout=_timeout)
                return await _rpc_method(request, srv_context)

            if method.is_request_iterable:
                handler = grpc.stream_unary_rpc_method_handler(
                    _unary_handler,
                    request_deserializer=input_cls.FromString,
                    response_serializer=output_cls.SerializeToString,
                )
            else:
                handler = grpc.unary_unary_rpc_method_handler(
                    _unary_handler,
                    request_deserializer=input_cls.FromString,
                    response_serializer=output_cls.SerializeToString,
                )

        rpc_method_handlers[method.name] = handler

    generic_handler = grpc.method_handlers_generic_handler(
        service_descriptor.full_name, rpc_method_handlers
    )
    server.add_generic_rpc_handlers((generic_handler,))
    logger.info(f"{service} bind_to_server success")
    return BoundService(
        service=service,
        pb_full_name=service_descriptor.full_name,
        servicer_class=None,
        servicer_instance=generic_handler,
        descriptor_pool=pool,
        service_descriptor=service_descriptor,
    )


class BaseService(ABC):
    """Base class for all gRPC services"""

    def __init__(self, name: str, timeout: Optional[float] = None):
        """
        Args:
            name: your grpc service name.
            timeout: default timeout in seconds for all methods in this service.
        """
        _validate_timeout(timeout)
        self.name: str = name
        self.methods: Dict[str, MethodType] = {}
        self.timeout: Optional[float] = timeout

    @abstractmethod
    def import_pb_modules(self) -> tuple[Any, Any]:
        """Import or return pb2 and pb2_grpc modules"""
        pass

    @property
    def interface_name(self) -> str:
        return f"{self.name}Servicer"

    @property
    @abstractmethod
    def full_name(self) -> str:
        """Return the unique identifier of the service"""
        pass

    def __str__(self) -> str:
        return f"{self.__class__.__name__}(name={self.full_name})"

    def copy(self) -> "BaseService":
        return self.__class__(self.name, timeout=self.timeout)

    def add_method(
        self,
        endpoint: Callable[..., Any],
        *,
        name: Optional[str] = None,
        method_class: Type[MethodType] = UnaryUnaryMethod,
        **kwargs: Any,
    ) -> MethodType:
        method = method_class(name=name, endpoint=endpoint, **kwargs)
        self.methods[method.name] = method
        return method

    def unary_unary(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[T], R]], Callable[[T], R]]:
        def decorator(endpoint: Callable[[T], R]) -> Callable[[T], R]:
            self.add_method(
                name=name,
                endpoint=endpoint,
                method_class=UnaryUnaryMethod,
                request_model=request_model,
                response_model=response_model,
                description=description,
                timeout=timeout,
            )
            return endpoint

        return decorator

    def unary_stream(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[T], AsyncIterator[R]]], Callable[[T], AsyncIterator[R]]]:
        def decorator(
            endpoint: Callable[[T], AsyncIterator[R]],
        ) -> Callable[[T], AsyncIterator[R]]:
            self.add_method(
                name=name,
                endpoint=endpoint,
                method_class=UnaryStreamMethod,
                request_model=request_model,
                response_model=response_model,
                description=description,
                timeout=timeout,
            )
            return endpoint

        return decorator

    def stream_unary(
        self,
        name: Optional[str] = None,
        *,
        request_model: Optional[Type[BaseModel]] = None,
        response_model: Optional[Type[BaseModel]] = None,
        description: str = "",
        timeout: Optional[float] = None,
    ) -> Callable[[Callable[[AsyncIterator[T]], R]], Callable[[AsyncIterator[T]], R]]:
        def decorator(
            endpoint: Callable[[AsyncIterator[T]], R],
        ) -> Callable[[AsyncIterator[T]], R]:
            self.add_method(
                name=name,
                endpoint=endpoint,
                method_class=StreamUnaryMethod,
                request_model=request_model,
                response_model=response_model,
                description=description,
                timeout=timeout,
            )
            return endpoint

        return decorator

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
        def decorator(
            endpoint: Callable[[AsyncIterator[T]], AsyncIterator[R]],
        ) -> Callable[[AsyncIterator[T]], AsyncIterator[R]]:
            self.add_method(
                name=name,
                endpoint=endpoint,
                method_class=StreamStreamMethod,
                request_model=request_model,
                response_model=response_model,
                description=description,
                timeout=timeout,
            )
            return endpoint

        return decorator

    def bind_to_server(
        self,
        server: Any,
        middlewares: list[Callable[..., Any]] | None = None,
        server_streaming_middlewares: list[Callable[..., Any]] | None = None,
        default_timeout: float | None = None,
        *,
        descriptor_pool: DescriptorPool | None = None,
    ) -> BoundService | None:
        _middlewares = middlewares or []
        _server_streaming_middlewares = server_streaming_middlewares or []
        if not self.methods:
            logger.info(f"{self} bind_to_server [Ignored] -> no methods")
            return None

        pb2, pb2_grpc = self.import_pb_modules()
        service_descriptor = pb2.DESCRIPTOR.services_by_name[self.name]
        pb_full_name = service_descriptor.full_name
        interface_class = getattr(pb2_grpc, self.interface_name)
        if descriptor_pool is not None:
            seed_file_descriptor(descriptor_pool, pb2.DESCRIPTOR)

        resolved_timeouts: dict[str, float | None] = {}
        for method_name, method in self.methods.items():
            if method.timeout is not None:
                resolved_timeouts[method_name] = method.timeout
            elif self.timeout is not None:
                resolved_timeouts[method_name] = self.timeout
            else:
                resolved_timeouts[method_name] = default_timeout

        servicer_class = make_grpc_service_from_methods(
            pb2,
            self.name,
            interface_class,
            self.methods,
            _middlewares,
            _server_streaming_middlewares,
            resolved_timeouts=resolved_timeouts,
        )
        servicer_instance = servicer_class()
        pb2_grpc_add_func = getattr(pb2_grpc, f"add_{self.interface_name}_to_server")
        pb2_grpc_add_func(servicer_instance, server)
        logger.info(f"{self} bind_to_server success")
        return BoundService(
            service=self,
            pb_full_name=pb_full_name,
            servicer_class=servicer_class,
            servicer_instance=servicer_instance,
            descriptor_pool=descriptor_pool or pb2.DESCRIPTOR.pool,
            service_descriptor=service_descriptor,
        )

    def add_to_server(
        self,
        server: Any,
        middlewares: list[Callable[..., Any]] | None = None,
        server_streaming_middlewares: list[Callable[..., Any]] | None = None,
        default_timeout: float | None = None,
    ) -> BoundService | None:
        return self.bind_to_server(
            server,
            middlewares=middlewares,
            server_streaming_middlewares=server_streaming_middlewares,
            default_timeout=default_timeout,
        )

    def get_pb_full_name(self) -> str:
        pb2, _ = self.import_pb_modules()
        return pb2.DESCRIPTOR.services_by_name[self.name].full_name


class Service(BaseService):
    """Service implementation using proto file"""

    def __init__(self, name: str, proto: str = "", timeout: Optional[float] = None):
        """
        Args:
            name: your grpc service name.
            proto: grpc proto file path.
            timeout: default timeout in seconds for all methods in this service.
        """
        super().__init__(name, timeout=timeout)
        if proto and not proto.endswith(".proto"):
            raise ValueError("Service proto must end with '.proto'")
        self.proto: str = proto

    def import_pb_modules(self) -> tuple[Any, Any]:
        return import_proto_file(Path(self.proto))

    @property
    def full_name(self) -> str:
        return f"{self.proto}:{self.name}"

    def copy(self) -> "Service":
        return self.__class__(self.name, self.proto, timeout=self.timeout)

    def get_pb_full_name(self) -> str:
        proto_path = Path(self.proto or f"{self.name}.proto")
        package = proto_path.stem
        return f"{package}.{self.name}" if package else self.name

    def bind_to_server(
        self,
        server: Any,
        middlewares: list[Callable[..., Any]] | None = None,
        server_streaming_middlewares: list[Callable[..., Any]] | None = None,
        default_timeout: float | None = None,
        *,
        descriptor_pool: DescriptorPool | None = None,
        type_mapping: dict[type, Any] | None = None,
        strict_field_numbers: bool = False,
    ) -> BoundService | None:
        if not self.methods:
            logger.info(f"{self} bind_to_server [Ignored] -> no methods")
            return None

        proto_path = Path(self.proto or f"{self.name}.proto")
        file_schema = (
            SchemaBuilder(
                package=proto_path.stem,
                file_name=self.proto or proto_path.name,
                type_mapping=type_mapping,
                strict_field_numbers=strict_field_numbers,
            )
            .add_service(self)
            .build()
        )
        pool = descriptor_pool or DescriptorPool()
        fd = register_file_schema(pool, file_schema)
        service_descriptor = fd.services_by_name[self.name]
        return bind_service_with_descriptor(
            self,
            server,
            service_descriptor,
            pool,
            middlewares or [],
            server_streaming_middlewares or [],
            default_timeout=default_timeout,
        )


class Pb2Service(BaseService):
    """Service implementation using pb2 modules"""

    def __init__(
        self,
        name: str,
        pb2_module: Any,
        pb2_grpc_module: Any,
        timeout: Optional[float] = None,
    ):
        """
        Args:
            name: your grpc service name
            pb2_module: the pb2 module containing your service definitions
            pb2_grpc_module: the pb2_grpc module containing your service implementations
            timeout: default timeout in seconds for all methods in this service.
        """
        super().__init__(name, timeout=timeout)
        self.pb2_module = pb2_module
        self.pb2_grpc_module = pb2_grpc_module

    def import_pb_modules(self) -> tuple[Any, Any]:
        return self.pb2_module, self.pb2_grpc_module

    @property
    def full_name(self) -> str:
        return f"{self.pb2_module.__name__}:{self.name}"

    def copy(self) -> "Pb2Service":
        return self.__class__(
            self.name, self.pb2_module, self.pb2_grpc_module, timeout=self.timeout
        )


def make_grpc_service_from_methods(
    pb2: Any,
    service_name: str,
    interface_class: type,
    methods: Dict[str, MethodType],
    middlewares: list[Callable[..., Any]],
    server_streaming_middlewares: list[Callable[..., Any]],
    resolved_timeouts: dict[str, float | None] | None = None,
) -> type:
    def create_method(method: MethodType) -> Any:
        if method.name not in service_descriptor.methods_by_name:
            raise RuntimeError(f"Method '{method.name}' not found")
        method_descriptor = service_descriptor.methods_by_name[method.name]
        effective_timeout = (
            resolved_timeouts.get(method.name, method.timeout)
            if resolved_timeouts is not None
            else method.timeout
        )
        if method.is_response_iterable:
            rpc_method: Any = method.__call__
            for middleware in reversed(server_streaming_middlewares):
                rpc_method = functools.partial(middleware, rpc_method)

            async def service_iterable_method(
                self: Any, request: Any, context: Any
            ) -> AsyncGenerator[Any, None]:
                srv_context = ServiceContext(
                    context, method, method_descriptor, timeout=effective_timeout
                )
                async for response in rpc_method(request, srv_context):
                    yield response

            service_iterable_method.__name__ = method.name
            return service_iterable_method
        else:
            rpc_method = method.__call__
            for middleware in reversed(middlewares):
                rpc_method = functools.partial(middleware, rpc_method)

            async def service_method(self: Any, request: Any, context: Any) -> Any:
                srv_context = ServiceContext(
                    context, method, method_descriptor, timeout=effective_timeout
                )
                return await rpc_method(request, srv_context)

            service_method.__name__ = method.name
            return service_method

    service_descriptor = pb2.DESCRIPTOR.services_by_name[service_name]
    return type(
        service_name,
        (interface_class,),
        {name: create_method(method) for name, method in methods.items()},
    )
