# Stage 1: Runtime Reliability & Core Foundation Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Harden FastGRPC's runtime reliability toward `1.0` by separating declarative app definition, server transport/lifecycle (`ServerConfig`/`ServerRunner`/`HealthManager`), and stateless service execution (`BoundService` + real cancellable deadlines), removing private third-party APIs, and adding real `grpc.aio.server()` E2E tests.

**Architecture:** Three-layer runtime split: `FastGRPC` (`app.py`) owns declarative service assembly and `lifespan` without mutable runtime state; `ServerRunner`/`ServerConfig` (`server.py`) and `HealthManager` (`health.py`) own `grpc.aio.Server` setup, TLS/mTLS, port-bind checks, `grpc_health.v1.health.aio`, `grpc_reflection.v1alpha`, and K8s-safe graceful drain; `BaseService`/`BaseMethod`/`ServiceContext` (`service.py`, `context.py`) own stateless `BoundService` mounting, `asyncio.wait_for` deadline cancellation, and public-API protobuf/monotonic/metadata handling.

**Tech Stack:** Python `>=3.10`, `grpcio >=1.60.0`, `grpcio-health-checking >=1.60.0`, `grpcio-reflection >=1.60.0`, `protobuf >=4.21.1`, Pydantic v2, `pytest` / `pytest-asyncio`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-11-29-stage1-runtime-reliability-design.md`

## Global Constraints

- Minimum Python version: `>=3.10` (`ruff` `target-version = 'py310'`, `mypy` `python_version = "3.10"`).
- Minimum gRPC versions: `grpcio >=1.60.0`, `grpcio-tools >=1.60.0`, `grpcio-reflection >=1.60.0`, `grpcio-health-checking >=1.60.0` (`grpcio-health-checking` promoted to a core dependency; remove `[tool.poetry.extras]` `health`).
- Retain upstream `grpc_reflection.v1alpha` (upstream Python `grpcio-reflection` does not ship `grpc_reflection.v1`); automatically include `HealthManager.SERVICE_NAME` when health checking is enabled.
- Zero private third-party API usage: no `_concrete_class`, no `pydantic._internal._typing_extra`, no `grpc.aio._typing`.
- Zero global or caller-owned state mutation: `ProtoBuilder` copies `PYTHON_TO_PROTOBUF_TYPES`; `add_service()` never mutates caller's `service.proto`; `add_to_server()` / `bind_to_server()` never mutates `method.timeout` or stores a singleton `grpc_servicer` on `Service`.
- All timeouts must be strictly positive (`> 0`) at registration/construction (`ValueError` otherwise); `graceful_timeout` and `graceful_drain_delay` must be `>= 0`.
- Non-async endpoints rejected immediately at registration time (`TypeError`).
- Stay strictly within Stage 1 scope: do NOT alter `ClientBuilder`, `ServerErrorMiddleware` exception mapping, `logzero`, or Stage 2 proto schema generation features.

## Review Focus

1. **Startup failure after `lifespan` enters (e.g., port bind returning `0`)** — `lifespan` teardown must still execute so resources opened during startup never leak. (Pinned in Task 5)
2. **Empty-metadata cache thrashing & caller mutation of `get_metadata(key)`** — empty `invocation_metadata()` must be cached after one call, and mutating the list returned by `get_metadata(key)` must not mutate cached metadata. (Pinned in Task 2)
3. **`get_typed_signature()` with `from __future__ import annotations`, `Annotated[..., ProtoTag]`, and unresolvable forward refs** — stdlib replacement for `pydantic._internal` must preserve `Annotated` metadata and degrade gracefully on unresolvable forward refs without breaking other parameters. (Pinned in Task 1)
4. **Hung streaming generator cancelled on timeout through `ServerErrorMiddleware`** — `asyncio.wait_for` must cancel blocked `__anext__()`, run the generator's `finally:` via `aclose()`, and propagate `DEADLINE_EXCEEDED` untouched through `ServerErrorMiddleware` (not `INTERNAL`). (Pinned in Task 4 & Task 7)
5. **`ServerRunner.stop()` idempotency, error resilience, and `serve()` task cancellation** — calling `stop()` twice must not double-exit `lifespan`; `lifespan` must still exit if `server.stop()` raises; cancelling `serve()` must remove registered loop signal handlers. (Pinned in Task 5)

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `pyproject.toml` | Modify | Raise Python `>=3.10`, `grpcio* >=1.60.0`, promote `grpcio-health-checking` to core dep, update `ruff`/`mypy` targets |
| `.github/workflows/compatibility.yml` | Modify | Test Python `3.10–3.12` + run `ruff check`, `ruff format --check`, `mypy fast_grpc`, `pytest` |
| `.github/workflows/github-actions-demo.yml` | Delete | Remove unused GitHub Actions starter template |
| `fast_grpc/proto.py` | Modify | Copy `PYTHON_TO_PROTOBUF_TYPES` in `ProtoBuilder.__init__`; use stdlib `typing.get_args`/`get_origin` |
| `fast_grpc/utils.py` | Modify | Replace `pydantic._internal._typing_extra` with stdlib typing resolution; fix `get_param_annotation_model` `None` guard & `import_proto_file` module name; remove broken `await_sync_function` |
| `fast_grpc/context.py` | Modify | Use `GetMessageClass`, `time.monotonic()`, `elapsed_seconds`, `timeout`, fixed `metadata` cache, `metadata_all`, `get_metadata`, additional `ServicerContext` delegations |
| `fast_grpc/health.py` | Create | `HealthManager` wrapping `grpc_health.v1.health.aio.HealthServicer` (`""` + per-service status, `mark_all_not_serving`, `mark_all_serving`, `enter_graceful_shutdown`) |
| `fast_grpc/service.py` | Modify | `BoundService`, stateless `BaseService`/`Service`/`Pb2Service`, `timeout` on decorators & `copy()`, registration-time validation, real `asyncio.wait_for` + `min(server_timeout, client_deadline)` + `aclose()` |
| `fast_grpc/server.py` | Create | `ServerConfig` dataclass with validation + `ServerRunner` (TLS/mTLS, port-bind verification, `lifespan`, health, reflection, signal handling, drain) |
| `fast_grpc/app.py` | Modify | Declarative `FastGRPC` (`lifespan`, `state`, delegated decorators, non-mutating `add_service`, stateless `add_to_server() -> list[BoundService]`, `run`/`run_async` via `asyncio.run` + `ServerRunner`) |
| `fast_grpc/__init__.py` | Modify | Export `ServerConfig`, `ServerRunner`, `HealthManager`, `BoundService` |
| `tests/test_health.py` | Create | Unit & async tests for `HealthManager` |
| `tests/test_server.py` | Create | Unit & lifecycle tests for `ServerConfig` and `ServerRunner` |
| `tests/test_e2e.py` | Create | Real `grpc.aio.server()` + real client E2E tests for all Stage 1 capabilities |
| `tests/test_proto.py`, `tests/test_utils.py`, `tests/test_context.py`, `tests/test_middleware.py`, `tests/test_service.py`, `tests/test_app.py`, `tests/test_production_features.py` | Modify | Update unit tests to match non-private APIs, remove mock workarounds, add Stage 1 regression coverage |

---

### Task 1: Baseline Dependencies, Global State & Utils Hygiene, and CI

**Files:**
- Modify: `pyproject.toml:10-60`
- Modify: `fast_grpc/proto.py:1-15,194-206`
- Modify: `fast_grpc/utils.py:1-32,96-141,167-203`
- Modify: `.github/workflows/compatibility.yml`
- Delete: `.github/workflows/github-actions-demo.yml`
- Test: `tests/test_proto.py`, `tests/test_utils.py`

**Interfaces:**
- Consumes: stdlib `typing.get_args`, `typing.get_origin`, `typing.get_type_hints`
- Produces:
  - `ProtoBuilder.__init__(self, package: str, type_mapping: dict[type, ProtoTag] | None = None)` — never mutates `PYTHON_TO_PROTOBUF_TYPES`
  - `get_typed_annotation(annotation: Any, _globals: Dict[str, Any]) -> Any` — resolves string annotations without `pydantic._internal`
  - `get_typed_signature(call: Callable[..., Any]) -> inspect.Signature` — preserves `Annotated` extras and tolerates unresolvable forward refs
  - `get_param_annotation_model(annotation: Any, is_streaming: bool = False) -> Any` — returns `None` when `is_streaming=True` and `get_origin(annotation)` is `None`
  - `import_proto_file(proto_path: Path)` — loads module names `f"{base_name}_pb2"` and `f"{base_name}_pb2_grpc"` (no `.py` suffix)

- [ ] **Step 1: Write failing tests for global-dict isolation, stdlib typing resolution, `origin_type is None`, removed `await_sync_function`, and `import_proto_file` module names**

In `tests/test_proto.py`, replace `test_custom_type_mapping` (removing the manual restore workaround):
```python
def test_custom_type_mapping_does_not_mutate_global(self):
    from fast_grpc.types import PYTHON_TO_PROTOBUF_TYPES

    builder = ProtoBuilder("test", type_mapping={str: ProtoTag("custom_string")})
    assert builder._get_type_name(str) == "custom_string"
    assert PYTHON_TO_PROTOBUF_TYPES[str].name == "string"
    fresh = ProtoBuilder("other")
    assert fresh._get_type_name(str) == "string"
