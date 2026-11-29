# Stage 1 Design: Runtime Reliability & Core Foundation Hardening

Date: 2026-11-29
Status: Approved
Target Release Line: FastGRPC 1.0 (Stage 1 of 4)

## 1. Intent & Why

FastGRPC `0.3.4` validates the FastAPI-style gRPC developer experience, but an architectural audit revealed critical reliability gaps that prevent production adoption:

- **Health checking crashes at runtime**: `FastGRPC.run_async()` instantiates the generated stub base class `health_pb2_grpc.HealthServicer()` (which has no `.set()` method and returns `UNIMPLEMENTED`), omits the overall `""` status required by Kubernetes gRPC probes, and never flips to `NOT_SERVING` on shutdown.
- **Server-side timeout does not enforce execution time**: `UnaryUnaryMethod.__call__` only checks `elapsed_time` *before* awaiting the endpoint and never cancels slow handlers; `UnaryStreamMethod.__call__` cannot time out a stalled async generator; `Service.copy()` drops `self.timeout` when registering services via `add_service()`; `BaseService` decorators lack a `timeout` parameter.
- **Monolithic `FastGRPC` & leaky mutable state**: `FastGRPC` combines declarative routing, proto generation, TLS/port binding, reflection, health checking, and signal handling. `Service` stores a single mutable `grpc_servicer` slot, `add_to_server()` mutates `method.timeout` in place, `add_service()` mutates the caller's `service.proto`, `ProtoBuilder.__init__` mutates the global `PYTHON_TO_PROTOBUF_TYPES` dict, and startup re-imports compiled `pb2` modules up to 3 times.
- **Fragile lifecycle & private API coupling**: `run()` uses deprecated `asyncio.get_event_loop()`, ignores `add_insecure_port`/`add_secure_port` returning `0` on bind failure, has no `lifespan` hook or gRPC server options, and relies on private internals (`_concrete_class`, `pydantic._internal._typing_extra`, `grpc.aio._typing`).
- **Over-mocked tests**: Existing tests mock out `grpc_health`, `grpc.aio.Server`, and `elapsed_time`, letting all of the above reach `main` with a green test suite.

This document specifies **Stage 1** of the 4-stage roadmap toward a production-grade `1.0` framework: hardening runtime reliability, separating runtime responsibilities cleanly, removing private API dependencies, and establishing real end-to-end integration tests.

### Overall 4-Stage Roadmap Context
1. **Stage 1 (This Spec)**: Runtime reliability, server lifecycle decoupling, real timeout/health/TLS/lifespan, private API removal, real E2E tests.
2. **Stage 2 (Next)**: Build-time vs runtime decoupling (CLI / pure runtime loading), Protobuf schema evolution (explicit field numbers, `optional`, `X | None`, recursive models), and serialization symmetry (`datetime`/`UUID`/`bytes`).
3. **Stage 3**: Middleware & `grpc.aio.ServerInterceptor` unification, customizable exception-to-StatusCode mapping, service-level middleware, migration from `logzero` to stdlib `logging` with opt-in redacted access logs.
4. **Stage 4**: `ClientBuilder` overhaul (reusable channels, all 4 streaming modes, enum value & nested message fixes).

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Three-layer runtime separation**: Split declarative app definition (`FastGRPC`), server transport & lifecycle (`ServerConfig` / `ServerRunner` + `HealthManager`), and stateless service/method execution (`Service` / `BoundService` / `BaseMethod`).
2. **Production-grade server lifecycle**:
   - Working async gRPC Health Checking (`grpc_health.v1.health.aio.HealthServicer`), overall `""` + per-service status, programmatic status control, and K8s-safe graceful drain (`NOT_SERVING` → optional drain delay → `server.stop(graceful_timeout)`).
   - FastAPI-style `lifespan` async context manager for startup/shutdown resource management.
   - Server reflection via upstream `grpc_reflection.v1alpha` (automatically using its async servicer on `grpc.aio.Server`) and including `grpc.health.v1.Health` when health checking is enabled.
   - First-class gRPC server tuning (`options`, `interceptors`, `maximum_concurrent_rpcs`, `compression`), strict port-bind failure detection (`0` → `RuntimeError`), and `asyncio.run()`.
3. **Real, cancellable deadline enforcement**: Enforce `min(server_timeout, client_deadline)` across all 4 RPC modes using `asyncio.wait_for`, with proper async generator `aclose()` cleanup on timeout/cancellation, non-mutating `method > service > app` timeout resolution, and `Service.copy()` preservation.
4. **Zero global mutation & zero private third-party APIs**: Isolate `ProtoBuilder` type mappings, keep `Service` and `BaseMethod` stateless across bindings, remove `_concrete_class` and `pydantic._internal._typing_extra`, switch `ServiceContext` to `time.monotonic()` and fix metadata caching / multi-value access.
5. **Real E2E test suite & CI hygiene**: Verify real `grpc.aio.server()` + real gRPC client behavior across all Stage 1 features, and enforce lint (`ruff`), type checking (`mypy`), and tests across Python `3.10–3.12` in CI.

