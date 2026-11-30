# Overview

FastGRPC is a production-grade async gRPC framework for Python 3.10+ designed with a FastAPI-like developer experience.

## Features

- **Fast to code**: FastAPI-like decorators, `Service` routers, `lifespan` hooks, and `GRPCError` exceptions.
- **Pure async runtime**: Built on `grpc.aio` with real cancellable `asyncio.wait_for` server + client deadline enforcement.
- **Zero-disk in-memory descriptors**: Compiles Pydantic v2 models into isolated `DescriptorPool`s at runtime — no `protoc` subprocess or `.proto` files required in production containers.
- **Schema evolution**: Explicit `ProtoField(n)` numbering, `__proto_reserved__`, `strict_field_numbers`, `Optional` (`proto3 optional`), `Union` (`oneof`), `Timestamp`, and recursive models.
- **Production observability**: Unified middleware across all 4 RPC modes, native `grpc.aio.ServerInterceptor` support, async `grpc.health.v1.Health` with graceful drain, stdlib `logging`, and redacting `AccessLogMiddleware`.
- **Standalone client generation**: Generate single-file async or sync Python clients with HTTP/2 channel reuse via `fast-grpc client generate` or `app.export_client()`.

## Installation

Requires Python 3.10+

```shell
pip install python-fast-grpc

# Optional: protoc compilation & --proto client generation
pip install "python-fast-grpc[tools]"
```

## Quick Start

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
    return HelloReply(message=f"Greeter SayHello {request.name}")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=50051, health_check=True, graceful_timeout=30.0)
```

Use `ServiceContext`:

```python
from fast_grpc import ServiceContext


@app.unary_unary()
async def unary_unary(request: HelloRequest, context: ServiceContext) -> HelloReply:
    print(context.metadata, context.peer())
    return HelloReply(message=f"Hello {request.name}")
```

## Schema Evolution (Optional `ProtoField`)

Field numbers are auto-assigned (`1, 2, ...`) by default. For production schemas that evolve over time, pin explicit field numbers with `ProtoField(n)` and `__proto_reserved__` (optionally enforced via `FastGRPC(..., strict_field_numbers=True)`):

```python
from typing import Annotated
from pydantic import BaseModel
from fast_grpc import ProtoField, Timestamp


class User(BaseModel):
    __proto_reserved__ = (2, "legacy_nick")

    id: Annotated[str, ProtoField(1)]
    email: Annotated[str | None, ProtoField(3)] = None
    created_at: Annotated[Timestamp, ProtoField(4)]
```

## Streaming Methods

### Unary-Unary
```python
@app.unary_unary()
async def unary_unary(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Hello {request.name}")
```

### Stream-Unary
```python
from typing import AsyncIterator


@app.stream_unary()
async def stream_unary(request: AsyncIterator[HelloRequest]) -> HelloReply:
    names = [message.name async for message in request]
    return HelloReply(message="SayHello: " + " ".join(names))
```

### Unary-Stream
```python
@app.unary_stream()
async def unary_stream(request: HelloRequest) -> AsyncIterator[HelloReply]:
    for i in range(3):
        yield HelloReply(message=f"SayHello: {request.name} {i}")
```

### Stream-Stream
```python
@app.stream_stream()
async def stream_stream(
    request: AsyncIterator[HelloRequest],
) -> AsyncIterator[HelloReply]:
    async for message in request:
        yield HelloReply(message=f"SayHello: {message.name}")
```

## Unified Middleware & Exception Handlers

One middleware covers all 4 RPC modes (both unary and streaming), and can be attached at either `FastGRPC` app scope or `Service` scope:

```python
import grpc
from fast_grpc import GRPCError, ServiceContext


@app.middleware()
async def auth_middleware(call_next, request, context: ServiceContext):
    if "authorization" not in context.metadata:
        raise GRPCError(grpc.StatusCode.UNAUTHENTICATED, "missing token")
    return await call_next(request, context)
```

## `Service` & `Pb2Service`

```python
from fast_grpc import Pb2Service, Service

srv = Service(name="Greeter", proto="greeter.proto", timeout=10.0)


@srv.unary_unary()
async def say_again(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Greeter SayAgain {request.name}")


# Or use precompiled *_pb2.py / *_pb2_grpc.py modules:
import greeter_pb2
import greeter_pb2_grpc

pb2_srv = Pb2Service("Greeter", pb2_module=greeter_pb2, pb2_grpc_module=greeter_pb2_grpc)
```

## Generate Standalone Python Clients & Export Protos

```shell
# Export standalone async client directly from your app (zero protoc needed)
fast-grpc client generate myapp:app -o ./greeter_client.py

# Export .proto schema files (enforce explicit ProtoField numbers in CI)
fast-grpc proto export myapp:app -o ./protos --strict-numbers

# Compile *_pb2.py / *_pb2_grpc.py stubs (requires python-fast-grpc[tools])
fast-grpc proto compile myapp:app -o ./protos --python-out ./gen --mypy
```

Or from Python:

```python
app.export_client("./sdk", is_async=True)
app.export_proto("./protos")
```