```

In `tests/test_utils.py`, remove the `await_sync_function` import and add:
```python
def test_await_sync_function_removed():
    import fast_grpc.utils as utils_mod

    assert not hasattr(utils_mod, "await_sync_function")


def test_get_param_annotation_model_non_generic_streaming_returns_none():
    assert get_param_annotation_model(str, is_streaming=True) is None


def test_get_typed_signature_stringified_annotated_and_unresolvable_ref():
    from typing import Annotated
    from fast_grpc.types import ProtoTag

    ns = {"Annotated": Annotated, "ProtoTag": ProtoTag}
    exec(
        "def fn(a: 'Annotated[int, ProtoTag(\"uint32\")]', b: 'NonExistentType') -> 'str': ...",
        ns,
    )
    sig = get_typed_signature(ns["fn"])
    params = list(sig.parameters.values())
    assert params[0].annotation == Annotated[int, ProtoTag("uint32")]
    assert params[1].annotation == "NonExistentType"
    assert sig.return_annotation is str


def test_import_proto_file_module_names_without_py_suffix(tmp_path):
    from fast_grpc.utils import import_proto_file

    proto = tmp_path / "sample.proto"
    (tmp_path / "sample_pb2.py").write_text("X = 1\n")
    (tmp_path / "sample_pb2_grpc.py").write_text("Y = 2\n")
    pb2, pb2_grpc = import_proto_file(proto)
    assert pb2.__name__ == "sample_pb2"
    assert pb2_grpc.__name__ == "sample_pb2_grpc"
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_proto.py::TestProtoBuilderGetTypeName::test_custom_type_mapping_does_not_mutate_global tests/test_utils.py -v`
Expected: FAIL (global `PYTHON_TO_PROTOBUF_TYPES` mutated, `await_sync_function` still exists, `TypeError` in `get_param_annotation_model`, `sample_pb2.py` module name)

- [ ] **Step 3: Update `pyproject.toml`, `fast_grpc/proto.py`, `fast_grpc/utils.py`, and CI workflows**

1. In `pyproject.toml`:
   - Set `python = ">=3.10"`, `grpcio = ">=1.60.0"`, `grpcio-tools = ">=1.60.0"`, `grpcio-reflection = ">=1.60.0"`, `grpcio-health-checking = ">=1.60.0"` (remove `optional = true` and remove `[tool.poetry.extras]`).
   - Update `[tool.ruff]` `target-version = 'py310'` and `[tool.mypy]` `python_version = "3.10"`.
2. In `fast_grpc/proto.py`:
   - Change `from typing_extensions import get_args, get_origin` to `from typing import Annotated, Any, Sequence, Type, get_args, get_origin`.
   - Change `self._type_mapping = PYTHON_TO_PROTOBUF_TYPES` to `self._type_mapping = dict(PYTHON_TO_PROTOBUF_TYPES)`.
3. In `fast_grpc/utils.py`:
   - Remove `from pydantic._internal._typing_extra import eval_type_lenient` and remove `await_sync_function` (and unused `asyncio`, `contextvars`, `functools`, `ForwardRef` imports).
   - Implement `get_typed_annotation(annotation: Any, _globals: Dict[str, Any]) -> Any` using `eval(annotation, _globals, _globals)` inside `try / except Exception:` returning original `annotation` on failure (preserving unresolvable forward refs without crashing).
   - Implement `get_typed_signature(call: Callable[..., Any]) -> inspect.Signature`: try `typing.get_type_hints(call, include_extras=True)` first; if it raises `(NameError, TypeError, AttributeError)`, fall back to resolving each parameter and return annotation individually via `get_typed_annotation(ann, _globals)` so one unresolvable forward ref never drops valid resolved annotations on sibling parameters.
   - In `get_param_annotation_model(annotation, is_streaming=False)`: guard `if origin_type is None or not isinstance(origin_type, type) or not issubclass(origin_type, AsyncIterable): return None`.
   - In `import_proto_file(proto_path: Path)`: pass `f"{base_name}_pb2"` and `f"{base_name}_pb2_grpc"` to `load_model_from_file_location`.
4. Update `.github/workflows/compatibility.yml`:
   - Matrix `python-version: ['3.10', '3.11', '3.12']`, `actions/checkout@v4`, `actions/setup-python@v5`, `poetry install`, then run `poetry run ruff check fast_grpc examples`, `poetry run ruff format --check fast_grpc examples`, `poetry run mypy fast_grpc`, and `poetry run pytest tests -v`.
5. Delete `.github/workflows/github-actions-demo.yml`.

- [ ] **Step 4: Run tests and lint to verify pass**

Run: `poetry run pytest tests/test_proto.py tests/test_utils.py -v && poetry run ruff check fast_grpc/proto.py fast_grpc/utils.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add pyproject.toml fast_grpc/proto.py fast_grpc/utils.py tests/test_proto.py tests/test_utils.py .github/workflows/compatibility.yml
git rm .github/workflows/github-actions-demo.yml
git commit -m "chore: raise py3.10/grpcio1.60 baseline, isolate ProtoBuilder mapping, drop private pydantic import"
```

---

### Task 2: `ServiceContext` Modernization

**Files:**
- Modify: `fast_grpc/context.py:1-43`
- Modify: `tests/test_context.py`
- Modify: `tests/test_middleware.py:30-47`

**Interfaces:**
- Consumes: `google.protobuf.message_factory.GetMessageClass`
- Produces:
  ```python
  class ServiceContext:
      def __init__(
          self,
          grpc_context: grpc.aio.ServicerContext,
          method: Any,
          method_descriptor: Any,
          *,
          timeout: float | None = None,
      ) -> None: ...
      input_type: type[Message]
      output_type: type[Message]
      timeout: float | None
      @property
      def elapsed_seconds(self) -> float: ...
      @property
      def elapsed_time(self) -> int: ...
      @property
      def metadata_all(self) -> dict[str, list[str | bytes]]: ...
      @property
      def metadata(self) -> dict[str, str | bytes]: ...
      def get_metadata(self, key: str) -> list[str | bytes]: ...
      async def send_initial_metadata(self, initial_metadata: Any) -> None: ...
      def set_trailing_metadata(self, trailing_metadata: Any) -> None: ...
      def cancelled(self) -> bool: ...
      def done(self) -> bool: ...
      def add_done_callback(self, callback: Callable[..., Any]) -> None: ...
      def set_compression(self, compression: grpc.Compression) -> None: ...
  ```
  (plus existing `time_remaining`, `invocation_metadata`, `peer`, `abort`, `set_code`, `set_details`).

- [ ] **Step 1: Write failing tests in `tests/test_context.py` and update `tests/test_middleware.py` fixture**

In `tests/test_context.py`:
- Replace mock `_concrete_class` setup in `service_context` fixture with real protobuf descriptors (`from google.protobuf import wrappers_pb2`; `method_descriptor.input_type = wrappers_pb2.StringValue.DESCRIPTOR`; `method_descriptor.output_type = wrappers_pb2.Int32Value.DESCRIPTOR`).
- Update `test_elapsed_time_accuracy` to patch `"fast_grpc.context.time.monotonic"` instead of `"time.time"` and assert both `elapsed_seconds == pytest.approx(3.5)` and `elapsed_time == 3500`.
- Add new tests:
```python
async def test_service_context_resolves_classes_via_message_factory(service_context):
    from google.protobuf import wrappers_pb2

    assert service_context.input_type is wrappers_pb2.StringValue
    assert service_context.output_type is wrappers_pb2.Int32Value


