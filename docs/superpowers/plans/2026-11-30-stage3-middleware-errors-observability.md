# Stage 3: Unified Middleware, Customizable Exception Mapping, & Standard Observability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Unify all 4 gRPC RPC modes under a single middleware pipeline with service-level scoping and native `grpc.aio.ServerInterceptor` passthrough, add first-class `GRPCError` + customizable app/service exception handlers, remove `logzero` in favor of stdlib `logging`, and replace hardcoded plaintext request logging with a configurable, redacting `AccessLogMiddleware`.

**Architecture:** One unified middleware signature (`async def mw(call_next, request, context)`) handles both unary (`Message`) and server-streaming (`AsyncIterator[Message]`) RPCs via `BaseMiddleware`. At bind time, `FastGRPC` assembles a per-service onion stack: `ServerInterceptor → AccessLogMiddleware → ExceptionMiddleware(service_handlers, app_handlers, debug) → App Middlewares → Service Middlewares → Method`. All framework logging uses stdlib `logging` (`NullHandler` on `"fast_grpc"`).

**Tech Stack:** Python `>=3.10`, `grpcio >=1.60.0`, `protobuf >=4.21.1`, Pydantic v2, Python stdlib `logging`, `pytest`/`pytest-asyncio`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-11-29-stage3-middleware-errors-observability-design.md`

## Global Constraints

- Remove `logzero` completely from `pyproject.toml` and every file in `fast_grpc/`; attach only `logging.NullHandler()` to `logging.getLogger("fast_grpc")` in `fast_grpc/__init__.py` (never attach handlers to the root logger).
- Remove `is_server_streaming` from `FastGRPC.add_middleware()` / `middleware()`, and remove `ServerErrorMiddleware` / `ServerStreamingErrorMiddleware`.
- Default `FastGRPC(debug=False)` MUST mask unhandled `Exception` and `ResponseValidationError` details as `"Internal server error"` (expose `str(exc)` only when `debug=True`).
- Default `FastGRPC(access_log=True)` MUST log metadata only (`log_payload=False`) — never dump plaintext request/response payloads by default.
- Never catch `BaseException` (`grpc.aio.AbortError`, `asyncio.CancelledError`) inside `ExceptionMiddleware`.
- Stay strictly within Stage 3 scope: do NOT alter `ClientBuilder` (Stage 4), `schema.py`, `descriptor.py`, `codec.py`, or `cli.py`.

## Review Focus

1. **Client-stream `ValidationError` vs server `ResponseValidationError`** — Invalid input yielded in `stream_unary`/`stream_stream` must map to `INVALID_ARGUMENT`, whereas an invalid endpoint return value must raise `ResponseValidationError` and map to `INTERNAL` (never blaming the client). (Pinned in Tasks 2, 3, 5)
2. **Custom exception handler that forgets to abort (`return None` without calling `await context.abort`)** — `ExceptionMiddleware` must fall back to `await context.abort(INTERNAL, "Internal server error")` if `context.status_code == OK`, so an RPC never silently returns `OK` with `None`. (Pinned in Task 2)
3. **Service-level broad handler vs App-level subclass handler** — When `Service` registers `BaseDomainError` and `App` registers `SubDomainError(BaseDomainError)`, raising `SubDomainError` in that `Service` must dispatch to `Service`'s handler first (scope precedence: Service MRO → App MRO → built-in defaults). (Pinned in Task 2)
4. **`AccessLogMiddleware(log_payload=True)` on nested secrets, map secrets, and raw `bytes` without mutating the request** — Must redact nested message fields and map keys matching `redact_fields` (case-insensitively) to `"***REDACTED***"`, mask `bytes` as `<bytes len=...>`, truncate to `max_payload_length`, and leave the original protobuf message untouched for the endpoint. (Pinned in Task 2)
5. **`AccessLogMiddleware` on client-cancelled streaming RPC (`CancelledError`) and early middleware rejection (`GRPCError` before stream starts)** — Must close underlying streams via `aclose()`, log `status=CANCELLED` with accurate `items_sent` on mid-stream cancel, and log `status=UNAUTHENTICATED` with `items_sent=0` on early abort. (Pinned in Task 2)

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `fast_grpc/exceptions.py` | Create | `GRPCError`, `ResponseValidationError`, `ExceptionHandler` type alias |
| `fast_grpc/context.py` | Modify | Add `state`, `status_code`, `status_details`, `is_server_streaming`, `is_client_streaming`, `full_method_name`, `_record_status`; record status before delegating `abort`/`set_code`/`set_details` |
| `fast_grpc/middleware.py` | Rewrite | `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware`, `DEFAULT_REDACT_FIELDS`, `format_redacted_message` |
| `fast_grpc/service.py` | Modify | Wrap response validation failures in `ResponseValidationError`; remove hardcoded payload `logger.info`; switch to stdlib `logging`; add service `middlewares`/`exception_handlers` (preserved in `copy()`); unify binding pipeline to single `middlewares` sequence |
| `fast_grpc/app.py` | Modify | Switch to stdlib `logging`; add `debug`, `access_log`, `add_exception_handler`/`exception_handler`, `add_interceptor`/`interceptors`; unify `add_middleware`/`middleware`; merge service middlewares/handlers in `add_service`; assemble per-service onion in `_build_service_middlewares` |
| `fast_grpc/server.py` | Modify | Switch to stdlib `logging`; merge `app.interceptors + config.interceptors` (rejecting external `server` when `app.interceptors` is non-empty) |
| `fast_grpc/utils.py` | Modify | Switch from `logzero` to stdlib `logging.getLogger("fast_grpc.utils")` |
| `fast_grpc/__init__.py` | Modify | Attach `NullHandler` to `"fast_grpc"` logger; export `GRPCError`, `ResponseValidationError`, `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware` |
| `pyproject.toml` | Modify | Remove `logzero` dependency |
| `tests/test_exceptions.py` | Create | Unit tests for `GRPCError` & `ResponseValidationError` |
| `tests/test_middleware.py` | Rewrite | Comprehensive unit tests for unified middleware, `BaseMiddleware`, `ExceptionMiddleware`, and `AccessLogMiddleware` |
| `tests/test_context.py`, `tests/test_service.py`, `tests/test_app.py`, `tests/test_server.py`, `tests/test_e2e.py` | Modify | Update tests for unified middleware + stdlib `logging` and add 4 Stage 3 E2E tests |

---

### Task 1: First-Class Exceptions (`fast_grpc/exceptions.py`) & `ServiceContext` Observability (`fast_grpc/context.py`)

**Files:**
- Create: `fast_grpc/exceptions.py`
- Modify: `fast_grpc/context.py:1-93`
- Create: `tests/test_exceptions.py`
- Modify: `tests/test_context.py`

**Interfaces:**
- Consumes: `grpc.StatusCode`, `pydantic.ValidationError`
- Produces:
  ```python
  # fast_grpc/exceptions.py
  class GRPCError(Exception):
      code: grpc.StatusCode
      details: str
      trailing_metadata: tuple[tuple[str, str | bytes], ...] | None
      def __init__(
          self,
          code: grpc.StatusCode = grpc.StatusCode.INTERNAL,
          details: str = "",
          *,
          trailing_metadata: Sequence[tuple[str, str | bytes]] | None = None,
      ) -> None: ...

  class ResponseValidationError(Exception):
      validation_error: ValidationError
      def __init__(self, validation_error: ValidationError) -> None: ...

  ExceptionHandler = Callable[[Any, "ServiceContext"], Awaitable[GRPCError | None]]

  # fast_grpc/context.py (additions to ServiceContext)
  state: SimpleNamespace
  @property
  def status_code(self) -> grpc.StatusCode: ...
  @property
  def status_details(self) -> str: ...
  @property
  def is_server_streaming(self) -> bool: ...
  @property
  def is_client_streaming(self) -> bool: ...
  @property
  def full_method_name(self) -> str: ...
  def _record_status(self, code: grpc.StatusCode, details: str = "") -> None: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_exceptions.py` and `tests/test_context.py`**

In `tests/test_exceptions.py`:
```python
import grpc
import pytest
from pydantic import BaseModel, ValidationError
from fast_grpc.exceptions import GRPCError, ResponseValidationError


