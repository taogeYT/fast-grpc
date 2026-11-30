# FastGRPC

🚀 Build production-grade gRPC services in Python 3.10+ as easily as FastAPI.

## Features

- **FastAPI-style API**: Pure async decorators (`@app.unary_unary()`, `unary_stream`, `stream_unary`, `stream_stream`), modular `Service` routers, `lifespan` hooks, and Pydantic v2 models.
- **Zero-Disk In-Memory Runtime**: Compiles Pydantic models directly into in-memory `FileDescriptorProto`s in isolated `DescriptorPool`s — no `.proto` disk writes, no `protoc` subprocesses, and no `grpcio-tools` required in production containers.
- **Schema Evolution & Native Codec**: Explicit `ProtoField(n)` numbers, `__proto_reserved__`, `strict_field_numbers`, recursive models, `Optional` (`proto3 optional`), `Union` (`oneof`), `Timestamp`, raw `bytes`, `UUID`, and `IntEnum` via a direct `FieldDescriptor` codec.
- **Production Runtime**: Async `grpc.health.v1.Health` (`HealthManager` with overall `""` status and graceful drain), `grpc_reflection.v1alpha`, TLS/mTLS, `lifespan`, and cancellable `asyncio.wait_for` server + client deadline enforcement.
- **Unified Middleware & Error Mapping**: Single middleware signature across all 4 RPC modes (app & service scope), native `grpc.aio.ServerInterceptor` passthrough, `GRPCError` + `@exception_handler`, stdlib `logging`, and redacting `AccessLogMiddleware`.
- **Self-Contained Client Generator & CLI**: Generate standalone single-file async/sync Python clients with HTTP/2 channel reuse, TLS/mTLS, and all 4 streaming modes (`fast-grpc client generate` / `fast-grpc proto export|compile`).

## Installation

Requires Python 3.10+

```shell
pip install python-fast-grpc

# Optional: include grpcio-tools for protoc compilation / --proto client generation
pip install "python-fast-grpc[tools]"
```

## Quick Start

Define and run a gRPC service (zero `.proto` compilation or explicit field numbers needed):

```python
from pydantic import BaseModel
from fast_grpc import FastGRPC

app = FastGRPC(name="Greeter", proto="greeter.proto")


class HelloRequest(BaseModel):
    name: str


class HelloReply(BaseModel):
    message: str


@app.unary_unary(timeout=5.0)
async def say_hello(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Hello {request.name}")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=50051, health_check=True, graceful_timeout=30.0)
```

Generate a standalone async client (no `protoc` or `.proto` files required at runtime):

```shell
fast-grpc client generate myapp:app -o greeter_client.py
```

```python
import asyncio
from greeter_client import GreeterClient, HelloRequest


async def main() -> None:
    async with GreeterClient("127.0.0.1:50051") as client:
        reply = await client.SayHello(HelloRequest(name="FastGRPC"), timeout=2.0)
        print(reply.message)


asyncio.run(main())
```

## Schema Evolution (Optional Explicit Field Numbers)

By default, FastGRPC assigns protobuf field numbers sequentially (`1, 2, ...`). For long-lived production APIs that must stay wire-compatible when fields are reordered or removed, pin field numbers with `ProtoField(n)` and `__proto_reserved__` (and optionally enforce them with `strict_field_numbers=True` or `--strict-numbers`):

```python
from typing import Annotated
from pydantic import BaseModel
from fast_grpc import FastGRPC, ProtoField, Timestamp

app = FastGRPC(name="Users", proto="users.proto", strict_field_numbers=True)


class User(BaseModel):
    __proto_reserved__ = (2, "legacy_nick")

    id: Annotated[str, ProtoField(1)]
    email: Annotated[str | None, ProtoField(3)] = None
    created_at: Annotated[Timestamp, ProtoField(4)]
```

## Unified Middleware, Interceptors & Error Handling

A single middleware covers all 4 RPC modes (unary and streaming):

