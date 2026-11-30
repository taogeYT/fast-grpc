"""Full FastGRPC 1.0 production example.

Demonstrates:
- Standard library `logging` + redacting `AccessLogMiddleware`
- `lifespan` startup/shutdown hooks with `app.state`
- Strict explicit `ProtoField` numbering & `__proto_reserved__`
- Unified `@app.middleware()` covering unary & streaming RPCs
- Service-scoped `@service.middleware()` and `@app.exception_handler()`
- First-class `GRPCError` with trailing metadata
- Native `grpc.aio.ServerInterceptor` passthrough
- `ServerConfig` with async gRPC Health Checking, reflection, and graceful drain

Run server:
    poetry run python examples/production_app.py

Generate standalone async client:
    poetry run fast-grpc client generate examples.production_app:app -o ./sdk --async
"""

import logging
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator

import grpc
from pydantic import BaseModel

from fast_grpc import (
    AccessLogMiddleware,
    FastGRPC,
    GRPCError,
    ProtoField,
    ServerConfig,
    Service,
    ServiceContext,
)


class ItemNotFoundError(Exception):
    pass


class LoginRequest(BaseModel):
    username: Annotated[str, ProtoField(1)]
    password: Annotated[str, ProtoField(2)]  # automatically redacted in access logs


class ItemRequest(BaseModel):
    item_id: Annotated[str, ProtoField(1)]


class ItemReply(BaseModel):
    __proto_reserved__ = (2, "deprecated_code")

    item_id: Annotated[str, ProtoField(1)]
    title: Annotated[str, ProtoField(3)]
    owner: Annotated[str, ProtoField(4)]


class RequestIdInterceptor(grpc.aio.ServerInterceptor):
    """Native gRPC transport-level interceptor (compatible with OpenTelemetry, etc.)."""

    async def intercept_service(self, continuation, handler_call_details):
        return await continuation(handler_call_details)


@asynccontextmanager
async def lifespan(application: FastGRPC):
    application.state.items = {"1": "FastGRPC Handbook", "2": "gRPC in Production"}
    try:
        yield
    finally:
        application.state.items.clear()


app = FastGRPC(
    name="Catalog",
    proto="catalog.proto",
    timeout=10.0,
    lifespan=lifespan,
    strict_field_numbers=True,
    debug=False,
    access_log=AccessLogMiddleware(log_payload=True),
)
app.add_interceptor(RequestIdInterceptor())


@app.middleware()
async def auth_middleware(call_next, request, context: ServiceContext):
    if context.metadata.get("authorization") != "Bearer demo-token":
        raise GRPCError(grpc.StatusCode.UNAUTHENTICATED, "missing or invalid token")
    context.state.user = "alice"
    return await call_next(request, context)


@app.exception_handler(ItemNotFoundError)
async def handle_item_not_found(exc: ItemNotFoundError, context: ServiceContext):
    return GRPCError(
        grpc.StatusCode.NOT_FOUND,
        str(exc),
        trailing_metadata=[("x-error-type", "ITEM_NOT_FOUND")],
    )


@app.unary_unary(timeout=3.0)
async def get_item(request: ItemRequest, context: ServiceContext) -> ItemReply:
    title = app.state.items.get(request.item_id)
    if title is None:
        raise ItemNotFoundError(f"Item '{request.item_id}' not found")
    return ItemReply(item_id=request.item_id, title=title, owner=context.state.user)


@app.unary_stream()
async def list_items(
    request: LoginRequest, context: ServiceContext
) -> AsyncIterator[ItemReply]:
    for item_id, title in app.state.items.items():
        yield ItemReply(item_id=item_id, title=title, owner=context.state.user)


# Service-scoped middleware example (requires additional x-admin header)
admin_svc = Service(name="CatalogAdmin", proto="catalog.proto", timeout=5.0)


@admin_svc.middleware()
async def require_admin(call_next, request, context: ServiceContext):
    if context.metadata.get("x-admin") != "true":
        raise GRPCError(grpc.StatusCode.PERMISSION_DENIED, "admin privilege required")
    return await call_next(request, context)


@admin_svc.unary_unary()
async def delete_item(request: ItemRequest, context: ServiceContext) -> ItemReply:
    title = app.state.items.pop(request.item_id, None)
    if title is None:
        raise ItemNotFoundError(f"Item '{request.item_id}' not found")
    return ItemReply(item_id=request.item_id, title=title, owner=context.state.user)


app.add_service(admin_svc)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app.run(
        config=ServerConfig(
            host="127.0.0.1",
            port=50051,
            health_check=True,
            reflection_enable=True,
            graceful_drain_delay=1.0,
            graceful_timeout=10.0,
        )
    )