### Non-Goals (Deferred to Stages 2–4)
- Eliminating runtime `protoc_compile` or adding a build-time CLI (Stage 2).
- Explicit Protobuf field numbering, recursive Pydantic models, `X | None` union support, `datetime`/`UUID`/`bytes` `ParseDict` fixes, or `ClientBuilder` fixes (Stages 2 & 4).
- Redesigning unary/streaming middleware pipelines, replacing `ServerErrorMiddleware` exception mapping, or migrating off `logzero` (Stage 3).
- Adding synchronous (`def`) endpoint support or FastAPI-style `Depends()` dependency injection (FastGRPC remains pure async in Stage 1).

### Anti-Goals (What Would Make This a Failure)
- Keeping mock-only tests for health check, timeout, TLS, or graceful shutdown that hide real `grpc.aio` failures.
- Mutating caller-owned `Service` or `BaseMethod` objects during `add_service()` or `add_to_server()`, preventing safe reuse across servers/tests.
- Introducing breaking changes to common user ergonomics (`@app.unary_unary()`, `app.add_service()`, `app.run()`) without clear benefit.
- Silently swallowing port bind failures, negative timeouts, or synchronous endpoint registrations until runtime traffic arrives.

---

## 3. Constraints & Breaking Changes Policy

The user approved **Strategy A: disciplined breaking cleanup toward `1.0`**.

### Dependency & Version Baseline (Our Call, Confirmed)
- **Python**: `>=3.10` (drops EOL Python 3.9; enables stdlib `typing.get_args`/`get_origin` and `X | Y` annotations).
- **`grpcio`, `grpcio-tools`, `grpcio-reflection`, `grpcio-health-checking`**: `>=1.60.0`.
- **`grpcio-health-checking`**: Promoted from optional extra `[health]` to a core dependency (consistent with `grpcio-reflection`, tiny footprint, zero extra transitive deps; `health_check=True` works out of the box).
- **`protobuf`**: `>=4.21.1` (already guarantees `google.protobuf.message_factory.GetMessageClass`).

### Intentional 1.0 Breaking Changes in Stage 1
1. Minimum Python raised to `3.10+` and `grpcio` family to `>=1.60.0`.
2. `Service.grpc_servicer` mutable attribute removed; `Service.add_to_server()` / `FastGRPC.add_to_server()` return `BoundService` / `list[BoundService]` and can be called multiple times for different server instances.
3. Registering non-async endpoints (`def` on unary methods, coroutine functions on streaming methods) or non-positive timeouts (`<= 0`) now raises `TypeError` / `ValueError` immediately at registration/construction time.
4. `app.run()` / `ServerRunner` raises `RuntimeError` if `add_insecure_port` / `add_secure_port` returns `0`.
5. Removed unused, broken helper `fast_grpc.utils.await_sync_function`.
6. `ServiceContext` resolves protobuf classes via `google.protobuf.message_factory.GetMessageClass` (no longer reads private `_concrete_class`).

> **Note on Reflection (Our Call)**: Upstream Python `grpcio-reflection` (even on latest releases) only ships `grpc_reflection.v1alpha` (there is no `grpc_reflection.v1` module in the upstream Python package), and its `enable_server_reflection()` already detects `grpc.aio.Server` to mount `aio.ReflectionServicer`. FastGRPC therefore retains `grpc_reflection.v1alpha` rather than vendoring custom `v1` protos and a bespoke reflection servicer.

---

## 4. Approaches Considered

### Approach 1: In-Place Hardening
Keep all existing modules (`app.py`, `service.py`, `context.py`, `utils.py`) unchanged in structure and fix each bug in place.
- **Trade-offs**: Minimal diff initially, but leaves `FastGRPC` as a god object mixing routing, compilation, transport/TLS, health, and signals. Stages 2 and 3 would immediately have to refactor `app.py` and `service.py` again.

### Approach 2: Three-Layer Runtime Decoupling (Selected)
Separate runtime responsibilities into:
1. `FastGRPC` (`app.py`): Declarative app & service assembly, `lifespan`, stateless binding.
2. `ServerConfig` & `ServerRunner` (`server.py`) + `HealthManager` (`health.py`): Server construction, TLS, options, port binding, health, reflection, signal handling, and drain/shutdown orchestration.
3. `Service` / `BoundService` / `BaseMethod` (`service.py`) + `ServiceContext` (`context.py`): Shared routing declarations, immutable timeout resolution, real `asyncio.wait_for` cancellation, clean protobuf/monotonic/metadata context.
- **Trade-offs**: Adds two focused internal modules (`server.py`, `health.py`) and raises the dependency floor to Python `3.10+` / `grpcio >=1.60.0`, while keeping `app.run()` concise and giving Stages 2–4 clean extension boundaries without rework.