def test_grpc_error_valid_and_invalid_codes():
    err = GRPCError(
        grpc.StatusCode.NOT_FOUND,
        "user 42 missing",
        trailing_metadata=[("x-reason", "missing")],
    )
    assert err.code == grpc.StatusCode.NOT_FOUND
    assert err.details == "user 42 missing"
    assert err.trailing_metadata == (("x-reason", "missing"),)
    assert "NOT_FOUND" in str(err)

    with pytest.raises(ValueError, match="OK"):
        GRPCError(grpc.StatusCode.OK, "invalid")
    with pytest.raises(ValueError, match="StatusCode"):
        GRPCError("NOT_FOUND")  # type: ignore


def test_response_validation_error_wraps_validation_error():
    class M(BaseModel):
        count: int

    with pytest.raises(ValidationError) as exc_info:
        M.model_validate({"count": "not-an-int"})
    wrapped = ResponseValidationError(exc_info.value)
    assert wrapped.validation_error is exc_info.value
```

In `tests/test_context.py`, add tests for `state`, `status_code`/`status_details` recorded BEFORE `grpc_context.abort` raises, `is_server_streaming`/`is_client_streaming`, and `full_method_name` (both real descriptor with `containing_service` and fallback):
```python
async def test_service_context_state_streaming_and_status_tracking(mock_grpc_context):
    from google.protobuf import wrappers_pb2

    class FakeAbortError(BaseException):
        pass

    mock_grpc_context.abort = AsyncMock(side_effect=FakeAbortError())
    md = Mock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    md.name = "Watch"
    md.containing_service = Mock(full_name="pkg.Events")
    method = Mock(name="Watch", is_response_iterable=True, is_request_iterable=False)
    method.name = "Watch"

    ctx = ServiceContext(mock_grpc_context, method, md)
    assert ctx.status_code == grpc.StatusCode.OK
    assert ctx.status_details == ""
    assert ctx.is_server_streaming is True
    assert ctx.is_client_streaming is False
    assert ctx.full_method_name == "/pkg.Events/Watch"
    ctx.state.user = "alice"
    assert ctx.state.user == "alice"

    ctx.set_code(grpc.StatusCode.PERMISSION_DENIED)
    ctx.set_details("denied")
    assert ctx.status_code == grpc.StatusCode.PERMISSION_DENIED
    assert ctx.status_details == "denied"

    with pytest.raises(FakeAbortError):
        await ctx.abort(grpc.StatusCode.NOT_FOUND, "missing")
    assert ctx.status_code == grpc.StatusCode.NOT_FOUND
    assert ctx.status_details == "missing"
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_exceptions.py tests/test_context.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.exceptions'`, missing `ServiceContext` properties)

