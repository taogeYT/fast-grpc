# Stage 3 Design: Unified Middleware, Customizable Exception Mapping, & Standard Observability

Date: 2026-11-29
Status: Approved
Target Release Line: FastGRPC 1.0 (Stage 3 of 4)

## 1. Intent & Why

Stages 1 and 2 hardened server reliability, introduced pure in-memory descriptors + build-time CLI, and replaced `ParseDict` with a native codec. Three cross-cutting production gaps remain before FastGRPC is ready for `1.0`:

1. **Split middleware pipelines & no service-level scoping**:
   - `FastGRPC` separates middlewares into `_middlewares` and `_server_streaming_middlewares` (`is_server_streaming=False/True`). Every cross-cutting concern (auth, rate limiting, tracing, tenant context) must be implemented and registered twice; forgetting `is_server_streaming=True` silently creates an auth bypass or observability blind spot on streaming RPCs.
   - `Service` / `Pb2Service` cannot attach service-scoped middlewares (e.g., admin auth on `AdminService` only).
   - Native `grpc.aio.ServerInterceptor`s (e.g., `opentelemetry-instrumentation-grpc`) cannot be registered directly on `FastGRPC`.
2. **Rigid, leaky exception handling**:
   - `ServerErrorMiddleware` and `ServerStreamingErrorMiddleware` are hardcoded at index 0, non-customizable, and flatten every `Exception` — including client `pydantic.ValidationError` (should be `INVALID_ARGUMENT`) and downstream `grpc.RpcError` (already carrying a status code like `NOT_FOUND` or `PERMISSION_DENIED`) — into `StatusCode.INTERNAL` while leaking raw `str(e)` to clients.
   - There is no first-class `GRPCError` exception (like FastAPI's `HTTPException`) and no `@exception_handler` registration at app or service scope.
3. **Unmaintained logging library & unconditional plaintext payload dumping**:
   - FastGRPC depends on `logzero` instead of Python's stdlib `logging`.
   - `UnaryUnaryMethod.__call__` and `UnaryStreamMethod.__call__` hardcode `logger.info(f"GRPC invoke {name}({message_to_str(request)}) [OK] ...")`, unconditionally printing entire plaintext request payloads (passwords, tokens, PII, large blobs) at `INFO` level with no way to disable or redact them.

Stage 3 unifies all 4 RPC modes under a single middleware model, adds `GRPCError` + customizable app/service exception handlers, integrates native `grpc.aio.ServerInterceptor`s, removes `logzero` in favor of stdlib `logging`, and replaces hardcoded request printing with a configurable, redacting `AccessLogMiddleware`.

### 4-Stage Roadmap Position
1. **Stage 1 (Done)**: Runtime reliability, `ServerRunner`, `HealthManager`, real timeouts, E2E tests.
2. **Stage 2 (Done)**: In-memory runtime descriptors, build-time CLI, Schema IR & evolution, native codec.
3. **Stage 3 (This Spec)**: Unified middleware + `ServerInterceptor`, `GRPCError` + exception handlers, service-level middleware, stdlib `logging` + `AccessLogMiddleware`.
4. **Stage 4 (Next)**: `ClientBuilder` overhaul (reusable channels, streaming modes, enum/nested message fixes).

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Single unified middleware model covering all 4 RPC modes**: Both plain `async def mw(call_next, request, context)` functions and `BaseMiddleware` subclasses handle unary and streaming RPCs through one pipeline; `await call_next(request, context)` returns `Message` for unary responses and `AsyncIterator[Message]` for server-streaming responses.
2. **Service-scoped middlewares & native `grpc.aio.ServerInterceptor` passthrough**: Support `service.add_middleware()` / `@service.middleware()` (preserved by `copy()` and merged by `app.add_service()`) and `app.add_interceptor(interceptor)` (merged with `ServerConfig.interceptors` in `ServerRunner`).
3. **First-class exception system (`fast_grpc/exceptions.py`)**:
   - `GRPCError(code, details="", *, trailing_metadata=None)` and `ResponseValidationError`.
   - App-level and service-level `@exception_handler(ExcType)` / `add_exception_handler(ExcType, handler)` with MRO subclass resolution (`Service → App → Built-in defaults`).
   - Safe built-in defaults: `GRPCError` → exact code/details/metadata; request `pydantic.ValidationError` → `INVALID_ARGUMENT` with concise field summary; `ResponseValidationError` → `INTERNAL`; downstream `grpc.RpcError` → preserve non-`INTERNAL` status/details; unhandled `Exception` → `INTERNAL` with `"Internal server error"` unless `FastGRPC(debug=True)`.
4. **Stdlib `logging` & configurable `AccessLogMiddleware`**:
   - Drop `logzero` dependency completely; use stdlib `logging` with `NullHandler` on package logger `"fast_grpc"` and sub-loggers (`fast_grpc.access`, `fast_grpc.error`, `fast_grpc.server`, `fast_grpc.service`, `fast_grpc.app`, `fast_grpc.utils`).
   - Remove hardcoded payload-dumping `logger.info` from `service.py`.
   - Provide `AccessLogMiddleware` (default enabled via `FastGRPC(access_log=True)` in **metadata-only mode** — never logging request/response payloads by default; opt-in `log_payload=True` with recursive field redaction & length truncation).
5. **Context observability fields**: Add `state` (`SimpleNamespace`), `status_code`, `status_details`, `full_method_name`, `is_server_streaming`, and `is_client_streaming` to `ServiceContext`.

### Non-Goals (Deferred to Stage 4 or Later)
- Rewriting `ClientBuilder` / `PYTHON_TEMPLATE` (Stage 4).
- Adding FastAPI-style `Depends()` dependency injection or 0-arg endpoints.
- Shipping vendor-specific OpenTelemetry/Prometheus plugins inside core `fast-grpc` (Stage 3 ensures seamless compatibility via `app.add_interceptor()` and `ServerConfig(interceptors=...)`).

### Anti-Goals
- Leaving any path where streaming RPCs bypass app/service middlewares or exception handlers.
- Logging plaintext request/response payloads by default or leaking unhandled exception internals (`str(exc)`) when `debug=False`.
- Swallowing `grpc.aio.AbortError` or `asyncio.CancelledError` inside `ExceptionMiddleware`.
- Attaching stream/stderr handlers to Python's root logger on library import (must attach only `logging.NullHandler()` to `"fast_grpc"`).

---

## 3. Constraints & Breaking Changes Policy

Follows the approved **Strategy A (disciplined `1.0` breaking cleanup)**:

### Dependency Changes
- **Remove `logzero`** from `[tool.poetry.dependencies]` in `pyproject.toml` and all source modules. Zero new runtime dependencies added (uses Python stdlib `logging`).

### Intentional `1.0` Breaking Changes in Stage 3
1. **Unified middleware signature**:
   - Removed `is_server_streaming` parameter from `FastGRPC.add_middleware()` and `FastGRPC.middleware()`.
   - Server-streaming middlewares are no longer async generators iterating `async for resp in call_next(...)`; instead, `stream = await call_next(request, context)` returns an `AsyncIterator[Message]` which can be returned directly or wrapped.
   - Removed `ServerErrorMiddleware` and `ServerStreamingErrorMiddleware`; replaced by `ExceptionMiddleware`, `BaseMiddleware`, and `AccessLogMiddleware`.
2. **Error behavior**:
   - Unhandled `Exception` now returns `"Internal server error"` (not `str(exc)`) by default (`FastGRPC(debug=False)`). Pass `debug=True` to expose `str(exc)`.
   - Request `pydantic.ValidationError` now maps to `grpc.StatusCode.INVALID_ARGUMENT` (previously `INTERNAL`).
   - Downstream `grpc.RpcError` preserves its original non-`OK` status code (previously overwritten with `INTERNAL`).
3. **Logging**:
   - `logzero` removed; users configure standard Python `logging` (`logging.getLogger("fast_grpc")`).
   - Default access logs record metadata only (no request payloads).

---

## 4. Approaches Considered

### Approach 1: Unified High-Level Middleware (Single Signature Across All 4 RPC Modes) + Native `grpc.aio.ServerInterceptor` Passthrough (Selected)
Eliminate the dual unary/streaming middleware split by making `await call_next(request, context)` return `Message` for unary RPCs and `AsyncIterator[Message]` for server-streaming RPCs. Provide `BaseMiddleware` (`dispatch` + optional `dispatch_unary`/`dispatch_stream`), service-level middleware & exception handlers, and `app.add_interceptor()` for standard `grpc.aio.ServerInterceptor`s.
- **Trade-offs**: Breaks the 0.3.x `is_server_streaming=True` async-generator middleware signature (acceptable under 1.0 Strategy A), while eliminating streaming bypass bugs, keeping FastAPI-level simplicity, and preserving full ecosystem interceptor compatibility.

### Approach 2: Pure `grpc.aio.ServerInterceptor` Only (Drop Custom Middleware)
Remove `FastGRPC.middleware()` altogether and require users to implement `grpc.aio.ServerInterceptor`.
- **Trade-offs**: Zero custom abstraction, but writing even simple auth/logging interceptors requires 40+ lines of boilerplate dispatching 4 `RpcMethodHandler` kinds, loses `ServiceContext`/`BaseMethod` integration, and makes service-scoped middleware awkward.

### Approach 3: Keep Dual Unary/Streaming Middleware Lists, Add Service Copies & Error Map
Preserve `is_server_streaming=False/True` on both `FastGRPC` and `BaseService`.
- **Trade-offs**: Zero migration cost for 0.3.x middlewares, but perpetuates duplicated code and streaming auth/observability blind spots into 1.0.

**Why Approach 1 won**: One unified `await call_next` onion pipeline covers all 4 RPC modes cleanly, gives services isolated middleware/exception stacks, and seamlessly bridges to standard `grpc.aio.ServerInterceptor`s.

---

## 5. Detailed Architecture Design

### 5.1 Execution Onion Order

```text
grpc.aio.ServerInterceptor (app.add_interceptor() + ServerConfig.interceptors)
  └─ AccessLogMiddleware (when access_log enabled — logs true final status_code & elapsed_time in finally)
       └─ ExceptionMiddleware (Service handlers → App handlers → Built-in defaults; never catches BaseException)
            └─ App Middlewares (registered order: first added = outermost)
                 └─ Service Middlewares (registered order: first added = outermost)
                      └─ Method Execution (solve_params → deadline/timeout → endpoint → serialize_response)
```

- **Why `AccessLogMiddleware` is outermost**: When an app/service middleware raises `GRPCError(UNAUTHENTICATED)` or an endpoint raises `ValidationError` or times out (`DEADLINE_EXCEEDED`), `ExceptionMiddleware` / `context.abort()` updates `context.status_code` before unwinding, so `AccessLogMiddleware`'s `finally` always logs the exact final gRPC status code and true end-to-end duration (including full stream lifetime for server-streaming RPCs).
- **Why `ExceptionMiddleware` is outside App & Service Middlewares**: Auth, rate-limit, and tenant middlewares can cleanly `raise GRPCError(UNAUTHENTICATED, ...)` or custom domain exceptions and have them mapped consistently through the exact same exception handlers as endpoint code.
- **Why `ExceptionMiddleware` is per-service bound**: During `bind_service_with_descriptor` / `Pb2Service.bind_to_server`, each service receives its own `ExceptionMiddleware` configured with merged handlers (`service.exception_handlers` taking precedence over `app.exception_handlers`) and `debug=app.debug`.

---

### 5.2 Module 1: `fast_grpc/exceptions.py` (New)

```python
class GRPCError(Exception):
    def __init__(
        self,
        code: grpc.StatusCode = grpc.StatusCode.INTERNAL,
        details: str = "",
        *,
        trailing_metadata: Sequence[tuple[str, str | bytes]] | None = None,
    ) -> None: ...
    code: grpc.StatusCode
    details: str
    trailing_metadata: tuple[tuple[str, str | bytes], ...] | None


class ResponseValidationError(Exception):
    """Raised when a server endpoint's return value fails response_model validation."""
    def __init__(self, validation_error: ValidationError) -> None: ...
    validation_error: ValidationError
```

- `GRPCError.__init__`: validates `isinstance(code, grpc.StatusCode)` and `code != grpc.StatusCode.OK` (raises `ValueError("GRPCError status code cannot be OK")`).
- `ExceptionHandler` type alias:
  ```python
  ExceptionHandler = Callable[[Any, ServiceContext], Awaitable[GRPCError | None]]
  ```
- Export `GRPCError` and `ResponseValidationError` from `fast_grpc/__init__.py`.

---

### 5.3 Module 2: `fast_grpc/context.py` Updates

Add observability and per-request state properties to `ServiceContext`:
- `self.state: SimpleNamespace = SimpleNamespace()` — per-request storage for middlewares and endpoints.
- `self._status_code: grpc.StatusCode = grpc.StatusCode.OK`
- `self._status_details: str = ""`
- Properties:
  - `status_code -> grpc.StatusCode`
  - `status_details -> str`
  - `is_server_streaming -> bool` (`bool(getattr(self.service_method, "is_response_iterable", False))`)
  - `is_client_streaming -> bool` (`bool(getattr(self.service_method, "is_request_iterable", False))`)
  - `full_method_name -> str`: resolves `f"/{containing_service.full_name}/{method_descriptor.name}"` when `method_descriptor` has real string `containing_service.full_name` and `name`, else falls back to `f"/{self.service_method.name}"`.
- Update `abort(code, details)`, `set_code(code)`, `set_details(details)`:
  - Record `self._status_code = code` and `self._status_details = details` **before** delegating to `self.grpc_context` so `AccessLogMiddleware` always sees the exact final status even when `grpc_context.abort()` immediately raises `grpc.aio.AbortError`.

---

### 5.4 Module 3: `fast_grpc/middleware.py` (Redesigned)

#### `BaseMiddleware`
```python
class BaseMiddleware:
    async def __call__(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await self.dispatch(call_next, request, context)

    async def dispatch(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        if context.is_server_streaming:
            return await self.dispatch_stream(call_next, request, context)
        return await self.dispatch_unary(call_next, request, context)

    async def dispatch_unary(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await call_next(request, context)

    async def dispatch_stream(
        self,
        call_next: Callable[..., Awaitable[Any]],
        request: Any,
        context: ServiceContext,
    ) -> Any:
        return await call_next(request, context)
```
- Plain function middlewares (`async def mw(call_next, request, context) -> Any`) are first-class and require no inheritance.

#### `ExceptionMiddleware(BaseMiddleware)`
```python
class ExceptionMiddleware(BaseMiddleware):
    def __init__(
        self,
        exception_handlers: Mapping[type[Exception], ExceptionHandler] | None = None,
        *,
        debug: bool = False,
        logger: logging.Logger | None = None,
    ) -> None: ...
```
- **Resolution algorithm (`_handle_exception(self, exc: Exception, context: ServiceContext)`)**:
  1. Look up custom handler by walking `type(exc).__mro__` (first matching `cls in self._handlers`, excluding `object`/`BaseException`):
     - Call `result = await handler(exc, context)`.
     - If `isinstance(result, GRPCError)`: apply `trailing_metadata` (if set) and `await context.abort(result.code, result.details)`.
     - If handler did not abort (e.g., returned `None` without calling `await context.abort()` — defensive safety net): if `context.status_code == grpc.StatusCode.OK`, `await context.abort(grpc.StatusCode.INTERNAL, "Internal server error")`.
     - Return.
  2. Built-in default mappings (when no custom handler matched):
     - **`GRPCError`**:
       - If `exc.trailing_metadata`: `context.set_trailing_metadata(exc.trailing_metadata)`.
       - If `exc.code == grpc.StatusCode.INTERNAL`: log at `ERROR` via `self._logger.error(...)` (no payload dump).
       - `await context.abort(exc.code, exc.details)`.
     - **`ResponseValidationError`**:
       - Log full error via `self._logger.exception("Response validation failed in %s", context.full_method_name)`.
       - `details = str(exc.validation_error) if self._debug else "Internal server error"`.
       - `await context.abort(grpc.StatusCode.INTERNAL, details)`.
     - **`pydantic.ValidationError`** (request validation):
       - Build concise summary: `"; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" if err["loc"] else err["msg"] for err in exc.errors())`.
       - Log at `DEBUG` level (no traceback).
       - `await context.abort(grpc.StatusCode.INVALID_ARGUMENT, summary)`.
     - **`grpc.RpcError`** (downstream RPC errors, including `grpc.aio.AioRpcError`):
       - Extract `code = exc.code()` if callable and `isinstance(code, grpc.StatusCode)` and `code != grpc.StatusCode.OK`, else `grpc.StatusCode.INTERNAL`.
       - Extract `raw_details = exc.details()` if callable and isinstance str, else `str(exc)`.
       - If `code == grpc.StatusCode.INTERNAL` and not `self._debug`: log traceback via `self._logger.exception(...)` and mask details as `"Internal server error"`.
       - Else preserve `code` and `raw_details`.
       - `await context.abort(code, details)`.
     - **Any other unhandled `Exception`**:
       - Log traceback via `self._logger.exception("Unhandled exception in %s", context.full_method_name)` (NO plaintext request payload!).
       - `details = str(exc) if self._debug else "Internal server error"`.
       - `await context.abort(grpc.StatusCode.INTERNAL, details)`.
- **`dispatch_unary`**: wraps `await call_next(request, context)` in `try / except Exception as exc: await self._handle_exception(exc, context); return None`.
- **`dispatch_stream`**:
  - Wraps `stream = await call_next(request, context)` in `try / except Exception as exc: await self._handle_exception(exc, context); return _empty_async_iter()`.
  - Returns an async generator `_guarded()` iterating `async for item in stream: yield item` inside `try / except Exception as exc: await self._handle_exception(exc, context)` with `finally: if hasattr(stream, "aclose"): await stream.aclose()`.
- Note: `grpc.aio.AbortError` and `asyncio.CancelledError` inherit from `BaseException`, NOT `Exception`, so explicit `context.abort()`, timeouts (`DEADLINE_EXCEEDED`), and client cancellations pass straight through untouched.

#### `AccessLogMiddleware(BaseMiddleware)` & Payload Redaction
```python
DEFAULT_REDACT_FIELDS: frozenset[str] = frozenset({
    "password", "passwd", "secret", "token", "access_token",
    "refresh_token", "api_key", "apikey", "authorization",
    "credential", "private_key",
})

class AccessLogMiddleware(BaseMiddleware):
    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        level: int = logging.INFO,
        log_payload: bool = False,
        redact_fields: Collection[str] = DEFAULT_REDACT_FIELDS,
        max_payload_length: int = 1024,
    ) -> None: ...
```
- Logger defaults to `logging.getLogger("fast_grpc.access")`.
- **Metadata-only format (default, `log_payload=False`)**:
  - Unary: `f"{context.full_method_name} [{mode}] status={status.name} duration_ms={context.elapsed_time} peer={peer}"`
  - Server-Streaming: `f"{context.full_method_name} [{mode}] status={status.name} duration_ms={context.elapsed_time} items_sent={items_sent} peer={peer}"`
  - Also passes structured `extra={...}` dict (`grpc_method`, `grpc_mode`, `grpc_status`, `grpc_duration_ms`, `grpc_peer`, and `grpc_items_sent` for streaming) so JSON/structured logging formatters can consume fields directly without regex parsing!
- **Optional payload logging (`log_payload=True`)**:
  - Calls `format_redacted_message(request, redact_fields, max_payload_length)` which:
    - Returns `"<StreamingRequest>"` for `AsyncIterator` / non-`Message` requests;
    - Recursively traverses protobuf `Message` via `FieldDescriptor` (without mutating the message):
      - Any field whose `field.name.lower() in redact_set` → `"***REDACTED***"`;
      - Any map entry whose string key `.lower() in redact_set` → `"***REDACTED***"`;
      - `bytes` fields → `f"<bytes len={len(v)}>"` (never dumps raw binary);
      - Truncates formatted string to `max_payload_length` with `"..."` suffix when exceeded.
- **Cancellation tracking**: If `asyncio.CancelledError` unwinds through `dispatch_unary` or `dispatch_stream` while `context.status_code == grpc.StatusCode.OK`, records `context.set_code(grpc.StatusCode.CANCELLED)` (without touching already-closed `grpc_context`? Better: update internal `context._record_status(grpc.StatusCode.CANCELLED, "Client cancelled")` safely without calling `grpc_context.set_code` on a cancelled RPC!) and logs before re-raising.
- **Stream lifecycle**: Wraps `stream` in `_logged()` generator whose `finally` closes `stream` (`aclose()`) and emits the access log ONCE with true total `duration_ms`, `items_sent`, and final `status_code`.

---

### 5.5 Module 4: Service, App, Server, & Logging Integration

#### `fast_grpc/service.py`
- Remove hardcoded `logger.info(f"GRPC invoke ... ({message_to_str(request)}) ...")` from `UnaryUnaryMethod.__call__` and `UnaryStreamMethod.__call__`; switch `from logzero import logger` to `logger = logging.getLogger("fast_grpc.service")`.
- In `BaseMethod.serialize_response`: wrap `self.response_model.model_validate(response, from_attributes=True)` in `try / except ValidationError as exc: raise ResponseValidationError(exc) from exc`.
- **`BaseService` additions**:
  - `self.middlewares: list[Callable[..., Any]] = []`
  - `self.exception_handlers: dict[type[Exception], ExceptionHandler] = {}`
  - `add_middleware(self, middleware: Callable[..., Any]) -> None`
  - `middleware(self)` decorator
  - `add_exception_handler(self, exc_class: type[Exception], handler: ExceptionHandler) -> None` (validates `issubclass(exc_class, Exception)`)
  - `exception_handler(self, exc_class: type[Exception])` decorator
  - `copy()` copies `list(self.middlewares)` and `dict(self.exception_handlers)` onto the returned copy (while still keeping `copy.methods == {}`).
- **Unified pipeline wrapping in `bind_service_with_descriptor()` and `make_grpc_service_from_methods()`**:
  - Replace `(middlewares, server_streaming_middlewares)` dual arguments with a single `middlewares: Sequence[Callable[..., Any]] = ()` argument!
  - For unary-response methods: innermost `rpc_method = method.__call__`; wrap `for mw in reversed(middlewares): rpc_method = functools.partial(mw, rpc_method)`; handler awaits `rpc_method(request, srv_context)`.
  - For server-streaming methods:
    - Innermost `async def _invoke_stream(req, ctx): return method(req, ctx)` (returns the `AsyncGenerator` object!).
    - Wrap `for mw in reversed(middlewares): rpc_method = functools.partial(mw, rpc_method)`.
    - Outermost handler:
      ```python
      async def service_iterable_method(request, context):
          srv_context = ServiceContext(context, method, method_descriptor, timeout=effective_timeout)
          stream = await rpc_method(request, srv_context)
          async for response in stream:
              yield response
      ```

#### `fast_grpc/app.py`
- Switch `from logzero import logger` to `logger = logging.getLogger("fast_grpc.app")`.
- `__init__` adds:
  - `debug: bool = False`
  - `access_log: bool | AccessLogMiddleware = True`
- Removes `self._server_streaming_middlewares`; keeps:
  - `self._middlewares: list[Callable[..., Any]] = []` (user app-level middlewares ONLY — `AccessLogMiddleware` and `ExceptionMiddleware` are assembled cleanly at bind time!)
  - `self._exception_handlers: dict[type[Exception], ExceptionHandler] = {}`
  - `self._interceptors: list[grpc.aio.ServerInterceptor] = []`
- New & updated methods:
  - `add_middleware(self, middleware: Callable[..., Any]) -> None` & `middleware(self)` decorator (no `is_server_streaming` arg).
  - `add_exception_handler(self, exc_class: type[Exception], handler: ExceptionHandler) -> None` & `exception_handler(self, exc_class: type[Exception])` decorator.
  - `add_interceptor(self, interceptor: grpc.aio.ServerInterceptor) -> None` & `@property def interceptors(self) -> tuple[grpc.aio.ServerInterceptor, ...]`.
  - `add_service(self, service: BaseService) -> None`: preserves `service.middlewares` and `service.exception_handlers` (on merge into existing `full_name`, appends non-duplicate middlewares and updates exception handlers).
  - Internal `_build_service_middlewares(self, service: BaseService) -> list[Callable[..., Any]]`:
    - Builds the exact onion stack for `service`:
      1. Optional `AccessLogMiddleware`: if `self._access_log is True` → `AccessLogMiddleware()`; if `isinstance(self._access_log, AccessLogMiddleware)` → `self._access_log`; if `False` → omit.
      2. `ExceptionMiddleware(merged_handlers, debug=self._debug)` where `merged_handlers = {**self._exception_handlers, **service.exception_handlers}` (service overrides app, and `ExceptionMiddleware` resolves service handlers before app handlers cleanly — wait: what if App registers `BaseError` and Service registers `SubError`? MRO walk finds `SubError` first! What if Service registers `BaseError` and App registers `SubError`? Walking Service handlers by MRO FIRST, then App handlers by MRO SECOND guarantees Service-level overrides ALWAYS beat App-level handlers even across subclass hierarchies! Let's pass `service_handlers` and `app_handlers` cleanly OR pass an ordered sequence of handler maps `(service.exception_handlers, self._exception_handlers)` to `ExceptionMiddleware`!).
         - **Pinned rule (Our Call)**: `ExceptionMiddleware` checks `service_handlers` via MRO first, then `app_handlers` via MRO, then built-in defaults.
      3. `*self._middlewares` (App middlewares in registration order).
      4. `*service.middlewares` (Service middlewares in registration order).

#### `fast_grpc/server.py`, `fast_grpc/utils.py`, `fast_grpc/__init__.py`
- `fast_grpc/server.py`:
  - Replace `logzero` with `logger = logging.getLogger("fast_grpc.server")`.
  - In `ServerRunner.__init__`: read `app_interceptors = tuple(getattr(self.app, "interceptors", ()))`. If `server is not None` and `(self.config.interceptors is not None or app_interceptors)`: raise `ValueError(...)`.
  - In `ServerRunner._build_server()`: pass `combined_interceptors = app_interceptors + tuple(self.config.interceptors or ())` (or `None` if empty) to `grpc.aio.server(interceptors=combined_interceptors, ...)`.
- `fast_grpc/utils.py`: replace `logzero` with `logger = logging.getLogger("fast_grpc.utils")`.
- `fast_grpc/__init__.py`:
  - Attach `logging.getLogger("fast_grpc").addHandler(logging.NullHandler())`.
  - Export `GRPCError`, `ResponseValidationError`, `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware`.

---

## 6. Testing Strategy

### 6.1 Unit Tests
- **`tests/test_exceptions.py`** (New): `GRPCError` validation (rejects `StatusCode.OK`), `trailing_metadata`, `ResponseValidationError`, MRO & service-over-app exception handler precedence.
- **`tests/test_middleware.py`** (Rewritten for Stage 3):
  - Unified function middleware & `BaseMiddleware` (`dispatch` vs `dispatch_unary`/`dispatch_stream`) working on BOTH unary and streaming RPCs with a single registration.
  - `ExceptionMiddleware`:
    - `GRPCError` (code, details, trailing_metadata; no error traceback for non-`INTERNAL`).
    - Request `pydantic.ValidationError` → `INVALID_ARGUMENT` with concise summary.
    - `ResponseValidationError` → `INTERNAL` (masked when `debug=False`, detailed when `debug=True`).
    - Downstream `grpc.RpcError` (`NOT_FOUND` preserved; `INTERNAL` masked when `debug=False`).
    - Unhandled `Exception` → `INTERNAL` with `"Internal server error"` when `debug=False`, `str(exc)` when `debug=True`.
    - Custom handler returning `GRPCError` vs calling `await context.abort(...)` vs returning `None` (safety net).
    - Service handler precedence over App handler across subclass MRO.
    - Mid-stream exception in `dispatch_stream` caught and aborted with `aclose()` cleanup.
    - `AbortError` (`BaseException`) and `CancelledError` pass through untouched.
  - `AccessLogMiddleware`:
    - Default `log_payload=False` logs metadata (`full_method_name`, mode, status, duration, peer, structured `extra`) and NEVER includes request field values (e.g. secret password!).
    - `log_payload=True` redacts nested message fields and map keys matching `redact_fields` (case-insensitive) to `"***REDACTED***"`, masks `bytes` as `<bytes len=...>`, truncates long payloads, and does NOT mutate the original protobuf message.
    - Streaming RPC logs ONCE after stream completion with accurate `items_sent` and final `status_code` (including `CANCELLED` on `CancelledError`).
- **`tests/test_service.py`, `tests/test_app.py`, `tests/test_server.py`, `tests/test_context.py`**:
  - `Service` middleware & exception handler registration, `copy()` preservation, `add_service()` merging without mutating input.
  - Onion execution order verification (`AccessLog → Exception → App MW → Service MW → Method`).
  - `app.add_interceptor()` merging with `ServerConfig.interceptors`, and rejection with external `server`.
  - `ServiceContext`: `state`, `status_code`/`status_details` tracking on `abort`/`set_code`, `full_method_name`, `is_server_streaming`/`is_client_streaming`.
  - Verify `logzero` is absent from `pyproject.toml` and `fast_grpc/` imports, and `"fast_grpc"` logger has `NullHandler`.

### 6.2 Real End-to-End Integration Tests (`tests/test_e2e.py`)
1. **Single unified auth middleware protects all 4 RPC modes**: Register ONE `@app.middleware()` checking `authorization` metadata and raising `GRPCError(UNAUTHENTICATED)` → verify unauthenticated calls fail with `UNAUTHENTICATED` on unary-unary, unary-stream, stream-unary, AND stream-stream, while authenticated calls succeed and read `context.state.user` across all 4 modes!
2. **Service-scoped middleware & exception handlers**: App with `PublicSvc` (no auth) and `AdminSvc` (with `@admin_svc.middleware()` + `@admin_svc.exception_handler(DomainError)`) → `PublicSvc` succeeds without auth; `AdminSvc` enforces auth and maps `DomainError` to `FAILED_PRECONDITION` with custom trailing metadata!
3. **Built-in error mappings & `debug=False` vs `debug=True` E2E**:
   - Invalid request input triggering `ValidationError` → client receives `StatusCode.INVALID_ARGUMENT`.
   - Endpoint returning invalid response triggering `ResponseValidationError` → client receives `StatusCode.INTERNAL` with `"Internal server error"` (`debug=False`).
   - Unhandled `RuntimeError("db password=123")` → client receives `StatusCode.INTERNAL` with `"Internal server error"` when `debug=False`, and `"db password=123"` when `debug=True`.
   - Mid-stream `GRPCError(RESOURCE_EXHAUSTED)` after yielding 1 item → client receives item 1 then `RESOURCE_EXHAUSTED`.
4. **Native `grpc.aio.ServerInterceptor` + `AccessLogMiddleware` E2E**:
   - Register a real `grpc.aio.ServerInterceptor` via `app.add_interceptor()` and capture `fast_grpc.access` log records via `caplog` → verify interceptor executes before app middleware, access log captures real final `status=OK` / `status=UNAUTHENTICATED` / `items_sent=3`, and secret fields never appear in logs (both with `log_payload=False` and with `log_payload=True` redaction).

---

## 7. What's Left to the Builder

- Exact formatting details of `format_redacted_message()` (e.g., compact dict-like string vs key=value format) as long as redacted values appear as `"***REDACTED***"`, bytes as `<bytes len=...>`, and output length is capped at `max_payload_length`.
- Exact internal helper organization inside `middleware.py` and `exceptions.py`.
- Updating `examples/` or `README.md` only if `ruff`/`mypy` requires it (no unrelated doc rewrites).
- Commit granularity across tasks.