### Approach 3: Uvicorn-Style Split (Remove `app.run()`, Force External CLI Runner)
Strip `app.run()` completely and require a standalone CLI process runner from Stage 1, pulling Stage 2 CLI work forward.
- **Trade-offs**: Scope explodes across stages and sacrifices simple single-script `app.run()` ergonomics. Approach 2 keeps the door open to wrap `ServerRunner` with a CLI later at near-zero cost.

**Why Approach 2 won**: It resolves every Stage 1 production reliability defect while establishing clean architectural seams for Stages 2 and 3, without breaking FastGRPC's lightweight developer ergonomics.

---

## 5. Detailed Architecture Design

### 5.1 Architecture Overview

```text
User Code
  │
  ├── FastGRPC(name, proto, timeout, lifespan, ...)      [fast_grpc/app.py]
  │     ├── delegates decorators → self.service
  │     ├── add_service(svc)  (non-mutating copy & merge)
  │     ├── add_to_server(server) → list[BoundService]   (stateless, reusable)
  │     └── run() / run_async()  (convenience facade → ServerRunner)
  │
  ├── ServerRunner(app, config, server=None)             [fast_grpc/server.py]
  │     ├── ServerConfig (host, port, TLS, options, interceptors, health, reflection, graceful drain)
  │     ├── HealthManager                                [fast_grpc/health.py]
  │     └── Lifecycle: lifespan → bind → health → reflection → port check → start → SERVING
  │                    → signal → NOT_SERVING → drain → server.stop → cleanup → lifespan exit
  │
  └── Service / Pb2Service / BaseMethod / ServiceContext [fast_grpc/service.py, context.py]
        ├── BoundService (immutable runtime binding record, caches pb2/pb_full_name)
        ├── Effective timeout resolved per binding (method > service > app, never mutates method)
        ├── Real deadline enforcement: min(server_timeout, client_deadline) + asyncio.wait_for + aclose()
        └── ServiceContext: GetMessageClass, time.monotonic(), fixed metadata cache + multi-value API
```

---

### 5.2 Module 1: `fast_grpc/health.py` (`HealthManager`)

Manages standard gRPC Health Checking (`grpc.health.v1.Health`) for `grpc.aio.Server`.

#### Public Interface
```python
class HealthManager:
    SERVICE_NAME: str  # grpc_health.v1.health.SERVICE_NAME ("grpc.health.v1.Health")

    def __init__(self) -> None: ...

    def register_to_server(
        self,
        server: grpc.aio.Server,
        service_names: Sequence[str] = (),
    ) -> None:
        """Mount aio.HealthServicer onto server and track overall '' + service_names."""

    async def mark_all_not_serving(self) -> None:
        """Mark '' and all registered service names as NOT_SERVING (overrides aio.HealthServicer's default '' -> SERVING)."""

    async def mark_all_serving(self) -> None:
        """Mark '' and all registered service names as SERVING."""

    async def set_status(
        self,
        service: str,
        status: health_pb2.HealthCheckResponse.ServingStatus,
    ) -> None:
        """Set explicit serving status for a specific service (or '' for overall)."""

    async def set_serving(self, service: str = "") -> None: ...
    async def set_not_serving(self, service: str = "") -> None: ...

    async def enter_graceful_shutdown(self) -> None:
        """Atomically transition '' and all services to NOT_SERVING and lock against SERVING."""
```