- [ ] **Step 3: Implement `fast_grpc/exceptions.py` and update `fast_grpc/context.py`**

1. Create `fast_grpc/exceptions.py` implementing `GRPCError`, `ResponseValidationError`, and `ExceptionHandler` per the Interfaces block.
2. In `fast_grpc/context.py`: add `self.state = SimpleNamespace()`, `self._status_code = grpc.StatusCode.OK`, `self._status_details = ""`, properties `status_code`, `status_details`, `is_server_streaming`, `is_client_streaming`, `full_method_name`, helper `_record_status(code, details="")`, and record status inside `abort()`, `set_code()`, `set_details()` BEFORE calling `self.grpc_context`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_exceptions.py tests/test_context.py -v && poetry run mypy fast_grpc/exceptions.py fast_grpc/context.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/exceptions.py fast_grpc/context.py tests/test_exceptions.py tests/test_context.py
git commit -m "feat(exceptions,context): add GRPCError, ResponseValidationError, and ServiceContext status/state tracking"
```

---

### Task 2: Unified Middleware, `ExceptionMiddleware`, & `AccessLogMiddleware` (`fast_grpc/middleware.py`)

**Files:**
- Rewrite: `fast_grpc/middleware.py`
- Rewrite: `tests/test_middleware.py`

**Interfaces:**
- Consumes: `GRPCError`, `ResponseValidationError`, `ExceptionHandler`, `ServiceContext` (Task 1)
- Produces:
  ```python
  class BaseMiddleware:
      async def __call__(self, call_next, request, context: ServiceContext) -> Any: ...
      async def dispatch(self, call_next, request, context: ServiceContext) -> Any: ...
      async def dispatch_unary(self, call_next, request, context: ServiceContext) -> Any: ...
      async def dispatch_stream(self, call_next, request, context: ServiceContext) -> Any: ...

  class ExceptionMiddleware(BaseMiddleware):
      def __init__(
          self,
          handler_scopes: Sequence[Mapping[type[Exception], ExceptionHandler]] = (),
          *,
          exception_handlers: Mapping[type[Exception], ExceptionHandler] | None = None,
          debug: bool = False,
          logger: logging.Logger | None = None,
      ) -> None: ...

  DEFAULT_REDACT_FIELDS: frozenset[str]

  def format_redacted_message(
      message_or_iter: Any,
      redact_fields: Collection[str] = DEFAULT_REDACT_FIELDS,
      max_length: int = 1024,
  ) -> str: ...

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