async def test_service_context_stores_timeout(mock_grpc_context):
    from google.protobuf import wrappers_pb2

    md = Mock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    ctx = ServiceContext(mock_grpc_context, Mock(), md, timeout=2.5)
    assert ctx.timeout == 2.5


async def test_metadata_empty_cached_and_defensive_copy(mock_grpc_context):
    from google.protobuf import wrappers_pb2

    mock_grpc_context.invocation_metadata.return_value = []
    md = Mock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    ctx = ServiceContext(mock_grpc_context, Mock(), md)
    assert ctx.metadata == {}
    assert ctx.metadata == {}
    assert ctx.metadata_all == {}
    mock_grpc_context.invocation_metadata.assert_called_once()

    mock_grpc_context.invocation_metadata.return_value = [
        ("x-tag", "a"),
        ("x-tag", "b"),
        ("trace-bin", b"\x01\x02"),
    ]
    ctx2 = ServiceContext(mock_grpc_context, Mock(), md)
    assert ctx2.metadata_all == {"x-tag": ["a", "b"], "trace-bin": [b"\x01\x02"]}
    assert ctx2.metadata == {"x-tag": "b", "trace-bin": b"\x01\x02"}
    tags = ctx2.get_metadata("x-tag")
    assert tags == ["a", "b"]
    tags.append("mutated")
    assert ctx2.get_metadata("x-tag") == ["a", "b"]
    assert ctx2.get_metadata("missing") == []


async def test_additional_servicer_context_delegations(service_context, mock_grpc_context):
    mock_grpc_context.send_initial_metadata = AsyncMock()
    mock_grpc_context.cancelled.return_value = False
    mock_grpc_context.done.return_value = True

    await service_context.send_initial_metadata([("k", "v")])
    service_context.set_trailing_metadata([("t", "v")])
    assert service_context.cancelled() is False
    assert service_context.done() is True
    cb = Mock()
    service_context.add_done_callback(cb)
    service_context.set_compression(grpc.Compression.Gzip)

    mock_grpc_context.send_initial_metadata.assert_awaited_once_with([("k", "v")])
    mock_grpc_context.set_trailing_metadata.assert_called_once_with([("t", "v")])
    mock_grpc_context.add_done_callback.assert_called_once_with(cb)
    mock_grpc_context.set_compression.assert_called_once_with(grpc.Compression.Gzip)
```

Also update `tests/test_middleware.py` `mock_service_context` fixture to use `wrappers_pb2.StringValue.DESCRIPTOR` for `input_type`/`output_type`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_context.py tests/test_middleware.py -v`
Expected: FAIL (`_concrete_class` / missing `timeout`, `elapsed_seconds`, `metadata_all`, `get_metadata`, delegations)

- [ ] **Step 3: Implement modernized `ServiceContext` in `fast_grpc/context.py`**

Implement the exact `ServiceContext` interface from the Interfaces block:
- Use `GetMessageClass(method_descriptor.input_type)` and `GetMessageClass(method_descriptor.output_type)` from `google.protobuf.message_factory`.
- Store `self._start_time = time.monotonic()`, `self.timeout = timeout`, `self._metadata_all: dict[str, list[str | bytes]] | None = None`, `self._metadata: dict[str, str | bytes] | None = None`.
- Populate `_metadata_all` once when `is None` by iterating `self.grpc_context.invocation_metadata() or ()` (handling both `(k, v)` tuples and `grpc.aio.Metadatum` objects). Populate `_metadata` once when `is None` as `{k: values[-1] for k, values in self.metadata_all.items()}`.
- `get_metadata(key)` returns `list(self.metadata_all.get(key, ()))` (defensive copy).

- [ ] **Step 4: Run tests to verify pass**

Run: `poetry run pytest tests/test_context.py tests/test_middleware.py -v && poetry run mypy fast_grpc/context.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/context.py tests/test_context.py tests/test_middleware.py
git commit -m "refactor(context): use GetMessageClass, monotonic clock, and multi-value metadata cache"
```

---

### Task 3: Async `HealthManager` (`fast_grpc/health.py`)

**Files:**
- Create: `fast_grpc/health.py`
- Create: `tests/test_health.py`

**Interfaces:**
- Consumes: `grpc_health.v1.health`, `grpc_health.v1.health_pb2`, `grpc_health.v1.health_pb2_grpc`
- Produces:
  ```python
  class HealthManager:
      SERVICE_NAME: ClassVar[str] = health.SERVICE_NAME
      def __init__(self) -> None: ...
      @property
      def servicer(self) -> health.aio.HealthServicer: ...
      def register_to_server(
          self,
          server: grpc.aio.Server,
          service_names: Sequence[str] = (),
      ) -> None: ...
      async def mark_all_not_serving(self) -> None: ...
      async def mark_all_serving(self) -> None: ...
      async def set_status(self, service: str, status: int) -> None: ...
      async def set_serving(self, service: str = "") -> None: ...
      async def set_not_serving(self, service: str = "") -> None: ...
      async def enter_graceful_shutdown(self) -> None: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_health.py`**

```python
from unittest.mock import Mock, patch
import grpc
from grpc_health.v1 import health, health_pb2
from fast_grpc.health import HealthManager


async def test_health_manager_service_name():
    assert HealthManager.SERVICE_NAME == "grpc.health.v1.Health"


async def test_health_manager_lifecycle_statuses():
    mgr = HealthManager()
    mock_server = Mock(spec=grpc.aio.Server)
    with patch("fast_grpc.health.health_pb2_grpc.add_HealthServicer_to_server") as mock_add:
        mgr.register_to_server(mock_server, ["pkg.Greeter", "pkg.Greeter", "pkg.Order"])
    mock_add.assert_called_once_with(mgr.servicer, mock_server)
    assert isinstance(mgr.servicer, health.aio.HealthServicer)

    # Overrides aio.HealthServicer default "" -> SERVING before start
    await mgr.mark_all_not_serving()
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(health_pb2.HealthCheckRequest(service=name), Mock())
        assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING

    await mgr.mark_all_serving()
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(health_pb2.HealthCheckRequest(service=name), Mock())
        assert resp.status == health_pb2.HealthCheckResponse.SERVING

    # Dynamic programmatic override
    await mgr.set_not_serving("pkg.Order")
    resp = await mgr.servicer.Check(health_pb2.HealthCheckRequest(service="pkg.Order"), Mock())
    assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING
    await mgr.set_serving("pkg.Order")
    resp = await mgr.servicer.Check(health_pb2.HealthCheckRequest(service="pkg.Order"), Mock())
    assert resp.status == health_pb2.HealthCheckResponse.SERVING

    # Graceful shutdown flips all to NOT_SERVING permanently and is idempotent
    await mgr.enter_graceful_shutdown()
    await mgr.enter_graceful_shutdown()
    await mgr.set_serving("")
    for name in ("", "pkg.Greeter", "pkg.Order"):
        resp = await mgr.servicer.Check(health_pb2.HealthCheckRequest(service=name), Mock())
        assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING
```

