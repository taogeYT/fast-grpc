# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Setup
make install              # poetry install + pre-commit hooks

# Lint & format
make lint                 # ruff check + ruff format --check + mypy fast_grpc
make format               # ruff check --fix + ruff format

# Test (pytest-asyncio with asyncio_mode=auto — no @pytest.mark.asyncio needed)
poetry run pytest tests -v
poetry run pytest tests -v -k "test_name_pattern"

# CLI
poetry run fast-grpc proto export pkg.mod:app -o ./protos --strict-numbers
poetry run fast-grpc proto compile pkg.mod:app -o ./protos --python-out ./gen --mypy
poetry run fast-grpc client generate pkg.mod:app -o ./client.py --async

# Build
poetry build
```

## Architecture

FastGRPC `1.0` is a pure-async, decorator-driven gRPC framework for Python `3.10+` patterned after FastAPI. Core runtime dependencies are minimal (`protobuf`, `grpcio`, `grpcio-reflection`, `grpcio-health-checking`, `pydantic`); `grpcio-tools` is optional under `[tools]`.

The runtime flow (zero disk writes, zero `protoc` at runtime):

1. **Define** — Users decorate async functions/generators with `@app.unary_unary()` (or `unary_stream`/`stream_unary`/`stream_stream`) or on modular `Service` / `Pb2Service` instances, using Pydantic v2 models with optional explicit `ProtoField(n)` numbers and `__proto_reserved__`.
2. **Schema IR (`schema.py`)** — `SchemaBuilder` introspects Pydantic models and services into frozen `FileSchema` IR (supporting explicit field numbers, `reserved`, `strict_field_numbers`, recursive models, `X | None` → `proto3 optional`, `Union` → `oneof`, `Timestamp`, map/enum/collision validation).
3. **In-Memory Descriptors (`descriptor.py`)** — `register_file_schema()` compiles `FileSchema` directly into `FileDescriptorProto` in a per-binding isolated `DescriptorPool`, seeding well-known types, `Pb2Service` descriptors, `Health`, and `Reflection` descriptors.
4. **Stateless Binding (`service.py`)** — `bind_service_with_descriptor()` wires endpoints through the unified middleware onion into `grpc.method_handlers_generic_handler` (returning frozen `BoundService` records without mutating `Service` or `BaseMethod`), while `codec.py` handles native `FieldDescriptor`-driven Protobuf ↔ Pydantic conversion.
5. **Server Runner (`server.py` + `health.py`)** — `ServerRunner` orchestrates `lifespan`, `grpc.aio.Server` options/interceptors, TLS/mTLS, port-bind verification (`0` → `RuntimeError`), async `HealthManager` (`grpc_health.v1.health.aio.HealthServicer` with `""` overall status and graceful drain), `grpc_reflection.v1alpha` on the shared isolated `DescriptorPool`, and `SIGTERM`/`SIGINT` cleanup.

Key modules:

- **`app.py`** — `FastGRPC`: declarative app assembly (`lifespan`, `state`, `debug`, `access_log`, `strict_field_numbers`), delegated route decorators, non-mutating `add_service()`, stateless `add_to_server() -> list[BoundService]`, `add_interceptor()`, build-time `build_schemas()`/`export_proto()`/`compile_proto()`/`generate_client()`/`export_client()`, and `run()` (`asyncio.run`) / `run_async()` facades over `ServerRunner`.
- **`server.py`** — `ServerConfig` (validated dataclass) and `ServerRunner` (async context manager + `start()`/`stop()`/`serve()`).
- **`health.py`** — `HealthManager` wrapping `grpc_health.v1.health.aio.HealthServicer` (`""` + per-service status, `mark_all_not_serving`, `mark_all_serving`, `enter_graceful_shutdown`).
- **`service.py`** — `BaseService`, `Service`, `Pb2Service`, `BoundService`, `BaseMethod` subclasses (registration-time async/timeout/model checks, cancellable `asyncio.wait_for` + `min(server_timeout, client_deadline)` + generator `aclose()`, `ResponseValidationError` wrapping), service-level middlewares & exception handlers.
- **`context.py`** — `ServiceContext`: `message_factory.GetMessageClass`, `time.monotonic()`, `elapsed_seconds`/`elapsed_time`, `state`, `status_code`/`status_details`, `full_method_name`, cached `metadata`/`metadata_all`/`get_metadata()`, and `grpc.aio.ServicerContext` delegations.
- **`exceptions.py`** — `GRPCError`, `ResponseValidationError`, `ExceptionHandler`.
- **`middleware.py`** — Unified `BaseMiddleware`, `ExceptionMiddleware` (Service MRO → App MRO → built-in defaults for `GRPCError`, `ResponseValidationError`, request `ValidationError` → `INVALID_ARGUMENT`, downstream `grpc.RpcError`, masked `INTERNAL` unless `debug=True`), and `AccessLogMiddleware` (stdlib `logging`, metadata-only default, optional recursive `format_redacted_message`).
- **`schema.py` / `descriptor.py` / `codec.py` / `types.py`** — Unified Schema IR, in-memory `FileDescriptorProto` compiler, native `FieldDescriptor` Protobuf ↔ Pydantic codec, and type annotations (`ProtoField`, `ProtoTag`, `Timestamp`, `Uint32/64`, `Int32/64`, `Sint32/64`, `Float`, `Double`, `Empty`).
- **`client.py` / `client_gen.py` / `proto.py` / `cli.py`** — Reusable HTTP/2 `BaseAsyncClient` / `BaseSyncClient` (`ClientConfig`, `load_descriptor_pool`), single-file self-contained `ClientGenerator` (embedded zlib+base64 `FileDescriptorSet`), `.proto` text renderer + `ProtoBuilder`/`ClientBuilder` facades, and stdlib `argparse` CLI (`fast-grpc proto|client`).
- **`utils.py`** — Naming helpers, `get_typed_signature` (stdlib `get_type_hints`), single-file `protoc_compile`, `import_proto_file`, and re-exported `codec` functions.

## Service Keying & Merging

Services are keyed by `full_name`: `"{proto}:{name}"` for `Service`, `"{pb2_module.__name__}:{name}"` for `Pb2Service`. `add_service()` never mutates the caller's service; merging into an existing `full_name` merges methods, appends non-duplicate middlewares, updates exception handlers, and raises `ValueError` on conflicting non-`None` service timeouts.

## Middleware Onion & Logging

All middlewares use one unified signature covering all 4 RPC modes:
`async def mw(call_next, request, context: ServiceContext)` — `await call_next(request, context)` returns `Message` for unary responses and `AsyncIterator[Message]` for server-streaming responses.

Execution order per service:
`ServerInterceptor → AccessLogMiddleware → ExceptionMiddleware → App Middlewares → Service Middlewares → Method`.

Logging uses Python stdlib `logging` (`"fast_grpc"` package logger has `NullHandler`; sub-loggers `fast_grpc.access`, `fast_grpc.error`, `fast_grpc.server`, `fast_grpc.service`, `fast_grpc.app`, `fast_grpc.utils`).

## CI

GitHub Actions (`.github/workflows/compatibility.yml`) runs across Python `3.10`, `3.11`, and `3.12`, executing `ruff check`, `ruff format --check`, `mypy fast_grpc`, and `pytest tests -v` (including real `grpc.aio.server()` E2E tests in `tests/test_e2e.py`).