- [ ] **Step 1: Write failing tests in `tests/test_middleware.py` (pinning Review Focus items #1–#5)**

Cover all cases cleanly:
- `test_base_middleware_unified_dispatch_and_specialized_hooks`: overriding `dispatch` handles both unary & streaming; overriding `dispatch_unary` / `dispatch_stream` routes based on `context.is_server_streaming`.
- `test_exception_middleware_grpc_error_and_trailing_metadata`: `GRPCError(NOT_FOUND, "gone", trailing_metadata=[("k", "v")])` sets trailing metadata and aborts with `NOT_FOUND` (no ERROR log); `GRPCError(INTERNAL, "x")` logs ERROR and aborts with `INTERNAL`.
- `test_exception_middleware_request_vs_response_validation_error`: `pydantic.ValidationError` → `INVALID_ARGUMENT` with concise `loc: msg` summary (no ERROR log); `ResponseValidationError` → `INTERNAL` with `"Internal server error"` (`debug=False`) vs detailed error (`debug=True`), logged at ERROR.
- `test_exception_middleware_downstream_rpc_error`: fake `grpc.RpcError` with `code() == NOT_FOUND` & `details() == "upstream missing"` → preserved as `NOT_FOUND`; `code() == INTERNAL` masked as `"Internal server error"` when `debug=False`.
- `test_exception_middleware_unhandled_exception_debug_toggle`: `RuntimeError("secret")` → `INTERNAL` with `"Internal server error"` (`debug=False`) vs `"secret"` (`debug=True`), logged to `fast_grpc.error` without request payload.
- `test_exception_middleware_service_scope_beats_app_scope_across_mro`: `Service` registers `BaseDomainError`, `App` registers `SubDomainError(BaseDomainError)` → raising `SubDomainError` dispatches to `Service`'s handler first; within a single scope, MRO matches `SubDomainError` before `BaseDomainError`.
- `test_exception_middleware_custom_handler_missing_abort_safety_net`: handler returning `GRPCError` aborts with that error; handler calling `await context.abort(...)` directly aborts cleanly; handler returning `None` without calling `abort` triggers defensive `INTERNAL` abort.
- `test_exception_middleware_streaming_mid_stream_and_base_exception_passthrough`: mid-stream `GRPCError` aborts & calls `aclose()` on underlying stream; `BaseException` (`FakeAbortError` / `asyncio.CancelledError`) passes straight through untouched.
- `test_access_log_default_metadata_only_hides_payload`: logs `full_method_name`, mode, `status=OK`, `duration_ms`, `peer`, and structured `extra` dict (`grpc_method`, `grpc_mode`, `grpc_status`, `grpc_duration_ms`, `grpc_peer`), and NEVER contains request secret values.
- `test_access_log_payload_redaction_nested_map_bytes_non_mutating`: with `log_payload=True`, redacts nested message field `password`, map key `"API_KEY"`, masks `bytes` as `<bytes len=4>`, truncates long text to `max_payload_length` with `"..."`, and asserts original protobuf message fields are completely unchanged.
- `test_access_log_streaming_cancellation_and_early_abort`: normal stream logs once at completion with `items_sent=2`; mid-stream `asyncio.CancelledError` closes underlying stream (`aclose()`), records `status=CANCELLED`, logs `items_sent=1`, and re-raises; early abort before stream creation logs `status=UNAUTHENTICATED` and `items_sent=0`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_middleware.py -v`
Expected: FAIL (`ImportError` for `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware`, `format_redacted_message`)

- [ ] **Step 3: Implement `fast_grpc/middleware.py`**

Implement `BaseMiddleware`, `ExceptionMiddleware`, `DEFAULT_REDACT_FIELDS`, `format_redacted_message`, and `AccessLogMiddleware` per Spec Section 5.4:
- In `ExceptionMiddleware`: normalize scopes as `tuple(handler_scopes) + ((exception_handlers,) if exception_handlers else ())`. For handler lookup, iterate each scope in order and walk `for cls in type(exc).__mro__` (stopping at `BaseException`/`object`).
- In `format_redacted_message`: traverse protobuf `Message` via `message.DESCRIPTOR.fields` without mutating `message`, checking `field.name.lower() in redact_set`, map entry string keys `.lower() in redact_set`, `TYPE_BYTES` → `f"<bytes len={len(val)}>"`, and truncating formatted string at `max_length` with `"..."`.
- In `AccessLogMiddleware`: default logger `logging.getLogger("fast_grpc.access")`; never call `grpc_context.set_code` on `CancelledError` (use `context._record_status(grpc.StatusCode.CANCELLED, "Client cancelled")` when `context.status_code == grpc.StatusCode.OK`).

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_middleware.py -v && poetry run mypy fast_grpc/middleware.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/middleware.py tests/test_middleware.py
git commit -m "feat(middleware): add unified BaseMiddleware, ExceptionMiddleware, and redacting AccessLogMiddleware"
```

---

### Task 3: Service-Level Middleware, Exception Handlers & Unified Pipeline (`fast_grpc/service.py`)

**Files:**
- Modify: `fast_grpc/service.py`
- Modify: `tests/test_service.py`

**Interfaces:**
- Consumes: `ResponseValidationError`, `ExceptionHandler` (Task 1); unified middleware protocol (Task 2)
- Produces:
  ```python
  class BaseService(ABC):
      middlewares: list[Callable[..., Any]]
      exception_handlers: dict[type[Exception], ExceptionHandler]
      def add_middleware(self, middleware: Callable[..., Any]) -> None: ...
      def middleware(self) -> Callable[[Callable[..., Any]], Callable[..., Any]]: ...
      def add_exception_handler(self, exc_class: type[Exception], handler: ExceptionHandler) -> None: ...
      def exception_handler(self, exc_class: type[Exception]) -> Callable[[ExceptionHandler], ExceptionHandler]: ...
      def bind_to_server(
          self,
          server: Any,
          middlewares: Sequence[Callable[..., Any]] | None = None,
          default_timeout: float | None = None,
          **kwargs: Any,
      ) -> BoundService | None: ...

  def bind_service_with_descriptor(
      service: BaseService,
      server: Any,
      service_descriptor: ServiceDescriptor,
      descriptor_pool: descriptor_pool.DescriptorPool,
      middlewares: Sequence[Callable[..., Any]],
      default_timeout: float | None = None,
  ) -> BoundService | None: ...

  def make_grpc_service_from_methods(
      pb2: Any,
      service_name: str,
      interface_class: type,
      methods: Dict[str, MethodType],
      middlewares: Sequence[Callable[..., Any]],
      resolved_timeouts: dict[str, float | None] | None = None,
  ) -> type: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_service.py`**

Add tests pinning:
- `test_service_middleware_and_exception_handler_registration_and_copy`: `@srv.middleware()`, `srv.add_middleware(...)`, `@srv.exception_handler(ValueError)` stored; invalid non-`Exception` class rejected with `TypeError`; `srv.copy()` preserves independent copies of `middlewares` and `exception_handlers` (mutating copy does not mutate original).
- `test_serialize_response_wraps_validation_error_in_response_validation_error`: returning invalid object (`{"reply": 123}` or object missing required field) raises `ResponseValidationError` wrapping `pydantic.ValidationError`.
- `test_unified_middleware_wraps_both_unary_and_streaming_via_single_list`: calling `bind_service_with_descriptor` and `make_grpc_service_from_methods` with a single `middlewares=[unified_mw]` intercepts both `UnaryUnaryMethod` and `UnaryStreamMethod`.
- `test_method_call_does_not_log_request_payload`: calling `UnaryUnaryMethod` / `UnaryStreamMethod` with `caplog` at `INFO` emits ZERO payload-containing `GRPC invoke` logs.
- Update existing `test_unary_stream_timeout_aborts_mid_stream` / `test_unary_stream_timeout_cancels_hung_generator_and_closes` / `test_make_grpc_service_from_methods` for removed `ServerStreamingErrorMiddleware` (using `ExceptionMiddleware`) and unified `middlewares` signature.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_service.py -v`
Expected: FAIL

- [ ] **Step 3: Update `fast_grpc/service.py`**

1. Replace `from logzero import logger` with `logger = logging.getLogger("fast_grpc.service")`; remove `message_to_str` import and remove the two hardcoded `logger.info(f"GRPC invoke ...")` calls in `UnaryUnaryMethod.__call__` and `UnaryStreamMethod.__call__`.
2. In `BaseMethod.serialize_response`: wrap `self.response_model.model_validate(...)` in `try / except ValidationError as exc: raise ResponseValidationError(exc) from exc`.
3. Add `self.middlewares`, `self.exception_handlers`, `add_middleware`, `middleware`, `add_exception_handler` (validating `isinstance(exc_class, type) and issubclass(exc_class, Exception)` → else `TypeError`), and `exception_handler` to `BaseService`; preserve `list(self.middlewares)` and `dict(self.exception_handlers)` in `BaseService.copy()`, `Service.copy()`, and `Pb2Service.copy()`.
4. Unify `middlewares: Sequence[Callable[..., Any]]` in `bind_service_with_descriptor`, `make_grpc_service_from_methods`, `BaseService.bind_to_server`, `Service.bind_to_server`, `Pb2Service.bind_to_server`, and `add_to_server`:
   - For server-streaming methods, create innermost `async def _invoke_stream(req, ctx): return method(req, ctx)`, wrap with `for mw in reversed(middlewares): rpc_method = functools.partial(mw, rpc_method)`, and in outermost handler do `stream = await rpc_method(request, srv_context); async for response in stream: yield response`.
   - For standalone `Service.bind_to_server` / `Pb2Service.bind_to_server` (when `middlewares is None`), default to `self.middlewares`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_service.py -v && poetry run mypy fast_grpc/service.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/service.py tests/test_service.py
git commit -m "feat(service): add service-level middlewares/exception handlers, unified pipeline, and ResponseValidationError"
```

---

### Task 4: `FastGRPC` Onion Assembly, Interceptors, `ServerRunner` Merge & Remove `logzero`

**Files:**
- Modify: `fast_grpc/app.py`
- Modify: `fast_grpc/server.py`
- Modify: `fast_grpc/utils.py`
- Modify: `fast_grpc/__init__.py`
- Modify: `pyproject.toml`
- Modify: `tests/test_app.py`, `tests/test_server.py`

**Interfaces:**
- Consumes: `GRPCError`, `ResponseValidationError`, `ExceptionHandler` (Task 1); `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware` (Task 2); unified `BaseService` / `bind_service_with_descriptor` (Task 3)
- Produces:
  - `FastGRPC(..., debug: bool = False, access_log: bool | AccessLogMiddleware = True)`
  - `FastGRPC.add_middleware(mw)`, `@app.middleware()`, `add_exception_handler(exc_class, handler)`, `@app.exception_handler(exc_class)`, `add_interceptor(interceptor)`, `@property interceptors -> tuple[grpc.aio.ServerInterceptor, ...]`
  - `FastGRPC._build_service_middlewares(service) -> list[Callable[..., Any]]` assembling `[AccessLog?, ExceptionMiddleware((service.exception_handlers, app._exception_handlers), debug=debug), *app._middlewares, *service.middlewares]`
  - `ServerRunner` merging `app.interceptors + config.interceptors` (and raising `ValueError` if external `server` is passed when `app.interceptors` is non-empty)
  - `fast_grpc/__init__.py` attaches `NullHandler` to `"fast_grpc"` logger and exports `GRPCError`, `ResponseValidationError`, `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware`
  - Zero `logzero` references anywhere in `fast_grpc/` or `pyproject.toml`.

- [ ] **Step 1: Write failing tests in `tests/test_app.py` and `tests/test_server.py`**

In `tests/test_app.py`:
- Update `test_add_middleware` / `test_middleware_decorator` for unified single-pipeline registration (assert `add_middleware(mw, is_server_streaming=True)` raises `TypeError`).
- Add:
  - `test_fastgrpc_debug_access_log_and_exception_handlers`: verifies `debug`, `access_log` (`True`, `False`, custom `AccessLogMiddleware`), `@app.exception_handler(...)`, and `_build_service_middlewares(svc)` exact onion order `[AccessLog, Exception, *app_mw, *svc_mw]`.
  - `test_add_service_preserves_and_merges_middlewares_and_exception_handlers`: merging two services with same `full_name` appends non-duplicate middlewares and updates exception handlers without mutating caller objects.
  - `test_add_interceptor_and_public_exports_and_stdlib_logging`: verifies `app.add_interceptor(...)` stored on `app.interceptors`; verifies `GRPCError`, `ResponseValidationError`, `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware` exported from `fast_grpc`; verifies `logging.getLogger("fast_grpc")` has a `NullHandler` and `logzero` is absent from `pyproject.toml`.
- In `tests/test_server.py`:
  - `test_server_runner_merges_app_and_config_interceptors`: asserts `grpc.aio.server(interceptors=(app_ic, cfg_ic), ...)` is called with merged tuple; asserts passing external `server` with non-empty `app.interceptors` raises `ValueError`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_app.py tests/test_server.py -v`
Expected: FAIL

- [ ] **Step 3: Update `app.py`, `server.py`, `utils.py`, `__init__.py`, and `pyproject.toml`**

1. Replace `from logzero import logger` with `logger = logging.getLogger("fast_grpc.<module>")` in `app.py`, `server.py`, and `utils.py`; remove `logzero` from `pyproject.toml`.
2. In `fast_grpc/app.py`:
   - Add `debug: bool = False` and `access_log: bool | AccessLogMiddleware = True` to `__init__` (validating `isinstance(access_log, (bool, AccessLogMiddleware))`).
   - Replace dual middleware lists with `self._middlewares: list[Callable[..., Any]] = []`, `self._exception_handlers: dict[type[Exception], ExceptionHandler] = {}`, `self._interceptors: list[grpc.aio.ServerInterceptor] = []`.
   - Implement unified `add_middleware`, `middleware`, `add_exception_handler`, `exception_handler`, `add_interceptor`, `interceptors` property, `_build_service_middlewares(service)`, and update `add_service` (preserving & merging `middlewares` and `exception_handlers`) and `add_to_server` (passing `self._build_service_middlewares(svc)`).
3. In `fast_grpc/server.py`:
   - Read `app_interceptors = tuple(getattr(self.app, "interceptors", ()))`.
   - Reject external `server` when `app_interceptors` is non-empty (alongside existing `config.interceptors` check).
   - Merge `combined_interceptors = app_interceptors + tuple(self.config.interceptors or ())` and pass `combined_interceptors or None` to `grpc.aio.server(...)`.
4. In `fast_grpc/__init__.py`: attach `logging.getLogger("fast_grpc").addHandler(logging.NullHandler())` and export `GRPCError`, `ResponseValidationError`, `BaseMiddleware`, `ExceptionMiddleware`, `AccessLogMiddleware`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_app.py tests/test_server.py -v && poetry run mypy fast_grpc`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/app.py fast_grpc/server.py fast_grpc/utils.py fast_grpc/__init__.py pyproject.toml tests/test_app.py tests/test_server.py
git commit -m "feat(app,server): assemble unified middleware onion, support interceptors, and replace logzero with stdlib logging"
```

---

### Task 5: End-to-End Stage 3 Integration Tests (`tests/test_e2e.py`) & Full Verification

**Files:**
- Modify: `tests/test_e2e.py`

**Interfaces:**
- Consumes: Complete Stage 3 public API (`FastGRPC`, `Service`, `ServerConfig`, `ServerRunner`, `ServiceContext`, `GRPCError`, `BaseMiddleware`, `AccessLogMiddleware`) + real `grpc.aio.ServerInterceptor`, `caplog`
- Produces: 4 real-network E2E tests covering unified auth across 4 RPC modes, service-scoped middleware & exception handlers, built-in error mappings + `debug` toggle, and native `ServerInterceptor` + redacted `AccessLogMiddleware`.

- [ ] **Step 1: Add the 4 Stage 3 E2E tests in `tests/test_e2e.py`**

1. `test_e2e_unified_auth_middleware_protects_all_four_rpc_modes(tmp_path)`:
   - Register ONE `@app.middleware()` checking `context.metadata.get("authorization") == "Bearer secret"`, raising `GRPCError(grpc.StatusCode.UNAUTHENTICATED, "missing or invalid token")` otherwise, and setting `context.state.user = "alice"`.
   - Define all 4 RPC modes (`unary_unary`, `unary_stream`, `stream_unary`, `stream_stream`), each echoing `context.state.user`.
   - Verify unauthenticated calls fail with `StatusCode.UNAUTHENTICATED` on ALL 4 modes, and authenticated calls succeed with `"alice"` on ALL 4 modes!
2. `test_e2e_service_scoped_middleware_and_exception_handlers(tmp_path)`:
   - `PublicSvc` (no auth middleware) + `AdminSvc` (with `@admin.middleware()` checking `x-admin == "1"` and `@admin.exception_handler(DomainError)` returning `GRPCError(grpc.StatusCode.FAILED_PRECONDITION, f"admin:{exc}", trailing_metadata=[("x-err-code", "E_DOMAIN")])`) mounted on one `FastGRPC` app.
   - Verify `PublicSvc` succeeds with no headers; `AdminSvc` rejects missing `x-admin` with `PERMISSION_DENIED`; `AdminSvc` with `x-admin: 1` maps `DomainError("locked")` to `FAILED_PRECONDITION`, detail `"admin:locked"`, and trailing metadata `("x-err-code", "E_DOMAIN")`.
3. `test_e2e_builtin_error_mappings_and_debug_mode(tmp_path)`:
   - Unary endpoint AND `stream_unary` endpoint with constrained Pydantic model (`age: Annotated[int, Field(ge=0), ProtoField(1)]`) receiving `-1` → client receives `StatusCode.INVALID_ARGUMENT` on both unary and client-streaming requests.
   - Endpoint returning invalid response dict (`{"reply": None}`) triggering `ResponseValidationError` → client receives `StatusCode.INTERNAL` with `"Internal server error"` (`debug=False`).
   - Endpoint raising `RuntimeError("db_pass=topsecret")` → `debug=False` returns `"Internal server error"`; `debug=True` returns `"db_pass=topsecret"`.
   - Streaming endpoint yielding 1 item then raising `GRPCError(grpc.StatusCode.RESOURCE_EXHAUSTED, "quota")` → client receives item 1 then `RESOURCE_EXHAUSTED`.
4. `test_e2e_native_server_interceptor_and_access_log_redaction(tmp_path, caplog)`:
   - Add a real `grpc.aio.ServerInterceptor` via `app.add_interceptor(...)` recording `"interceptor"` before app middleware records `"app_mw"` before endpoint records `"endpoint"`.
   - Part A (default `access_log=True`, `log_payload=False`): call with `EchoSecret(password="supersecret123", msg="hi")` and `caplog.at_level(logging.INFO, logger="fast_grpc.access")` → assert order `["interceptor", "app_mw", "endpoint"]`, log contains `status=OK` and structured `record.grpc_status == "OK"`, and `"supersecret123"` does NOT appear anywhere in logs! Also test a 3-item streaming RPC asserting `record.grpc_items_sent == 3`.
   - Part B (`access_log=AccessLogMiddleware(log_payload=True)`): assert log contains `"***REDACTED***"`, `"hi"`, and NEVER `"supersecret123"`.

- [ ] **Step 2: Run E2E tests**

Run: `poetry run pytest tests/test_e2e.py -v`
Expected: All E2E tests PASS

- [ ] **Step 3: Run full lint, format, mypy, logzero absence check, and full test suite**

Run:
```bash
poetry run ruff check fast_grpc examples
poetry run ruff format --check fast_grpc examples
poetry run mypy fast_grpc
poetry run pytest tests -v
! grep -rn "logzero" fast_grpc/ pyproject.toml
git status --short
```
Expected: All checks PASS, zero `logzero` hits, spotless working tree.

- [ ] **Step 4: Commit**

```bash
git add tests/test_e2e.py
git commit -m "test(e2e): add Stage 3 E2E tests for unified middleware, exception handlers, interceptors, and redacted access logs"
```