- [ ] **Step 2: Run test to verify failure**

Run: `poetry run pytest tests/test_health.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.health'`)

- [ ] **Step 3: Implement `HealthManager` in `fast_grpc/health.py`**

Implement `HealthManager` per the Interfaces block:
- Instantiate `self._servicer = health.aio.HealthServicer()` and `self._service_names: list[str] = [health.OVERALL_HEALTH]`.
- `register_to_server(server, service_names=())` deduplicates `[health.OVERALL_HEALTH, *service_names]` preserving order, stores it on `self._service_names`, and calls `health_pb2_grpc.add_HealthServicer_to_server(self._servicer, server)`.
- `mark_all_not_serving()` / `mark_all_serving()` await `self._servicer.set(name, status)` for every name in `self._service_names`.
- `enter_graceful_shutdown()` awaits `self._servicer.enter_graceful_shutdown()`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_health.py -v && poetry run mypy fast_grpc/health.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/health.py tests/test_health.py
git commit -m "feat(health): add async HealthManager backed by grpc_health.v1.health.aio"
```

---

### Task 4: Stateless `Service`, `BoundService`, Registration Validation & Real Deadline Enforcement (`fast_grpc/service.py`)

**Files:**
- Modify: `fast_grpc/service.py:1-443`
- Modify: `tests/test_service.py`
- Modify: `tests/test_production_features.py`

**Interfaces:**
- Consumes: `ServiceContext(..., timeout=...)` (Task 2)
- Produces:
  ```python
  @dataclass(frozen=True)
  class BoundService:
      service: BaseService
      pb_full_name: str
      servicer_class: type
      servicer_instance: Any

  class BaseService(ABC):
      def __init__(self, name: str, timeout: float | None = None) -> None: ...
      def unary_unary(..., timeout: float | None = None): ...
      def unary_stream(..., timeout: float | None = None): ...
      def stream_unary(..., timeout: float | None = None): ...
      def stream_stream(..., timeout: float | None = None): ...
      def copy(self) -> BaseService: ...  # preserves timeout
      def bind_to_server(
          self,
          server: Any,
          middlewares: list[Callable] | None = None,
          server_streaming_middlewares: list[Callable] | None = None,
          default_timeout: float | None = None,
      ) -> BoundService | None: ...
      def add_to_server(...) -> BoundService | None: ...  # alias to bind_to_server

  def make_grpc_service_from_methods(
      pb2: Any,
      service_name: str,
      interface_class: type,
      methods: Dict[str, MethodType],
      middlewares: list[Callable],
      server_streaming_middlewares: list[Callable],
      resolved_timeouts: dict[str, float | None] | None = None,
  ) -> type: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_service.py` and update `tests/test_production_features.py`**

Add tests in `tests/test_service.py` covering:
```python
async def test_non_positive_timeout_raises():
    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    for bad in (0, 0.0, -1.0):
        with pytest.raises(ValueError, match="positive"):
            UnaryUnaryMethod(endpoint=endpoint, timeout=bad)
        with pytest.raises(ValueError, match="positive"):
            Service("S", "s.proto", timeout=bad)