```python
import grpc
from fast_grpc import AccessLogMiddleware, FastGRPC, GRPCError, ServiceContext

app = FastGRPC(
    name="Orders",
    proto="orders.proto",
    access_log=AccessLogMiddleware(log_payload=False),  # metadata-only by default
    debug=False,  # hides unhandled exception trace details from clients
)


@app.middleware()
async def auth_middleware(call_next, request, context: ServiceContext):
    if context.metadata.get("authorization") != "Bearer secret":
        raise GRPCError(grpc.StatusCode.UNAUTHENTICATED, "missing or invalid token")
    context.state.user = "alice"
    return await call_next(request, context)


class OrderNotFound(Exception):
    pass


@app.exception_handler(OrderNotFound)
async def handle_not_found(exc: OrderNotFound, context: ServiceContext):
    return GRPCError(grpc.StatusCode.NOT_FOUND, str(exc))
```

Native `grpc.aio.ServerInterceptor`s (such as OpenTelemetry) integrate directly via `app.add_interceptor(interceptor)` or `ServerConfig(interceptors=[...])`.

## Modular `Service` & `Pb2Service`

```python
from fast_grpc import Pb2Service, Service

# Code-first modular service with its own timeout & middleware
admin = Service(name="Admin", proto="admin.proto", timeout=10.0)


@admin.middleware()
async def require_admin(call_next, request, context):
    return await call_next(request, context)


# Proto-first service backed by precompiled *_pb2.py / *_pb2_grpc.py
import greeter_pb2
import greeter_pb2_grpc

legacy = Pb2Service("Greeter", pb2_module=greeter_pb2, pb2_grpc_module=greeter_pb2_grpc)
```

## Production Server Lifecycle (`lifespan`, TLS/mTLS, Health & Graceful Drain)

```python
from contextlib import asynccontextmanager
from fast_grpc import FastGRPC, ServerConfig


@asynccontextmanager
async def lifespan(app: FastGRPC):
    app.state.db = await connect_db()
    try:
        yield
    finally:
        await app.state.db.close()


app = FastGRPC(name="Prod", proto="prod.proto", lifespan=lifespan, timeout=30.0)

if __name__ == "__main__":
    app.run(
        config=ServerConfig(
            host="0.0.0.0",
            port=50051,
            ssl_certificate_chain="server.crt",
            ssl_private_key="server.key",
            ca_certificate="ca.crt",  # enables mTLS
            health_check=True,
            graceful_drain_delay=5.0,
            graceful_timeout=30.0,
        )
    )
```

## Build-Time CLI

```shell
# Export .proto files from your app
fast-grpc proto export myapp:app -o ./protos --strict-numbers

# Export and compile *_pb2.py / *_pb2_grpc.py (requires python-fast-grpc[tools])
fast-grpc proto compile myapp:app -o ./protos --python-out ./gen --mypy

# Generate self-contained async or sync Python client from an app or .proto file
fast-grpc client generate myapp:app -o ./sdk --async
fast-grpc client generate --proto ./protos/greeter.proto -o ./sdk/greeter_client.py --sync
```

## Migrating from 0.3.x to 1.0

1. **Minimum versions**: Python `>=3.10` and `grpcio* >=1.60.0`. `grpcio-health-checking` is now a core dependency; `grpcio-tools` moved to the optional `[tools]` extra; `logzero` and `jinja2` have been removed.
2. **Pure in-memory runtime**: `auto_gen_proto`, `compile_proto`, `generate_mypy`, and `FastGRPC.setup()` were removed from `FastGRPC`. Use `app.export_proto()`, `app.compile_proto()`, or `fast-grpc proto export|compile` at build time.
3. **Unified middleware**: `is_server_streaming` was removed from `add_middleware()`/`middleware()`. All middlewares use `async def mw(call_next, request, context)` (returning `await call_next(request, context)`). `ServerErrorMiddleware` and `ServerStreamingErrorMiddleware` were replaced by `ExceptionMiddleware` and `AccessLogMiddleware`.
4. **Safer error & logging defaults**: Request `ValidationError` now returns `INVALID_ARGUMENT` (response validation failures return `INTERNAL`); downstream `grpc.RpcError` preserves non-`OK` status codes; unhandled exceptions return `"Internal server error"` unless `FastGRPC(debug=True)`; logging uses stdlib `logging` (`"fast_grpc"` logger with `NullHandler`).
5. **Reusable clients**: Generated clients inherit `BaseAsyncClient` or `BaseSyncClient` and reuse a single persistent HTTP/2 channel — use `async with` / `with` or call `close()`.