#### Behavioral Requirements
- Backed by `grpc_health.v1.health.aio.HealthServicer()` (native async implementation for `grpc.aio.Server`, supporting both `Check` and streaming `Watch`).
- Tracks `""` (overall server status required by K8s gRPC probes) plus every mounted service's protobuf `full_name` (deduplicated).
- Before `server.start()` completes, `ServerRunner.start()` calls `await self.health.mark_all_not_serving()` (overriding `aio.HealthServicer.__init__`'s default `"" -> SERVING`) so readiness probes never observe `SERVING` before startup finishes, then calls `await self.health.mark_all_serving()` immediately after `await self.server.start()`.
- Calling `enter_graceful_shutdown()` delegates to `await self._servicer.enter_graceful_shutdown()`, marking `""` and all tracked services `NOT_SERVING` permanently for the shutdown sequence.
- Calling `enter_graceful_shutdown()` multiple times is safe and idempotent.

---

### 5.3 Module 2: `fast_grpc/server.py` (`ServerConfig` & `ServerRunner`)

Owns gRPC server instantiation, network binding, TLS/mTLS, reflection, health integration, signal handling, and `lifespan` orchestration.

#### `ServerConfig` (`@dataclass`)
| Field | Type | Default | Notes |
|---|---|---|---|
| `host` | `str \| None` | `"127.0.0.1"` | Set `None` when passing a pre-bound external `server` |
| `port` | `int \| None` | `50051` | `0` requests an OS-assigned ephemeral port; `None` skips binding when external `server` is provided |
| `ssl_certificate_chain` | `str \| Path \| None` | `None` | PEM certificate chain file path |
| `ssl_private_key` | `str \| Path \| None` | `None` | PEM private key file path |
| `ca_certificate` | `str \| Path \| None` | `None` | CA root PEM; enables mTLS (`require_client_auth=True`) |
| `reflection_enable` | `bool` | `True` | Uses upstream `grpc_reflection.v1alpha.reflection` |
| `health_check` | `bool` | `False` | Enables `HealthManager` |
| `health_manager` | `HealthManager \| None` | `None` | Optional user-supplied instance; providing it automatically enables health checking |
| `graceful_timeout` | `float \| None` | `None` | Passed to `server.stop(graceful_timeout)`; `None` stops immediately |
| `graceful_drain_delay` | `float` | `0.0` | Seconds to wait after marking health `NOT_SERVING` before `server.stop()` (for K8s EndpointSlice propagation) |
| `options` | `Sequence[tuple[str, Any]] \| None` | `None` | gRPC channel/server options (e.g., `grpc.max_receive_message_length`, keepalive) |
| `interceptors` | `Sequence[grpc.aio.ServerInterceptor] \| None` | `None` | Native `grpc.aio` server interceptors |
| `maximum_concurrent_rpcs` | `int \| None` | `None` | Passed to `grpc.aio.server()` |
| `compression` | `grpc.Compression \| None` | `None` | Passed to `grpc.aio.server()` |

#### `ServerConfig` Validation (`__post_init__`)
- `bool(ssl_certificate_chain) != bool(ssl_private_key)` → `ValueError`.
- `ca_certificate` set without TLS cert & key → `ValueError`.
- `graceful_timeout is not None and graceful_timeout < 0` → `ValueError`.
- `graceful_drain_delay < 0` → `ValueError`.
- `port is not None and not (0 <= port <= 65535)` → `ValueError`.
- `maximum_concurrent_rpcs is not None and maximum_concurrent_rpcs <= 0` → `ValueError`.
- If `health_manager is not None`: treat health checking as enabled (`self.health_check = True`).

#### External `server` Handling (Our Call, Confirmed)
- When `server is None`:
  - `ServerRunner` creates `grpc.aio.server(interceptors=..., options=..., maximum_concurrent_rpcs=..., compression=...)`.
  - `host` and `port` must both be non-`None` (else `ValueError`).
  - Binds `f"{host}:{port}"` via `add_secure_port` (if TLS configured) or `add_insecure_port`.
- When `server is not None`:
  - If any server-construction-only option (`options`, `interceptors`, `maximum_concurrent_rpcs`, `compression`) is non-`None` in `ServerConfig`, raise `ValueError` (cannot retroactively apply them to an existing `grpc.aio.Server`).
  - If `host is not None and port is not None`: binds `f"{host}:{port}"` (TLS or insecure).
  - If `host is None and port is None`: assumes the caller already bound ports/UDS on `server` and skips port binding (`self.bound_port` remains `None`).
  - If only one of `host`/`port` is `None`: raise `ValueError`.
- Whenever port binding executes: capture `bound_port = server.add_secure_port(...)` or `server.add_insecure_port(...)`. If `bound_port == 0`, raise `RuntimeError(f"Failed to bind gRPC server on {host}:{port}")`. Store `self.bound_port = bound_port` (useful when `port=0`!).

#### `ServerRunner` Lifecycle & Shutdown Sequence
`ServerRunner(app: FastGRPC, config: ServerConfig | None = None, *, server: grpc.aio.Server | None = None)` exposes:
- Attributes: `app`, `config`, `server`, `health: HealthManager | None`, `bound_services: list[BoundService]`, `bound_port: int | None`.
- Async context manager (`__aenter__` → `await self.start(); return self`, `__aexit__` → `await self.stop()`), ideal for embedding and E2E testing.
- **`async def start(self) -> None`**:
  1. Initialize `AsyncExitStack`. If `self.app.lifespan is not None`, enter `await stack.enter_async_context(self.app.lifespan(self.app))`.
  2. Inside `try:` (on any failure, close `stack` before re-raising so `lifespan` cleans up):
     a. Create or validate `grpc.aio.Server`.
     b. Mount app services: `self.bound_services = self.app.add_to_server(self.server)`.
     c. If `config.health_check`: initialize `self.health = config.health_manager or HealthManager()`, call `self.health.register_to_server(self.server, [bs.pb_full_name for bs in self.bound_services])`, and `await self.health.mark_all_not_serving()`.
     d. If `config.reflection_enable`: call `self.app.enable_server_reflection(self.server, bound_services=self.bound_services, extra_service_names=(HealthManager.SERVICE_NAME,) if self.health else ())`.
     e. Bind address (TLS/mTLS or insecure) and verify `bound_port != 0`.
     f. `await self.server.start()`.
     g. If `self.health`: `await self.health.mark_all_serving()`.
     h. Log startup address (`host:bound_port` or external server).
- **`async def stop(self) -> None`** (idempotent):
  1. Guard against repeated calls via a `_stopped` flag.
  2. Inside `try:` / `finally:` (ensuring `lifespan` always exits):
     a. If `self.health` and server was started: `await self.health.enter_graceful_shutdown()`.
     b. If `self.health` and server was started and `config.graceful_drain_delay > 0`: `await asyncio.sleep(config.graceful_drain_delay)`.
     c. If server was started: `await self.server.stop(config.graceful_timeout)`.
  3. In `finally:`: `await self._exit_stack.aclose()`.
- **`async def serve(self) -> None`**:
  1. `await self.start()`.
  2. Register `SIGTERM` and `SIGINT` signal handlers on `asyncio.get_running_loop()` setting an `asyncio.Event` (`stop_event`), catching `NotImplementedError` (Windows / non-main thread) with a warning.
  3. Race `stop_event.wait()` against `self.server.wait_for_termination()` via `asyncio.wait(..., return_when=asyncio.FIRST_COMPLETED)`, cancelling and awaiting the remaining task cleanly.
  4. In `finally:`: remove all registered signal handlers via `loop.remove_signal_handler(sig)` and call `await self.stop()`.

---

### 5.4 Module 3: `fast_grpc/app.py` (`FastGRPC`)

Converges on declarative application configuration and stateless server mounting.

#### Changes
- `__init__`:
  - Adds `lifespan: Callable[[FastGRPC], AsyncContextManager[Any]] | None = None`.
  - Validates `timeout`: if `timeout is not None and timeout <= 0`: raise `ValueError("timeout must be positive")`.
  - Sets `self.service = Service(name=name, proto=proto, timeout=None)` (global `self._timeout` serves as the fallback; keeping `self.service.timeout = None` avoids false conflicts when a user merges a `Service(name=..., timeout=...)` into the default service name).
  - Fixes type annotation: `self._services: dict[str, BaseService] = {self.service.full_name: self.service}`.
  - Adds `self.state = SimpleNamespace()` for `lifespan`-managed resources (e.g., DB pools, clients).
  - Removes unused private import `from grpc.aio._typing import ChannelArgumentType`.
- **Route decorators**: `unary_unary`, `unary_stream`, `stream_unary`, `stream_stream` delegate directly to `self.service.<mode>(...)` (single source of truth for parameters and typing).
- **`add_service(self, service: BaseService) -> None`**:
  - **Does not mutate the input `service`**.
  - When `isinstance(service, Service)` and `not service.proto`: computes `target_proto = self.service.proto` and builds the copy with `target_proto` (so `service.proto` on the caller's instance remains untouched).
  - Copies via `service.copy()` (which now preserves `timeout`).
  - Merging rules when `full_name` already exists in `self._services`:
    - If `existing.timeout is None and service.timeout is not None`: `existing.timeout = service.timeout`.
    - If `existing.timeout is not None and service.timeout is not None and existing.timeout != service.timeout`: raise `ValueError` (explicit conflict rather than silent overwrite).
    - `existing.methods.update(service.methods)`.
- **`add_to_server(self, server: Server) -> list[BoundService]`**:
  - Calls `self.setup()`.
  - Calls `service.bind_to_server(server, middlewares=self._middlewares, server_streaming_middlewares=self._server_streaming_middlewares, default_timeout=self._timeout)` for each service in `self._services.values()`, returning non-`None` `BoundService` records.
  - Never mutates `method.timeout` or `service` state.
- **`enable_server_reflection(self, server: Server, bound_services: Sequence[BoundService] | None = None, extra_service_names: Sequence[str] = ()) -> None`**:
  - Retains `from grpc_reflection.v1alpha import reflection` (upstream Python `grpcio-reflection` only provides `v1alpha`, whose `enable_server_reflection` automatically mounts `aio.ReflectionServicer` on `grpc.aio.Server`).
  - Uses `bound_services` when provided (zero duplicate pb2 imports); falls back to `[svc.get_pb_full_name() for svc in self._services.values() if svc.methods]` when called standalone.
  - Appends `extra_service_names` and `reflection.SERVICE_NAME` (deduplicated, preserving order).
- **`run()` & `run_async()`**:
  - Accept either `config: ServerConfig | None = None` or keyword arguments (`host`, `port`, `server`, `reflection_enable`, `health_check`, `health_manager`, `ssl_certificate_chain`, `ssl_private_key`, `ca_certificate`, `graceful_timeout`, `graceful_drain_delay`, `options`, `interceptors`, `maximum_concurrent_rpcs`, `compression`).
  - If `config` is passed together with conflicting explicit shortcut kwargs, raise `ValueError` (ambiguous configuration).
  - Note on `run_async(server=custom_server)` shortcut ergonomics: default `host: str | None = None` / `port: int | None = None` in signature, resolving to `"127.0.0.1"` / `50051` when `server is None` (and skipping port binding when `server is not None` and neither `host` nor `port` is specified; binding if caller explicitly passes `host`/`port`).
  - `run()` delegates via `asyncio.run(self.run_async(...))` — removes deprecated `asyncio.get_event_loop()` and unguarded `loop.close()`.

---

### 5.5 Module 4: `fast_grpc/service.py` (`BaseMethod`, `BaseService`, `BoundService`)

#### `BoundService`
```python
@dataclass(frozen=True)
class BoundService:
    service: BaseService
    pb_full_name: str
    servicer_class: type
    servicer_instance: Any
```

#### `BaseService`, `Service`, `Pb2Service`
- Remove mutable `self.grpc_servicer` attribute.
- Validate `timeout`: if `timeout is not None and timeout <= 0`: raise `ValueError("timeout must be positive")`.
- Add `timeout: float | None = None` to `BaseService.unary_unary`, `unary_stream`, `stream_unary`, `stream_stream` and pass through to `add_method`.
- Fix `copy()` on all 3 classes to preserve `self.timeout` (and `self.proto` / `self.pb2_module`, `self.pb2_grpc_module`):
  - `BaseService.copy()`: `return self.__class__(self.name, timeout=self.timeout)`
  - `Service.copy()`: `return self.__class__(self.name, self.proto, timeout=self.timeout)`
  - `Pb2Service.copy()`: `return self.__class__(self.name, self.pb2_module, self.pb2_grpc_module, timeout=self.timeout)`
- `bind_to_server(self, server, middlewares=None, server_streaming_middlewares=None, default_timeout=None) -> BoundService | None`:
  - Returns `None` if `not self.methods`.
  - Calls `pb2, pb2_grpc = self.import_pb_modules()` once and extracts `pb_full_name = pb2.DESCRIPTOR.services_by_name[self.name].full_name`.
  - Computes `resolved_timeouts` dict per method using explicit `is not None` precedence (`method > service > default_timeout`), without mutating `method.timeout`.
  - Calls `make_grpc_service_from_methods(pb2, self.name, interface_class, self.methods, _middlewares, _server_streaming_middlewares, resolved_timeouts=resolved_timeouts)`.
  - Registers `servicer_instance = servicer_class()` on `server` and returns `BoundService(...)`.
- `add_to_server(...)` delegates to `bind_to_server(...)` and returns `BoundService | None`.

#### `BaseMethod` & Real Timeout Enforcement
- **Registration-time validation in `BaseMethod.__init__`**:
  - `timeout is not None and timeout <= 0` → `ValueError("timeout must be positive")`.
  - Unwrap `functools.partial` and callable class instances (`__call__`) to check endpoint kind:
    - Unary response modes (`UNARY_UNARY`, `STREAM_UNARY`): require `inspect.iscoroutinefunction(...)`, else `TypeError`.
    - Streaming response modes (`UNARY_STREAM`, `STREAM_STREAM`): require `inspect.isasyncgenfunction(...)`, else `TypeError`.
  - Validate `request_model` and `response_model` with `isinstance(m, type) and issubclass(m, BaseModel)` → raise `ValueError` (never uncaught `TypeError`).
- **Response serialization optimization (`serialize_response`)**:
  - Skip redundant `model_validate(..., from_attributes=True)` when `isinstance(response, self.response_model)` is already `True`.
- **Deadline calculation helper**:
  - Effective configured timeout: `configured = context.timeout if context.timeout is not None else self.timeout`.
  - `server_remaining`: `configured - context.elapsed_seconds` if `configured is not None` else `None`.
  - `client_remaining`: `raw = context.time_remaining()`; accepted if `isinstance(raw, (int, float)) and not math.isinf(raw)` else `None`.
  - `remaining`: minimum of available finite values (or `None` if neither is set).
  - Abort detail: `f"Server timeout: {configured}s"` when `server_remaining` is the tighter (or only) bound; `"Client deadline exceeded"` when `client_remaining` is tighter.
- **`UnaryUnaryMethod.__call__` (also covers `StreamUnaryMethod`)**:
  - Check `remaining <= 0` before calling endpoint → `await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail); return`.
  - Wrap `await self.endpoint(**values)` with `asyncio.wait_for(..., timeout=remaining)` when `remaining is not None`.
  - Catch `asyncio.TimeoutError` → `await context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, detail); return`.
- **`UnaryStreamMethod.__call__` (also covers `StreamStreamMethod`)**:
  - Total RPC deadline semantics (our call, confirmed: streaming `timeout` bounds total RPC duration; leave `timeout=None` for unbounded long-lived streams).
  - Check `remaining <= 0` before entering endpoint.
  - Iterate explicitly with `while True:` and `iterator_response.__anext__()`:
    - Recompute `remaining` before each step; if `<= 0`, abort and return.
    - Wrap `iterator_response.__anext__()` in `asyncio.wait_for(..., timeout=remaining)` when `remaining is not None`.
    - On `StopAsyncIteration`: break cleanly.
    - On `asyncio.TimeoutError`: abort with `DEADLINE_EXCEEDED` and return.
    - Yield `self.serialize_response(response, context)`.
  - Wrap iteration in `try / finally:` calling `await iterator_response.aclose()` if `hasattr(iterator_response, "aclose")` so generator resources are always freed on timeout, cancellation, or client disconnect.
- **`make_grpc_service_from_methods`**:
  - Adds optional `resolved_timeouts: dict[str, float | None] | None = None`.
  - Passes `timeout=resolved_timeouts.get(method.name, method.timeout)` into `ServiceContext(context, method, method_descriptor, timeout=...)`.

---

### 5.6 Module 5: `fast_grpc/context.py` (`ServiceContext`)

- **Protobuf class resolution**: Replace `method_descriptor.input_type._concrete_class` / `output_type._concrete_class` with `google.protobuf.message_factory.GetMessageClass(method_descriptor.input_type)` and `GetMessageClass(method_descriptor.output_type)`.
- **Monotonic timing**:
  - `self._start_time = time.monotonic()`.
  - `elapsed_seconds -> float`: `time.monotonic() - self._start_time`.
  - `elapsed_time -> int`: `int(self.elapsed_seconds * 1000)` (milliseconds).
- **Timeout attribute**: `__init__(self, grpc_context, method, method_descriptor, *, timeout: float | None = None)` stores `self.timeout = timeout`.
- **Metadata caching & multi-value / binary support**:
  - `self._metadata_all: dict[str, list[str | bytes]] | None = None`
  - `self._metadata: dict[str, str | bytes] | None = None`
  - `metadata_all` property: populates once when `is None` (fixes cache miss when metadata is empty), preserving all values per key including `-bin` `bytes` values.
  - `metadata` property: populates once when `is None` from `metadata_all` (last value per key, preserving convenient dict access without empty-dict cache thrashing).
  - `get_metadata(key: str) -> list[str | bytes]`: returns list copy of values for `key` (or `[]`).
- **Additional `grpc.aio.ServicerContext` delegations**:
  - Existing: `time_remaining`, `invocation_metadata`, `peer`, `abort`, `set_code`, `set_details`.
  - Added: `send_initial_metadata`, `set_trailing_metadata`, `cancelled`, `done`, `add_done_callback`, `set_compression`.

---

### 5.7 Module 6: Targeted Hygiene in `proto.py`, `utils.py`, `pyproject.toml`, and CI

Strictly scoped to Stage 1 reliability and private-API removal (leaving Stage 2/3/4 changes untouched):
- **`fast_grpc/proto.py`**:
  - `self._type_mapping = dict(PYTHON_TO_PROTOBUF_TYPES)` (copy instead of mutating global dict).
  - Replace `from typing_extensions import get_args, get_origin` with stdlib `from typing import get_args, get_origin`.
- **`fast_grpc/utils.py`**:
  - Remove `from pydantic._internal._typing_extra import eval_type_lenient`.
  - Re-implement `get_typed_signature(call)` using stdlib `typing.get_type_hints(call, include_extras=True)` with a safe fallback for partial/unresolvable annotations (e.g., local-scope classes or `ForwardRef`s).
  - Fix `get_param_annotation_model`: guard `if origin_type is None or not issubclass(origin_type, AsyncIterable): return None`.
  - Fix `import_proto_file`: pass module names `f"{base_name}_pb2"` and `f"{base_name}_pb2_grpc"` (without `.py` suffix) to `load_model_from_file_location`.
  - Remove unused, broken `await_sync_function`.
- **`fast_grpc/__init__.py`**: Export `ServerConfig`, `ServerRunner`, `HealthManager`, `BoundService` alongside existing exports.
- **`pyproject.toml`**:
  - `python = ">=3.10"`
  - `grpcio = ">=1.60.0"`, `grpcio-tools = ">=1.60.0"`, `grpcio-reflection = ">=1.60.0"`, `grpcio-health-checking = ">=1.60.0"` (core dependency; remove obsolete `[tool.poetry.extras]` `health` group).
  - Update `[tool.ruff]` `target-version = 'py310'` and `[tool.mypy]` `python_version = "3.10"`.
- **CI (`.github/workflows/`)**:
  - Update `compatibility.yml` to test Python `3.10`, `3.11`, `3.12` using current GitHub Actions (`actions/checkout@v4`, `actions/setup-python@v5`), and run `ruff check`, `ruff format --check`, `mypy fast_grpc`, and `pytest tests -v`.
  - Delete leftover template `.github/workflows/github-actions-demo.yml`.

---

## 6. Testing Strategy

### 6.1 Real End-to-End Integration Suite (`tests/test_e2e.py`)
Runs against real `grpc.aio.server()` bound to ephemeral port `127.0.0.1:0` (using `ServerRunner` async context manager and `runner.bound_port`) and real `grpc.aio` channels/stubs inside `tmp_path`:

1. **All 4 RPC Modes E2E**: Unary-Unary, Unary-Stream, Stream-Unary, Stream-Stream round-trips with real protobuf serialization and `ServiceContext` metadata inspection (including duplicate keys and `-bin` binary metadata).
2. **Real Timeout Enforcement E2E**:
   - Slow unary handler (`await asyncio.sleep(2.0)`) with `timeout=0.1` → client receives `grpc.StatusCode.DEADLINE_EXCEEDED` in `< 0.5s` (proving real cancellation!).
   - Slow/hung unary-stream generator (`yield item1; await asyncio.sleep(2.0); yield item2`) with `timeout=0.15` → client receives `item1` then `DEADLINE_EXCEEDED`, AND generator `finally` cleanup block runs (`aclose()` verified).
   - Slow stream-unary handler exceeding `timeout` → `DEADLINE_EXCEEDED`.
   - Service-level timeout set on `Service(..., timeout=0.1)` added via `app.add_service(svc)` survives `copy()` and triggers `DEADLINE_EXCEEDED`.
   - Client deadline (`stub.Method(req, timeout=0.1)`) shorter than server timeout (`timeout=5.0`) respected.
3. **Real Health Checking E2E**:
   - `grpc_health.v1.health_pb2_grpc.HealthStub` verifies `Check(service="") == SERVING` and `Check(service=pb_full_name) == SERVING`.
   - Programmatic `await runner.health.set_not_serving("")` updates `Check("") == NOT_SERVING`.
   - Graceful shutdown (`enter_graceful_shutdown()` + `graceful_drain_delay`) transitions `""` and service status to `NOT_SERVING` before server stops accepting requests.
4. **Real Reflection E2E**:
   - `grpc_reflection.v1alpha.reflection_pb2_grpc.ServerReflectionStub` lists mounted service `pb_full_name` AND `grpc.health.v1.Health` when `health_check=True`.
5. **Real `lifespan` & Multi-Server Reuse E2E**:
   - Verifies execution order: `lifespan enter` → RPC succeeds reading `app.state` → `server.stop()` → `lifespan exit`.
   - Verifies the same `FastGRPC` app instance can be mounted and served sequentially/concurrently on two separate `ServerRunner` instances without state leakage.
6. **Port Bind Failure & TLS E2E**:
   - Binding a second server onto an already-occupied port raises `RuntimeError`.
   - Real TLS handshake using self-signed localhost cert/key generated in-test (or static test PEM fixture) succeeds over `grpc.aio.secure_channel`.

### 6.2 Unit Test Updates
- Update `tests/test_context.py` and `tests/test_middleware.py` to use real descriptors (or mock `GetMessageClass`) and `time.monotonic` instead of `_concrete_class` and `time.time`.
- Update `tests/test_app.py` and `tests/test_service.py` to cover:
  - `ServerConfig` validation errors (mismatched TLS args, `ca_certificate` without cert/key, negative timeouts, invalid port, conflicting `server` + `options`).
  - `Service.copy()` / `Pb2Service.copy()` preserving `timeout`, non-mutating `add_service()` and `add_to_server()`, conflicting merged service timeouts raising `ValueError`.
  - Registration-time rejection of non-async endpoints and non-positive timeouts.
  - `ServiceContext` empty-metadata caching, `metadata_all`, `get_metadata`.
  - `ProtoBuilder` not mutating global `PYTHON_TO_PROTOBUF_TYPES` (removing the workaround in `tests/test_proto.py`).
  - `get_typed_signature` working with stringified (`from __future__ import annotations`) and `Annotated` hints without `pydantic._internal`.

---

## 7. What's Left to the Builder

- Exact helper naming and internal decomposition inside `server.py`, `health.py`, and `service.py` (e.g., TLS credential loading helper, signal handler registration helper, async-callable unwrapping helper).
- How self-signed TLS test certificates are provisioned for `tests/test_e2e.py` (e.g., `openssl` subprocess in pytest fixture or committed localhost test PEMs under `tests/fixtures/`).
- Exact error message phrasing for validation errors (as long as exception types match: `ValueError`, `TypeError`, `RuntimeError`).
- Exact ordering and granularity of implementation commits and test refactoring.