async def test_endpoint_async_validation_and_callable_unwrapping():
    def sync_endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    async def async_unary(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    async def async_stream(request: RequestModel):
        yield ResponseModel(reply="ok")

    class CallableUnary:
        async def __call__(self, request: RequestModel) -> ResponseModel:
            return ResponseModel(reply="ok")

    with pytest.raises(TypeError, match="async"):
        UnaryUnaryMethod(endpoint=sync_endpoint)
    with pytest.raises(TypeError, match="async generator"):
        UnaryStreamMethod(endpoint=async_unary)
    with pytest.raises(TypeError, match="async generator"):
        StreamStreamMethod(endpoint=sync_endpoint)

    assert UnaryUnaryMethod(endpoint=CallableUnary()).name == "CallableUnary"
    assert UnaryStreamMethod(endpoint=async_stream).name == "AsyncStream"


async def test_invalid_non_class_model_raises_value_error():
    from typing import Union

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    with pytest.raises(ValueError, match="request_model"):
        UnaryUnaryMethod(endpoint=endpoint, request_model=Union[RequestModel, ResponseModel])  # type: ignore


async def test_service_decorators_accept_timeout_and_copy_preserves_timeout():
    import types
    srv = Service("S", "s.proto", timeout=10.0)

    @srv.unary_unary(timeout=2.5)
    async def u1(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    @srv.unary_stream(timeout=3.5)
    async def u2(req: RequestModel):
        yield ResponseModel(reply=req.message)

    @srv.stream_unary(timeout=4.5)
    async def s1(reqs: AsyncIterator[RequestModel]) -> ResponseModel:
        return ResponseModel(reply="ok")

    @srv.stream_stream(timeout=5.5)
    async def s2(reqs: AsyncIterator[RequestModel]):
        yield ResponseModel(reply="ok")

    assert srv.methods["U1"].timeout == 2.5
    assert srv.methods["U2"].timeout == 3.5
    assert srv.methods["S1"].timeout == 4.5
    assert srv.methods["S2"].timeout == 5.5
    assert srv.copy().timeout == 10.0

    pb2_srv = Pb2Service("S", types.ModuleType("m_pb2"), types.ModuleType("m_pb2_grpc"), timeout=7.0)
    assert pb2_srv.copy().timeout == 7.0


async def test_unary_real_slow_endpoint_cancelled_by_timeout():
    import asyncio, grpc
    from unittest.mock import AsyncMock, Mock, patch

    completed = False

    async def slow_endpoint(request: RequestModel) -> ResponseModel:
        nonlocal completed
        await asyncio.sleep(5.0)
        completed = True
        return ResponseModel(reply="late")

    method = UnaryUnaryMethod(endpoint=slow_endpoint, timeout=0.05)
    mock_ctx = Mock(timeout=0.05, elapsed_seconds=0.0, elapsed_time=0)
    mock_ctx.time_remaining.return_value = None
    mock_ctx.abort = AsyncMock()
    mock_ctx.service_method = method

    with patch("fast_grpc.service.message_to_pydantic", return_value=RequestModel(message="hi")):
        result = await method(Mock(), mock_ctx)

    assert completed is False
    assert result is None
    mock_ctx.abort.assert_awaited_once_with(grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 0.05s")


async def test_unary_client_deadline_tighter_than_server_timeout():
    import asyncio, grpc
    from unittest.mock import AsyncMock, Mock, patch

    async def slow_endpoint(request: RequestModel) -> ResponseModel:
        await asyncio.sleep(5.0)
        return ResponseModel(reply="late")

    method = UnaryUnaryMethod(endpoint=slow_endpoint, timeout=10.0)
    mock_ctx = Mock(timeout=10.0, elapsed_seconds=0.0, elapsed_time=0)
    mock_ctx.time_remaining.return_value = 0.05
    mock_ctx.abort = AsyncMock()
    mock_ctx.service_method = method

    with patch("fast_grpc.service.message_to_pydantic", return_value=RequestModel(message="hi")):
        await method(Mock(), mock_ctx)

    mock_ctx.abort.assert_awaited_once_with(grpc.StatusCode.DEADLINE_EXCEEDED, "Client deadline exceeded")


async def test_unary_stream_timeout_cancels_hung_generator_and_closes():
    import asyncio, grpc
    from unittest.mock import AsyncMock, Mock, patch
    from fast_grpc.middleware import ServerStreamingErrorMiddleware

    cleaned_up = False

    async def hung_stream(request: RequestModel):
        nonlocal cleaned_up
        try:
            yield ResponseModel(reply="first")
            await asyncio.sleep(5.0)
            yield ResponseModel(reply="never")
        finally:
            cleaned_up = True

    method = UnaryStreamMethod(endpoint=hung_stream, timeout=0.08)
    mock_ctx = Mock(timeout=0.08, elapsed_seconds=0.0, elapsed_time=0)
    mock_ctx.time_remaining.return_value = float("inf")
    mock_ctx.service_method = method

    class FakeAbortError(BaseException):
        pass

    async def fake_abort(code, details):
        raise FakeAbortError(code, details)

    mock_ctx.abort = AsyncMock(side_effect=fake_abort)
    mw = ServerStreamingErrorMiddleware()

    with (
        patch("fast_grpc.service.message_to_pydantic", return_value=RequestModel(message="hi")),
        patch.object(method, "serialize_response", side_effect=lambda r, c: r),
    ):
        items = []
        with pytest.raises(FakeAbortError):
            async for item in mw(method.__call__, Mock(), mock_ctx):
                items.append(item)

    assert len(items) == 1
    assert cleaned_up is True
    mock_ctx.abort.assert_awaited_once_with(grpc.StatusCode.DEADLINE_EXCEEDED, "Server timeout: 0.08s")


async def test_bind_to_server_stateless_reusable_and_single_pb2_import():
    from unittest.mock import MagicMock, Mock, patch
    from google.protobuf import wrappers_pb2

    srv = Service("Greeter", "greeter.proto", timeout=10.0)

    @srv.unary_unary()
    async def say_hello(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply=request.message)

    mock_pb2 = MagicMock()
    mock_method_desc = MagicMock(
        input_type=wrappers_pb2.StringValue.DESCRIPTOR,
        output_type=wrappers_pb2.StringValue.DESCRIPTOR,
    )
    mock_service_desc = MagicMock(full_name="greeter.Greeter", methods_by_name={"SayHello": mock_method_desc})
    mock_pb2.DESCRIPTOR.services_by_name = {"Greeter": mock_service_desc}

    class DummyServicer:
        pass

    mock_pb2_grpc = MagicMock()
    mock_pb2_grpc.GreeterServicer = DummyServicer

    with patch.object(srv, "import_pb_modules", return_value=(mock_pb2, mock_pb2_grpc)) as mock_imp:
        bound1 = srv.bind_to_server(Mock(), default_timeout=30.0)
        bound2 = srv.bind_to_server(Mock(), default_timeout=30.0)

    assert bound1 is not None and bound2 is not None
    assert bound1.pb_full_name == "greeter.Greeter"
    assert bound1.servicer_instance is not bound2.servicer_instance
    assert mock_imp.call_count == 2  # once per bind, never extra calls
    assert srv.methods["SayHello"].timeout is None  # never mutated!
    assert not hasattr(srv, "grpc_servicer")


async def test_serialize_response_skips_revalidation_for_matching_model():
    from unittest.mock import Mock, patch

    async def endpoint(request: RequestModel) -> ResponseModel:
        return ResponseModel(reply="ok")

    method = UnaryUnaryMethod(endpoint=endpoint)
    resp = ResponseModel(reply="already-valid")
    mock_ctx = Mock(output_type=type("DummyPB", (), {}))

    with (
        patch.object(ResponseModel, "model_validate", side_effect=AssertionError("should not revalidate")),
        patch("fast_grpc.service.pydantic_to_message", return_value="pb_msg") as mock_p2m,
    ):
        assert method.serialize_response(resp, mock_ctx) == "pb_msg"
    mock_p2m.assert_called_once_with(resp, mock_ctx.output_type)
```

Also update existing tests in `tests/test_service.py` (`test_unary_timeout_aborts_when_exceeded`, `test_unary_timeout_proceeds_when_not_exceeded`, `test_unary_stream_timeout_aborts_mid_stream`, `test_make_grpc_service_from_methods`) and `tests/test_production_features.py` (`test_server_timeout_aborts_request`) so mocks supply `elapsed_seconds` and `timeout` / `time_remaining` and assert `endpoint` is not executed after abort.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_service.py tests/test_production_features.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `BoundService`, validation, stateless binding, and real deadline enforcement in `fast_grpc/service.py`**

Key implementation details:
1. Define `@dataclass(frozen=True) class BoundService` (`service`, `pb_full_name`, `servicer_class`, `servicer_instance`).
2. Add `_unwrap_callable(endpoint)` (unwraps `functools.partial` and callable instances' `__call__`, also extracting default name via `getattr(endpoint, "__name__", None) or type(endpoint).__name__`). Validate `iscoroutinefunction` for unary-response modes and `isasyncgenfunction` for streaming-response modes; raise `TypeError` otherwise.
3. Validate `timeout is not None and timeout <= 0` → `ValueError("timeout must be positive")` in `BaseMethod.__init__` and `BaseService.__init__`. Validate models with `not isinstance(model, type) or not issubclass(model, BaseModel)` → `ValueError`.
4. In `BaseMethod.serialize_response`: if `self.response_model` and `isinstance(response, self.response_model)`, pass `response` directly to `pydantic_to_message` without re-validating.
5. Add deadline helpers on `BaseMethod`:
   ```python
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
           if isinstance(raw_client, (int, float)) and not math.isinf(raw_client)
           else None
       )
       if server_rem is None and client_rem is None:
           return None, ""
       if client_rem is None or (server_rem is not None and server_rem <= client_rem):
           return server_rem, f"Server timeout: {configured}s"
       return client_rem, "Client deadline exceeded"
   ```
6. Update `UnaryUnaryMethod.__call__` (inherited by `StreamUnaryMethod`): check `remaining <= 0` → abort & return; wrap `await self.endpoint(**values)` with `asyncio.wait_for(..., timeout=remaining)` when `remaining is not None`; on `asyncio.TimeoutError` → abort & return.
7. Update `UnaryStreamMethod.__call__` (inherited by `StreamStreamMethod`): check `remaining <= 0` before calling endpoint; iterate `while True:` with `remaining` recomputed before each `iterator_response.__anext__()`, wrapped in `asyncio.wait_for(..., timeout=remaining)`, catching `StopAsyncIteration` (`break`) and `asyncio.TimeoutError` (abort & return); wrap loop in `try / finally:` calling `await iterator_response.aclose()` if `hasattr(iterator_response, "aclose")`.
8. Remove `self.grpc_servicer` from `BaseService`; add `timeout: float | None = None` to all 4 `BaseService` decorators; preserve `timeout=self.timeout` in `BaseService.copy()`, `Service.copy()`, `Pb2Service.copy()`.
9. Implement `BaseService.bind_to_server(..., default_timeout=None) -> BoundService | None` resolving `resolved_timeouts` via explicit `is not None` chain (`method > service > default_timeout`) without mutating `method.timeout`, calling `import_pb_modules()` once, and returning `BoundService`. Make `add_to_server` delegate to `bind_to_server`.
10. Update `make_grpc_service_from_methods` to accept `resolved_timeouts: dict[str, float | None] | None = None` and pass `timeout=effective_timeout` into `ServiceContext(...)`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_service.py tests/test_production_features.py -v && poetry run mypy fast_grpc/service.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/service.py tests/test_service.py tests/test_production_features.py
git commit -m "feat(service): add BoundService, stateless binding, async validation, and real asyncio.wait_for timeouts"
```

---

### Task 5: `ServerConfig` & `ServerRunner` (`fast_grpc/server.py`)

**Files:**
- Create: `fast_grpc/server.py`
- Create: `tests/test_server.py`

**Interfaces:**
- Consumes: `HealthManager` (Task 3), `BoundService` (Task 4), `FastGRPC` protocol (`.lifespan`, `.add_to_server(server) -> list[BoundService]`, `.enable_server_reflection(server, bound_services=..., extra_service_names=...)`)
- Produces:
  ```python
  @dataclass
  class ServerConfig:
      host: str | None = "127.0.0.1"
      port: int | None = 50051
      ssl_certificate_chain: str | Path | None = None
      ssl_private_key: str | Path | None = None
      ca_certificate: str | Path | None = None
      reflection_enable: bool = True
      health_check: bool = False
      health_manager: HealthManager | None = None
      graceful_timeout: float | None = None
      graceful_drain_delay: float = 0.0
      options: Sequence[tuple[str, Any]] | None = None
      interceptors: Sequence[grpc.aio.ServerInterceptor] | None = None
      maximum_concurrent_rpcs: int | None = None
      compression: grpc.Compression | None = None

  class ServerRunner:
      def __init__(
          self,
          app: Any,
          config: ServerConfig | None = None,
          *,
          server: grpc.aio.Server | None = None,
      ) -> None: ...
      app: Any
      config: ServerConfig
      server: grpc.aio.Server | None
      health: HealthManager | None
      bound_services: list[BoundService]
      bound_port: int | None
      async def start(self) -> None: ...
      async def stop(self) -> None: ...
      async def serve(self) -> None: ...
      async def __aenter__(self) -> ServerRunner: ...
      async def __aexit__(self, exc_type, exc, tb) -> None: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_server.py`**

Include tests pinning all validations, lifecycle ordering, external server rules, and Review Focus items #1 & #5:
```python
async def test_server_config_validation():
    with pytest.raises(ValueError, match="ssl_private_key"):
        ServerConfig(ssl_certificate_chain="cert.pem")
    with pytest.raises(ValueError, match="ca_certificate"):
        ServerConfig(ca_certificate="ca.pem")
    with pytest.raises(ValueError, match="graceful_timeout"):
        ServerConfig(graceful_timeout=-1.0)
    with pytest.raises(ValueError, match="graceful_drain_delay"):
        ServerConfig(graceful_drain_delay=-0.1)
    with pytest.raises(ValueError, match="port"):
        ServerConfig(port=70000)
    with pytest.raises(ValueError, match="maximum_concurrent_rpcs"):
        ServerConfig(maximum_concurrent_rpcs=0)
    cfg = ServerConfig(health_manager=HealthManager())
    assert cfg.health_check is True


async def test_external_server_validation_and_skip_port_binding():
    app = Mock(lifespan=None)
    app.add_to_server.return_value = []
    ext = AsyncMock(spec=grpc.aio.Server)
    ext.add_insecure_port = Mock(return_value=12345)

    with pytest.raises(ValueError, match="options"):
        ServerRunner(app, ServerConfig(host=None, port=None, options=[("a", 1)]), server=ext)
    with pytest.raises(ValueError, match="host.*port"):
        ServerRunner(app, ServerConfig(host="127.0.0.1", port=None), server=ext)

    runner = ServerRunner(app, ServerConfig(host=None, port=None, reflection_enable=False), server=ext)
    async with runner:
        assert runner.bound_port is None
    ext.add_insecure_port.assert_not_called()


async def test_server_runner_startup_and_shutdown_order():
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("lifespan_enter")
        yield
        events.append("lifespan_exit")

    app = Mock(lifespan=lifespan)
    bound = BoundService(service=Mock(), pb_full_name="pkg.Greeter", servicer_class=object, servicer_instance=object())
    app.add_to_server.side_effect = lambda s: (events.append("add_to_server"), [bound])[1]
    app.enable_server_reflection.side_effect = lambda s, **kw: events.append(
        f"reflection:{kw['extra_service_names']}"
    )

    health_mgr = HealthManager()
    orig_not_serving = health_mgr.mark_all_not_serving
    orig_serving = health_mgr.mark_all_serving
    orig_shutdown = health_mgr.enter_graceful_shutdown
    health_mgr.mark_all_not_serving = AsyncMock(side_effect=lambda: (events.append("health_not_serving"), orig_not_serving())[1])
    health_mgr.mark_all_serving = AsyncMock(side_effect=lambda: (events.append("health_serving"), orig_serving())[1])
    health_mgr.enter_graceful_shutdown = AsyncMock(side_effect=lambda: (events.append("health_shutdown"), orig_shutdown())[1])

    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(side_effect=lambda addr: (events.append("bind"), 50051)[1])
    mock_server.start = AsyncMock(side_effect=lambda: events.append("server_start"))
    mock_server.stop = AsyncMock(side_effect=lambda grace: events.append(f"server_stop:{grace}"))

    cfg = ServerConfig(
        host="127.0.0.1", port=50051, reflection_enable=True,
        health_manager=health_mgr, graceful_timeout=5.0, graceful_drain_delay=0.01,
    )
    runner = ServerRunner(app, cfg, server=mock_server)
    async with runner:
        assert runner.bound_port == 50051

    assert events == [
        "lifespan_enter",
        "add_to_server",
        "health_not_serving",
        "reflection:('grpc.health.v1.Health',)",
        "bind",
        "server_start",
        "health_serving",
        "health_shutdown",
        "server_stop:5.0",
        "lifespan_exit",
    ]


async def test_server_runner_cleans_up_lifespan_on_port_bind_failure():
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    app = Mock(lifespan=lifespan)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=0)

    runner = ServerRunner(app, ServerConfig(reflection_enable=False), server=mock_server)
    with pytest.raises(RuntimeError, match="Failed to bind"):
        await runner.start()
    assert events == ["enter", "exit"]


async def test_server_runner_stop_idempotent_and_exits_lifespan_on_server_stop_error():
    exit_count = 0

    @asynccontextmanager
    async def lifespan(app):
        nonlocal exit_count
        yield
        exit_count += 1

    app = Mock(lifespan=lifespan)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=50051)
    mock_server.stop = AsyncMock(side_effect=RuntimeError("stop boom"))

    runner = ServerRunner(app, ServerConfig(reflection_enable=False), server=mock_server)
    await runner.start()
    with pytest.raises(RuntimeError, match="stop boom"):
        await runner.stop()
    await runner.stop()  # idempotent second call must not raise or re-exit lifespan
    assert exit_count == 1


async def test_server_runner_serve_removes_signal_handlers_on_cancel():
    import asyncio, signal

    app = Mock(lifespan=None)
    app.add_to_server.return_value = []
    mock_server = AsyncMock(spec=grpc.aio.Server)
    mock_server.add_insecure_port = Mock(return_value=50051)
    never = asyncio.Event()
    mock_server.wait_for_termination = AsyncMock(side_effect=never.wait)

    runner = ServerRunner(app, ServerConfig(reflection_enable=False, graceful_timeout=1.0), server=mock_server)
    loop = asyncio.get_running_loop()
    with (
        patch.object(loop, "add_signal_handler") as mock_add,
        patch.object(loop, "remove_signal_handler") as mock_remove,
    ):
        task = asyncio.create_task(runner.serve())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert mock_add.call_count == 2
    removed_sigs = {c.args[0] for c in mock_remove.call_args_list}
    assert removed_sigs == {signal.SIGTERM, signal.SIGINT}
    mock_server.stop.assert_awaited_once_with(1.0)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_server.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.server'`)

- [ ] **Step 3: Implement `ServerConfig` and `ServerRunner` in `fast_grpc/server.py`**

Implement `ServerConfig` and `ServerRunner` per Spec Section 5.3:
- Validate all fields in `ServerConfig.__post_init__` (if `health_manager is not None`, set `self.health_check = True`).
- Validate external `server` constraints in `ServerRunner.__init__` (construction-only options forbidden with external `server`; `host`/`port` must either both be set or both `None`, and when `server is None` both must be non-`None`).
- `start()` uses `contextlib.AsyncExitStack`, enters `app.lifespan(app)` if present, and wraps steps 2a–2g in `try / except BaseException: await self._exit_stack.aclose(); raise`.
- `_bind_port(server)` reads PEM bytes from `Path(ssl_certificate_chain)` / `Path(ssl_private_key)` / optional `Path(ca_certificate)`, creates `grpc.ssl_server_credentials`, binds via `add_secure_port` or `add_insecure_port`, verifies `bound_port != 0` else raises `RuntimeError`.
- `stop()` guards via `self._stopped` flag; executes `health.enter_graceful_shutdown()`, optional `graceful_drain_delay`, and `server.stop(graceful_timeout)` inside `try / finally: await self._exit_stack.aclose()`.
- `serve()` starts server, registers `SIGTERM`/`SIGINT` on `asyncio.get_running_loop()` (catching `NotImplementedError`), races `stop_event.wait()` vs `server.wait_for_termination()` via `asyncio.wait(..., return_when=FIRST_COMPLETED)` cancelling the loser task cleanly, and in `finally:` removes registered signal handlers and calls `await self.stop()`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_server.py -v && poetry run mypy fast_grpc/server.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/server.py tests/test_server.py
git commit -m "feat(server): add ServerConfig and ServerRunner with lifespan, TLS, health drain, and signal cleanup"
```

---

### Task 6: Refactor `FastGRPC` & Package Exports (`fast_grpc/app.py`, `fast_grpc/__init__.py`)

**Files:**
- Modify: `fast_grpc/app.py:1-343`
- Modify: `fast_grpc/__init__.py:1-13`
- Modify: `tests/test_app.py`

**Interfaces:**
- Consumes: `ServerConfig`, `ServerRunner` (Task 5), `HealthManager` (Task 3), `BoundService`, `BaseService` (Task 4)
- Produces:
  ```python
  class FastGRPC:
      service: Service
      lifespan: Callable[[FastGRPC], AsyncContextManager[Any]] | None
      state: SimpleNamespace
      def __init__(
          self,
          *,
          name: str = "FastGRPC",
          proto: str = "fast_grpc.proto",
          auto_gen_proto: bool = True,
          type_mapping: dict[type, ProtoTag] | None = None,
          compile_proto: bool = True,
          generate_mypy: bool = False,
          timeout: float | None = None,
          lifespan: Callable[[FastGRPC], AsyncContextManager[Any]] | None = None,
      ) -> None: ...
      def add_service(self, service: BaseService) -> None: ...
      def add_to_server(self, server: Server) -> list[BoundService]: ...
      def enable_server_reflection(
          self,
          server: Server,
          bound_services: Sequence[BoundService] | None = None,
          extra_service_names: Sequence[str] = (),
      ) -> None: ...
      def run(self, ..., config: ServerConfig | None = None) -> None: ...
      async def run_async(self, ..., config: ServerConfig | None = None) -> None: ...
  ```
  Plus `fast_grpc.__init__` re-exports `ServerConfig`, `ServerRunner`, `HealthManager`, `BoundService`.

- [ ] **Step 1: Write failing tests in `tests/test_app.py`**

Update `tests/test_app.py` to use `tmp_path` in `test_setup`, `test_add_to_server`, and `test_timeout_resolution_chain_in_add_to_server` (eliminating stray `test.proto` in repo root), update `test_run_async_with_health_check` to test real `HealthManager` wiring instead of faking `sys.modules["grpc_health"]`, and add new tests:
```python
async def test_fastgrpc_invalid_timeout_raises():
    with pytest.raises(ValueError, match="positive"):
        FastGRPC(timeout=0)
    with pytest.raises(ValueError, match="positive"):
        FastGRPC(timeout=-5.0)


async def test_add_service_does_not_mutate_input_and_preserves_timeout():
    app = FastGRPC(name="Main", proto="main.proto", timeout=30.0)
    srv = Service(name="Orders", timeout=5.0)
    app.add_service(srv)
    assert srv.proto == ""  # caller object untouched
    stored = app._services["main.proto:Orders"]
    assert stored.timeout == 5.0


async def test_add_service_merge_timeout_rules():
    app = FastGRPC(name="Main", proto="main.proto", timeout=30.0)
    assert app.service.timeout is None  # global fallback lives on app._timeout

    # Merging into default service adopts service timeout without conflicting with app._timeout
    srv1 = Service(name="Main", proto="main.proto", timeout=5.0)
    app.add_service(srv1)
    assert app._services["main.proto:Main"].timeout == 5.0

    # Conflicting non-None service timeouts raise ValueError
    srv2 = Service(name="Main", proto="main.proto", timeout=10.0)
    with pytest.raises(ValueError, match="Conflicting timeout"):
        app.add_service(srv2)


async def test_run_async_rejects_config_plus_shortcut_kwargs():
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
    with pytest.raises(ValueError, match="config"):
        await app.run_async(host="0.0.0.0", config=ServerConfig())


async def test_run_uses_asyncio_run():
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
    with patch("fast_grpc.app.asyncio.run") as mock_run:
        app.run(port=50052)
    mock_run.assert_called_once()
    # Close the unawaited coroutine passed to mocked asyncio.run
    mock_run.call_args.args[0].close()


async def test_run_async_external_server_port_binding_defaults():
    app = FastGRPC(auto_gen_proto=False, compile_proto=False)
    ext = AsyncMock(spec=grpc.aio.Server)
    ext.add_insecure_port = Mock(return_value=50051)
    ext.wait_for_termination = AsyncMock(return_value=None)

    await app.run_async(server=ext, reflection_enable=False)
    ext.add_insecure_port.assert_not_called()

    await app.run_async(server=ext, host="127.0.0.1", port=50051, reflection_enable=False)
    ext.add_insecure_port.assert_called_once_with("127.0.0.1:50051")


async def test_enable_server_reflection_uses_bound_services_without_reimporting():
    from fast_grpc.service import BoundService

    app = FastGRPC(name="Main", proto="main.proto", auto_gen_proto=False, compile_proto=False)
    bound = BoundService(service=app.service, pb_full_name="main.Main", servicer_class=object, servicer_instance=object())
    with (
        patch.object(app.service, "import_pb_modules", side_effect=AssertionError("should not reimport")),
        patch("fast_grpc.app.reflection.enable_server_reflection") as mock_refl,
    ):
        app.enable_server_reflection(Mock(), bound_services=[bound], extra_service_names=("grpc.health.v1.Health",))
    service_names = mock_refl.call_args.args[0]
    assert service_names[:2] == ["main.Main", "grpc.health.v1.Health"]


async def test_public_exports():
    import fast_grpc
    for name in ("FastGRPC", "Service", "Pb2Service", "ServiceContext", "ServerConfig", "ServerRunner", "HealthManager", "BoundService"):
        assert hasattr(fast_grpc, name)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_app.py -v`
Expected: FAIL

- [ ] **Step 3: Refactor `fast_grpc/app.py` and update `fast_grpc/__init__.py`**

1. In `fast_grpc/app.py`:
   - Remove unused `from grpc.aio._typing import ChannelArgumentType` and `import signal`.
   - Validate `timeout is not None and timeout <= 0` → `ValueError`.
   - Set `self.service = Service(name=name, proto=proto, timeout=None)`, `self._services: dict[str, BaseService] = {self.service.full_name: self.service}`, `self.lifespan = lifespan`, `self.state = SimpleNamespace()`.
   - Delegate `unary_unary`, `unary_stream`, `stream_unary`, `stream_stream` directly to `self.service.<mode>(...)`.
   - Update `add_service(service)`: if `isinstance(service, Service)` and `not service.proto`, create a copy with `proto=self.service.proto, timeout=service.timeout` without mutating `service.proto`. Use `copy_svc.full_name` as key. On merge: adopt `service.timeout` if `existing.timeout is None`, raise `ValueError` if both non-None and unequal, then `existing.methods.update(service.methods)`.
   - Update `add_to_server(server) -> list[BoundService]`: call `self.setup()`, collect non-`None` results from `service.bind_to_server(server, self._middlewares, self._server_streaming_middlewares, default_timeout=self._timeout)`.
   - Update `enable_server_reflection(server, bound_services=None, extra_service_names=())`: retain `from grpc_reflection.v1alpha import reflection`; gather `pb_full_name` from `bound_services` when given (else fallback to `svc.get_pb_full_name()` for services with methods), append `extra_service_names` and `reflection.SERVICE_NAME` deduplicated in order.
   - Update `run_async(...)` to accept `config: ServerConfig | None = None` OR shortcut kwargs (using sentinel `_UNSET` to detect conflict when `config` is also passed; defaulting `host`/`port` to `"127.0.0.1"`/`50051` when `server is None`, and to `None`/`None` when `server is not None` and omitted), then run `await ServerRunner(self, resolved_config, server=server).serve()`.
   - Update `run(...)` to call `asyncio.run(self.run_async(...))`.
2. In `fast_grpc/__init__.py`: re-export `BoundService`, `HealthManager`, `ServerConfig`, `ServerRunner`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_app.py -v && poetry run mypy fast_grpc/app.py fast_grpc/__init__.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/app.py fast_grpc/__init__.py tests/test_app.py
git commit -m "refactor(app): make FastGRPC declarative, stateless, and delegate serving to ServerRunner"
```

---

### Task 7: Real End-to-End Integration Test Suite (`tests/test_e2e.py`) & Full Verification

**Files:**
- Create: `tests/test_e2e.py`
- Modify: `tests/test_production_features.py` (keep focused on real config/integration behavior)

**Interfaces:**
- Consumes: `FastGRPC`, `Service`, `ServerConfig`, `ServerRunner`, `HealthManager`, `ServiceContext` from `fast_grpc`; real `grpc.aio`, `grpc_health.v1`, `grpc_reflection.v1alpha`
- Produces: Comprehensive real-network E2E test suite verifying every Stage 1 guarantee end-to-end

- [ ] **Step 1: Write `tests/test_e2e.py` covering all 7 E2E scenarios from Spec Section 6.1**

Use a fixture that works inside `monkeypatch.chdir(tmp_path)` (so `protoc_compile`'s `-I.` writes strictly inside `tmp_path`, leaving the repo root spotless), gives each test a unique `.proto` filename/package (e.g. `f"{request.node.name}.proto"`) to avoid `google.protobuf.descriptor_pool.Default()` duplicate-file collisions across tests in the same process, and starts real `ServerRunner(..., ServerConfig(host="127.0.0.1", port=0, ...))` on OS-assigned ephemeral ports:
1. `test_e2e_all_four_rpc_modes_and_metadata`: real Unary-Unary, Unary-Stream, Stream-Unary, Stream-Stream + duplicate header & `trace-bin` binary metadata round-trip verified via `ServiceContext.get_metadata()` and `metadata_all`.
2. `test_e2e_unary_timeout_cancels_slow_handler`: `await asyncio.sleep(2.0)` with `@app.unary_unary(timeout=0.1)` → client gets `grpc.aio.AioRpcError` with `code() == grpc.StatusCode.DEADLINE_EXCEEDED` in `< 0.6s`.
3. `test_e2e_streaming_timeout_runs_generator_finally`: `unary_stream(timeout=0.15)` yields `"item-0"` then sleeps `2.0s` → client receives `"item-0"` then `DEADLINE_EXCEEDED`, and generator's `finally` sets an `asyncio.Event` (`aclose()` verified through real `ServerStreamingErrorMiddleware`).
4. `test_e2e_stream_unary_timeout_and_service_level_timeout_and_client_deadline`:
   - `stream_unary(timeout=0.1)` sleeping inside endpoint → `DEADLINE_EXCEEDED`.
   - `Service("SlowSvc", proto=..., timeout=0.1)` registered via `app.add_service()` → `DEADLINE_EXCEEDED` (proves `copy()` preserved `timeout`).
   - Client calling `stub.SlowCall(req, timeout=0.1)` on a `timeout=5.0` method → `DEADLINE_EXCEEDED`.
5. `test_e2e_health_check_and_graceful_drain`: real `health_pb2_grpc.HealthStub` checks `""` and `pb_full_name` → both `SERVING`; `await runner.health.set_not_serving("")` → `NOT_SERVING`; during `stop()` with `graceful_drain_delay=0.15`, concurrent `HealthStub.Check("")` observes `NOT_SERVING` before server finishes stopping.
6. `test_e2e_reflection_lists_services_and_health`: real `grpc_reflection.v1alpha.reflection_pb2_grpc.ServerReflectionStub` `list_services` response includes both mounted `pb_full_name` and `grpc.health.v1.Health`.
7. `test_e2e_lifespan_and_multi_server_reuse`: verifies `lifespan` populates `app.state.value` before serving and tears down after stop; mounts the exact same `FastGRPC` app concurrently on two `ServerRunner` instances on two different ephemeral ports and verifies RPCs succeed against both.
8. `test_e2e_port_collision_raises_runtime_error`: starts runner 1 on `127.0.0.1:0`, then starts runner 2 on `127.0.0.1:<runner1.bound_port>` → raises `RuntimeError`.
9. `test_e2e_tls_and_mtls_handshake`: generates self-signed CA + localhost server/client certs via `openssl` in `tmp_path` (skipping cleanly only if `openssl` binary is absent), verifies real `grpc.aio.secure_channel` TLS and mTLS RPC calls succeed and unauthenticated client is rejected under mTLS.

- [ ] **Step 2: Run E2E tests**

Run: `poetry run pytest tests/test_e2e.py -v`
Expected: All 9 E2E tests PASS (no stray files left in repo root)

- [ ] **Step 3: Run full test suite, formatting, lint, and type checks**

Run:
```bash
poetry run ruff check fast_grpc examples
poetry run ruff format --check fast_grpc examples
poetry run mypy fast_grpc
poetry run pytest tests -v
git status --short
```
Expected: All lint, format, mypy, and pytest checks PASS; no stray `.proto` / `*_pb2.py` files in working tree.

- [ ] **Step 4: Commit**

```bash
git add tests/test_e2e.py tests/test_production_features.py
git commit -m "test: add real grpc.aio end-to-end integration test suite for Stage 1"
```
