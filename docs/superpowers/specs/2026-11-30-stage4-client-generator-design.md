# Stage 4 Design: Production-Grade Python gRPC Client & Self-Contained Code Generator

Date: 2026-11-30
Status: Approved
Target Release Line: FastGRPC 1.0 (Stage 4 of 4)

## 1. Intent & Why

Stages 1–3 modernized FastGRPC's server runtime, schema evolution engine, native descriptor codec, middleware/exception pipeline, and stdlib observability. The final piece needed for a complete production-grade `1.0` framework is the **Python client stack** (`ClientBuilder` & `PYTHON_TEMPLATE` in `fast_grpc/proto.py`), which currently has severe defects:

1. **Per-RPC channel churn & missing transport controls**: Generated methods open and close a fresh `grpc.insecure_channel` / `grpc.aio.insecure_channel` on *every* RPC call, defeating HTTP/2 multiplexing and causing latency spikes and socket exhaustion. TLS/mTLS, channel `options`, `interceptors`, `compression`, `timeout`, `metadata`, and context-manager lifecycle are completely absent.
2. **All 3 streaming RPC modes are broken**: `PYTHON_TEMPLATE` ignores `client_streaming` and `server_streaming`, generating unary-unary calls for `unary_stream`, `stream_unary`, and `stream_stream` that crash immediately at runtime.
3. **Broken code generation**:
   - `convert_enum()` emits `value.index` (0, 1, 2 positional index) instead of `value.number` (wire enum value, e.g., `404` becomes `1`), and prefix stripping can produce empty strings, leading-digit names, or Python keywords.
   - Nested messages are flattened to `Outer_Inner`, causing `pb2.Outer_Inner` to fail with `AttributeError` (the real attribute path is `pb2.Outer.Inner`).
   - Generated clients rely on experimental `grpc.protos_and_services(...)`, requiring `.proto` files at runtime and failing across working directories.
   - Generated Pydantic models omit `proto3_optional` (`T | None = None`), `oneof` (`Union`), `google.protobuf.Timestamp` (`datetime`), `repeated`/`map` default factories, and `model_rebuild()` for recursive models.
4. **Unused template dependency**: After Stage 2 replaced `PROTO_TEMPLATE` with deterministic Python rendering, `PYTHON_TEMPLATE` is the sole remaining user of `jinja2`.

Stage 4 introduces a production runtime client base (`fast_grpc/client.py`), a deterministic single-file self-contained client generator (`fast_grpc/client_gen.py`), CLI & `FastGRPC` export entrypoints, and drops `jinja2`.

### 4-Stage Roadmap Position
1. **Stage 1 (Done)**: Runtime reliability, `ServerRunner`, `HealthManager`, real timeouts, E2E tests.
2. **Stage 2 (Done)**: In-memory runtime descriptors, build-time CLI, Schema IR & evolution, native codec.
3. **Stage 3 (Done)**: Unified middleware + `ServerInterceptor`, `GRPCError` + exception handlers, stdlib `logging` + `AccessLogMiddleware`.
4. **Stage 4 (This Spec)**: Reusable client runtime (`BaseAsyncClient`/`BaseSyncClient`), self-contained single-file `ClientGenerator`, CLI `fast-grpc client generate`, `jinja2` removal.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Production client runtime (`fast_grpc/client.py`)**:
   - `ClientConfig` covering `target`, TLS/mTLS (file paths or PEM bytes), custom `credentials`, default `timeout`, default `metadata`, channel `options`, `interceptors`, and `compression`.
   - `BaseAsyncClient` and `BaseSyncClient` with **lazy single-channel reuse** (safe to instantiate outside a running event loop; reuses one HTTP/2 channel across all RPCs), external `channel` injection (non-owning), `async with` / `with` + idempotent `close()`, per-call `timeout` override & `metadata` merging, and typed helpers for all 4 RPC modes via Stage 2's native `codec.py`.
2. **Self-contained single-file static client generator (`fast_grpc/client_gen.py`)**:
   - Supports 3 input sources: `FastGRPC` app / `FileSchema` (zero `protoc`, zero `grpcio-tools`), compiled `FileDescriptor`, and `.proto` files (via `protoc --descriptor_set_out --include_imports`, eliminating experimental `grpc.protos_and_services`).
   - Embeds the compressed `FileDescriptorSet` (zlib + base64) into an isolated `DescriptorPool` inside the generated `.py` file, looking up every message class by exact protobuf full name (`_get_message_class("pkg.Outer.Inner")`) — zero `.proto` or `*_pb2.py` runtime files needed!
   - Full proto3 fidelity: exact enum `value.number` + safe identifier stripping, nested messages, `google.protobuf.Timestamp` → `datetime`, `proto3_optional` & message fields → `T | None = None`, `repeated`/`map` default factories, `oneof` → `Union` (with automatic fallback to flat optional fields when branches share a protobuf type), `from __future__ import annotations` + `model_rebuild()`, and clean minimal imports (`ruff` + `mypy` friendly).
3. **First-class App & CLI integration**:
   - `FastGRPC.generate_client(*, is_async=True, strict_field_numbers=None) -> dict[str, str]` and `FastGRPC.export_client(output_dir=".", *, is_async=True, strict_field_numbers=None) -> list[Path]`.
   - CLI: `fast-grpc client generate <app_target | --proto file.proto> [-o PATH] [--async | --sync] [-I DIR ...] [--strict-numbers]`.
   - Preserve `ClientBuilder` and `proto_to_python_client(proto_path, is_async=False)` in `fast_grpc/proto.py` as clean facades over `ClientGenerator`.
4. **Dependency minimization**: Remove `jinja2` from `pyproject.toml` and delete dead `PROTO_TEMPLATE` / `PYTHON_TEMPLATE` / `ProtoDefine` / `ProtoStruct` / `ProtoService` / `ProtoMethod` / `ClientProtoField` classes in `fast_grpc/proto.py`.

### Non-Goals
- Automatic retry policies, client-side load balancing policies, or circuit breakers (gRPC service config can already be passed via `ClientConfig(options=[("grpc.service_config", ...)])`).
- Generating clients for non-Python languages (those use Stage 2's `fast-grpc proto export`).
- Dynamic reflection-only untyped clients without code generation.

### Anti-Goals
- Opening a new gRPC channel per RPC call in generated client code.
- Calling `grpc.aio.insecure_channel()` inside `__init__` (which breaks instantiation outside a running asyncio event loop).
- Depending on experimental `grpc.protos()` / `grpc.protos_and_services()` or requiring `.proto` files at client runtime.
- Emitting syntax-invalid enum members, broken `pb2.Outer_Inner` references, or unused imports in generated client files.

---

## 3. Constraints & Breaking Changes Policy

Follows approved **Strategy A (disciplined `1.0` breaking cleanup)**:

### Dependency Changes
- **Remove `jinja2`** from `[tool.poetry.dependencies]` in `pyproject.toml`. FastGRPC 1.0 core runtime dependencies are now strictly 5 packages: `protobuf`, `grpcio`, `grpcio-reflection`, `grpcio-health-checking`, `pydantic`.

### Intentional `1.0` Breaking Changes in Stage 4
1. Removed `PROTO_TEMPLATE`, `PYTHON_TEMPLATE`, `ProtoDefine`, `ProtoStruct`, `ProtoService`, `ProtoMethod`, `ClientProtoField` from `fast_grpc/proto.py` (and `jinja2` dependency).
2. `ClientBuilder` now accepts a `.proto` path, `FileDescriptor`, or `FileSchema` via factory methods (`ClientBuilder.from_proto(...)`, `ClientBuilder.from_file_descriptor(...)`, `ClientBuilder.from_file_schema(...)`, or `ClientBuilder(proto_path)`) and produces self-contained client source using `BaseAsyncClient` / `BaseSyncClient` instead of `grpc.protos_and_services`.
3. Generated client classes inherit `BaseAsyncClient` (async) or `BaseSyncClient` (sync) and reuse one persistent channel (callers should use `async with` / `with` or call `await client.close()` / `client.close()`).

---

## 4. Approaches Considered

### Approach 1: Self-Contained Single-File Generated Client + Shared Runtime Base (`fast_grpc/client.py`) + CLI (Selected)
Split client support into a reusable runtime base (`BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `load_descriptor_pool`) and a deterministic code generator (`ClientGenerator`) that embeds a compressed `FileDescriptorSet` directly into one standalone `.py` file. Supports generating directly from `FastGRPC` apps (zero `protoc`), compiled `FileDescriptor`s, or `.proto` files (`protoc --descriptor_set_out --include_imports`). Removes `jinja2`.
- **Trade-offs**: Generated client modules depend on `python-fast-grpc` (for `BaseAsyncClient`/`BaseSyncClient` and `codec.py`), in exchange for single-file portability, zero `*_pb2.py` import path issues, full static typing, HTTP/2 channel reuse, and zero `protoc` needed for `FastGRPC` apps.

### Approach 2: Multi-File Generated Client Wrapping External `*_pb2.py` / `*_pb2_grpc.py`
Replace `grpc.protos_and_services` with `import xxx_pb2, xxx_pb2_grpc` while fixing channel reuse, streaming, enums, and nested message paths.
- **Trade-offs**: Every client requires shipping and maintaining 3 synchronized files (`*_pb2.py`, `*_pb2_grpc.py`, `*_client.py`), inherits `protoc` Python relative/absolute import fragility, and always requires `grpcio-tools` even for `FastGRPC` apps.

### Approach 3: Dynamic Runtime Proxy Client (No Code Generation)
Dynamically construct untyped clients at runtime from reflection or `FastGRPC` apps.
- **Trade-offs**: Zero generated files, but loses static type checking (`mypy`) and IDE autocomplete, unsuitable for cross-team production SDKs.

**Why Approach 1 won**: Single-file self-contained clients with an embedded `FileDescriptorSet` align naturally with Stage 2's in-memory descriptor architecture, eliminate `*_pb2.py` distribution pain, provide full static typing + HTTP/2 reuse, and let FastGRPC drop `jinja2`.

---

## 5. Detailed Architecture Design

### 5.1 Module 1: `fast_grpc/client.py` (New Runtime Client Base)

#### `load_descriptor_pool`
```python
def load_descriptor_pool(encoded_descriptor_set: str) -> descriptor_pool.DescriptorPool:
    """Decode base64+zlib FileDescriptorSet into a fresh isolated DescriptorPool."""
```
- Decodes `base64.b64decode(encoded_descriptor_set.encode("ascii"))`, runs `zlib.decompress(...)`, parses `descriptor_pb2.FileDescriptorSet.FromString(...)`, creates a fresh `descriptor_pool.DescriptorPool()`, and registers each `fdp` via `pool.AddSerializedFile(fdp.SerializeToString())` (skipping duplicates safely if already present).

#### `ClientConfig` (`@dataclass`)
| Field | Type | Default | Notes |
|---|---|---|---|
| `target` | `str` | `"127.0.0.1:50051"` | gRPC target URI (e.g. `"127.0.0.1:50051"`, `"dns:///svc:50051"`) |
| `ssl_root_certificates` | `str \| Path \| bytes \| None` | `None` | CA root PEM file path or raw PEM bytes (enables TLS) |
| `ssl_private_key` | `str \| Path \| bytes \| None` | `None` | Client private key for mTLS |
| `ssl_certificate_chain` | `str \| Path \| bytes \| None` | `None` | Client certificate chain for mTLS |
| `credentials` | `grpc.ChannelCredentials \| None` | `None` | Explicit channel credentials (mutually exclusive with `ssl_*`) |
| `timeout` | `float \| None` | `None` | Default per-RPC timeout in seconds (must be `> 0`) |
| `metadata` | `Sequence[tuple[str, str \| bytes]] \| None` | `None` | Default request metadata prepended to per-call metadata |
| `options` | `Sequence[tuple[str, Any]] \| None` | `None` | gRPC channel options (keepalive, max message length, service_config) |
| `interceptors` | `Sequence[Any] \| None` | `None` | Client interceptors (`grpc.aio.ClientInterceptor` for async; sync client interceptors for sync) |
| `compression` | `grpc.Compression \| None` | `None` | Channel-level compression |

Validation in `__post_init__`:
- `timeout is not None and timeout <= 0` → `ValueError("timeout must be positive")`.
- `bool(ssl_private_key) != bool(ssl_certificate_chain)` → `ValueError`.
- `credentials is not None` together with any of `ssl_root_certificates`/`ssl_private_key`/`ssl_certificate_chain` → `ValueError`.

TLS credential loading helper `_resolve_credentials(config)`:
- If `config.credentials is not None`: return `config.credentials`.
- If any `ssl_*` field is set: read bytes (`val if isinstance(val, bytes) else Path(val).read_bytes()`), return `grpc.ssl_channel_credentials(root_certificates=..., private_key=..., certificate_chain=...)`.
- Else: return `None` (insecure channel).

#### `BaseAsyncClient` & `BaseSyncClient`
Both share the same constructor ergonomics:
```python
class BaseAsyncClient:
    def __init__(
        self,
        target: str = "127.0.0.1:50051",
        *,
        config: ClientConfig | None = None,
        channel: grpc.aio.Channel | None = None,
        ssl_root_certificates: str | Path | bytes | None = None,
        ssl_private_key: str | Path | bytes | None = None,
        ssl_certificate_chain: str | Path | bytes | None = None,
        credentials: grpc.ChannelCredentials | None = None,
        timeout: float | None = None,
        metadata: Sequence[tuple[str, str | bytes]] | None = None,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[Any] | None = None,
        compression: grpc.Compression | None = None,
    ) -> None: ...
```
- **Conflict validation**:
  - Passing `config` together with non-default shortcut args (including non-default `target`) → `ValueError`.
  - Passing external `channel` together with any channel-construction option (`ssl_*`, `credentials`, `options`, `interceptors`, `compression`) → `ValueError`.
- **Lazy channel creation & ownership (Our Call, Confirmed)**:
  - `self._channel`: `channel` if provided externally (`self._owns_channel = False`), else `None` (`self._owns_channel = True`).
  - `_ensure_channel()`:
    - On `BaseAsyncClient`: lazily calls `grpc.aio.secure_channel(target, creds, options=..., compression=..., interceptors=...)` or `grpc.aio.insecure_channel(target, options=..., compression=..., interceptors=...)` on `__aenter__` or first RPC call (safe to instantiate client outside a running event loop!).
    - On `BaseSyncClient`: lazily calls `grpc.secure_channel(target, creds, options=..., compression=...)` or `grpc.insecure_channel(target, options=..., compression=...)`; if `config.interceptors` is non-empty, wraps via `grpc.intercept_channel(raw_channel, *config.interceptors)` and retains `raw_channel` so `close()` reliably closes the underlying channel!
  - `await close()` (`BaseAsyncClient`) / `close()` (`BaseSyncClient`): idempotent; closes channel ONLY when `self._owns_channel` is `True` and resets `self._channel = None`.
  - Context manager: `async with client:` / `with client:` calls `_ensure_channel()` on enter and `close()` on exit.
- **Per-call `timeout` & `metadata` resolution**:
  - `_resolve_timeout(timeout)`: validates `timeout > 0` if passed; returns `timeout if timeout is not None else self._config.timeout`.
  - `_resolve_metadata(metadata)`: returns `tuple(self._config.metadata or ()) + tuple(metadata or ())` or `None` if empty.
- **4 Typed RPC Methods**:
  - `BaseAsyncClient`:
    - `async def _unary_unary(self, method: str, request: BaseModel, req_cls: type[Message], resp_cls: type[Message], resp_model: type[TResp], *, timeout=None, metadata=None) -> TResp`
    - `async def _unary_stream(...) -> AsyncIterator[TResp]` (yields `message_to_pydantic(pb_resp, resp_model)`)
    - `async def _stream_unary(..., requests: AsyncIterable[BaseModel] | Iterable[BaseModel], ...) -> TResp` (adapts both `AsyncIterable` and sync `Iterable` to serialized protobuf messages!)
    - `async def _stream_stream(..., requests: AsyncIterable[BaseModel] | Iterable[BaseModel], ...) -> AsyncIterator[TResp]`
  - `BaseSyncClient`:
    - `def _unary_unary(...) -> TResp`
    - `def _unary_stream(...) -> Iterator[TResp]`
    - `def _stream_unary(..., requests: Iterable[BaseModel], ...) -> TResp`
    - `def _stream_stream(..., requests: Iterable[BaseModel], ...) -> Iterator[TResp]`

---

### 5.2 Module 2: `fast_grpc/client_gen.py` (New Self-Contained Code Generator)

#### Public Interface
```python
class ClientGenerator:
    def __init__(
        self,
        file_descriptor: FileDescriptor,
        *,
        file_descriptor_set: descriptor_pb2.FileDescriptorSet | None = None,
    ) -> None: ...

    @classmethod
    def from_file_descriptor(
        cls,
        file_descriptor: FileDescriptor,
        *,
        file_descriptor_set: descriptor_pb2.FileDescriptorSet | None = None,
    ) -> "ClientGenerator": ...

    @classmethod
    def from_file_schema(cls, file_schema: FileSchema) -> "ClientGenerator": ...

    @classmethod
    def from_proto(
        cls,
        proto_path: str | Path,
        *,
        proto_paths: Sequence[str | Path] = (),
    ) -> "ClientGenerator": ...

    def render(self, *, is_async: bool = True) -> str: ...
```

#### Input Compilation Paths
1. **`from_file_descriptor`**: Recursively collects `file_descriptor` and all transitive `file_descriptor.dependencies` (topologically ordered, deduplicated) into a `FileDescriptorSet` via `CopyToProto`.
2. **`from_file_schema`**: Registers `file_schema` into a fresh isolated `DescriptorPool` via `register_file_schema(pool, file_schema)`, then delegates to `from_file_descriptor(fd)` — **zero `protoc`, zero `grpcio-tools`**!
3. **`from_proto`**:
   - Verifies `importlib.util.find_spec("grpc_tools") is not None` (else raises `ImportError` mentioning `pip install 'python-fast-grpc[tools]'`).
   - Runs `python -m grpc_tools.protoc` with ordered deduplicated `-I` paths (`proto_paths`, `proto.parent`, `"."` if relative), `--include_imports`, and `--descriptor_set_out=<tmp_file>` inside a `TemporaryDirectory`.
   - Loads the resulting `FileDescriptorSet` into an isolated `DescriptorPool`, locates the target `FileDescriptor` (matching the compiled proto's relative path / filename), and delegates to `from_file_descriptor(fd, file_descriptor_set=fds)`.

#### Code Generation Rules (Pinned Precisely)
1. **Embedded Descriptor Set**:
   - Encodes `fds.SerializeToString()` with `base64.b64encode(zlib.compress(..., level=9)).decode("ascii")`, wrapped neatly across 76-char string literal lines.
   - Module top initializes:
     ```python
     _DESCRIPTOR_POOL = load_descriptor_pool(_ENCODED_DESCRIPTOR_SET)
     ```
     and a tiny helper `_get_message_class(full_name: str) -> type[Message]` using `GetMessageClass(_DESCRIPTOR_POOL.FindMessageTypeByName(full_name))`.
   - For every RPC input/output message descriptor, binds a module-level constant `_MSG_<ClassName> = _get_message_class("<exact.proto.FullName>")` (eliminating ALL `pb2.Outer_Inner` bugs!).
2. **Class Naming & Topological Ordering**:
   - `_gen_class_name(desc.full_name, proto_package)`: strips `f"{proto_package}."` if present (and `proto_package` is non-empty), joins remaining `.`-separated segments with `_`. If two distinct descriptors collide on the same generated Python class name, disambiguates by keeping full package prefix or numeric suffix.
   - Walks all services' RPC `input_type` and `output_type` recursively (avoiding cycles via `_visiting` / `_visited` sets, skipping map-entry synthetic messages and `google.protobuf.Timestamp` well-known type), emitting enums first, then messages, then `Model.model_rebuild()` for every generated message, then client classes.
3. **Enum Codegen Fixes**:
   - Uses **`value.number`** (NOT `value.index`!).
   - Safe prefix stripping: `prefix = f"{camel_to_snake(enum_class_name).upper()}_"`. For each `EnumValueDescriptor`:
     - Candidate `stripped = val.name.removeprefix(prefix)` if `val.name.startswith(prefix)` else `val.name`.
     - Accept `stripped` ONLY if `stripped` is non-empty, matches `^[A-Za-z_][A-Za-z0-9_]*$`, is NOT a Python keyword (`keyword.iskeyword`), AND does not collide with another member name in the same enum; otherwise keep `val.name` (appending `_` if `keyword.iskeyword(val.name)`).
4. **Pydantic Model Field Codegen**:
   - Emits `from __future__ import annotations` at line 1.
   - Well-known `google.protobuf.Timestamp` → `datetime` (imports `from datetime import datetime` when used).
   - Map fields (`map_entry`) → `dict[K, V] = Field(default_factory=dict)`.
   - Repeated fields → `list[T] = Field(default_factory=list)`.
   - Real `oneof` groups (`not (len(o.fields) == 1 and o.fields[0].proto3_optional)`):
     - Compute the Python type annotation for each branch in the `oneof`.
     - **If all branches map to distinct protobuf wire/Python types** (e.g., `TextMsg | ImageMsg`, `int | str`, `bool | Color | int`): emit ONE field `<oneof.name>: <T1> | <T2> | None = None`.
     - **If two or more branches share the same Python/protobuf type** (e.g., `oneof id { string email = 1; string username = 2; }`): fall back to emitting each branch as its own flat optional field (`email: str | None = None`, `username: str | None = None`) — which Stage 2's `codec.py` natively encodes & decodes unambiguously!
   - `proto3_optional` fields OR `TYPE_MESSAGE` fields → `<T> | None = None`.
   - Plain proto3 scalar fields → `<T> = <proto3_default>` (`str = ""`, `int = 0`, `float = 0.0`, `bool = False`, `bytes = b""`).
   - Plain proto3 enum fields → `<EnumCls> = <EnumCls>.<zero_member>` (if a `0` member exists, else `<EnumCls>`).
   - Empty messages emit `pass`.
   - Emit `<ModelName>.model_rebuild()` after all model classes so recursive/mutually-recursive models validate cleanly.
5. **Client Class Codegen (Async & Sync)**:
   - Async (`is_async=True`): `class <ServiceName>Client(BaseAsyncClient):`
     - `UNARY_UNARY`: `async def <Method>(self, request: <Req>, *, timeout: float | None = None, metadata: Sequence[tuple[str, str | bytes]] | None = None) -> <Resp>:`
     - `UNARY_STREAM`: `async def <Method>(self, request: <Req>, *, timeout=None, metadata=None) -> AsyncIterator[<Resp>]:` (`async for item in self._unary_stream(...): yield item`)
     - `STREAM_UNARY`: `async def <Method>(self, requests: AsyncIterable[<Req>] | Iterable[<Req>], *, timeout=None, metadata=None) -> <Resp>:`
     - `STREAM_STREAM`: `async def <Method>(self, requests: AsyncIterable[<Req>] | Iterable[<Req>], *, timeout=None, metadata=None) -> AsyncIterator[<Resp>]:`
   - Sync (`is_async=False`): `class <ServiceName>Client(BaseSyncClient):`
     - Uses `def`, `Iterable[<Req>]`, `Iterator[<Resp>]`, and `yield from self._unary_stream(...)` / `self._stream_stream(...)`.
   - Emits ONLY the imports actually referenced in the generated file (clean `ruff check` + `mypy`).

---

### 5.3 Integration: `proto.py`, `app.py`, `cli.py`, `__init__.py`, `pyproject.toml`

1. **`fast_grpc/proto.py`**:
   - Delete `PROTO_TEMPLATE`, `PYTHON_TEMPLATE`, `ProtoDefine`, `ProtoStruct`, `ProtoService`, `ProtoMethod`, `ClientProtoField`, and `from jinja2 import Template`.
   - Retain `render_proto_file`, `ProtoBuilder`, `generate_type_name`.
   - Replace `ClientBuilder` with a clean compatibility wrapper around `ClientGenerator` (supporting `ClientBuilder(proto_path)` and `.render(is_async=...)` / `.get_proto()`? Specifically `ClientBuilder` aliases/subclasses `ClientGenerator` with `__init__(self, proto_path: str | Path, *, proto_paths=())` loading via `ClientGenerator.from_proto` AND preserving classmethods `from_proto`, `from_file_descriptor`, `from_file_schema`!).
   - Update `proto_to_python_client(proto_path: str | Path, is_async: bool = False, *, proto_paths: Sequence[str | Path] = ()) -> str` to delegate directly to `ClientGenerator.from_proto(proto_path, proto_paths=proto_paths).render(is_async=is_async)` (single compilation, zero stray `*_pb2.py` written to disk!).
2. **`fast_grpc/app.py`**:
   - `generate_client(self, *, is_async: bool = True, strict_field_numbers: bool | None = None) -> dict[str, str]`: builds `FileSchema`s via `self.build_schemas(...)` and renders `{schema.name: ClientGenerator.from_file_schema(schema).render(is_async=is_async)}` (zero `protoc`!).
   - `export_client(self, output_dir: str | Path = ".", *, is_async: bool = True, strict_field_numbers: bool | None = None) -> list[Path]`: writes `<output_dir>/<rel_dir>/<stem>_client.py` for each schema (with the same absolute-path guard as `export_proto`) and returns written paths.
3. **`fast_grpc/cli.py`**:
   - Add `client` command group with `generate` subcommand:
     ```text
     fast-grpc client generate <target> [-o/--out PATH] [--async | --sync] [--strict-numbers]
     fast-grpc client generate --proto <proto_file> [-o/--out PATH] [--async | --sync] [-I/--proto-path DIR ...]
     ```
   - Defaults to `--async` (`is_async=True`; mutually exclusive `--async` / `--sync`).
   - Exact `-o/--out` contract (default `"."`):
     - When `--proto` is given: if `-o` ends with `.py`, write directly to that file; else write `<out_dir>/<proto.stem>_client.py`.
     - When `<target>` (`module:attr`) is given: if `-o` ends with `.py`, allow when app has exactly 1 schema (write directly to that `.py` file), else raise `ValueError("App defines multiple proto files; pass a directory to -o")`; if `-o` does not end with `.py`, call `app.export_client(out, is_async=..., strict_field_numbers=...)`.
   - Reject providing BOTH `<target>` and `--proto`, or providing NEITHER (`ValueError` → exit code `1`).
4. **`fast_grpc/__init__.py` & `pyproject.toml`**:
   - Export `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `ClientGenerator` from `fast_grpc/__init__.py`.
   - Remove `jinja2` from `pyproject.toml`.

---

## 6. Testing Strategy

### 6.1 Unit Tests
- **`tests/test_client.py`** (New):
  - `ClientConfig` validations (`timeout <= 0`, mismatched mTLS key/cert, `credentials` + `ssl_*` conflict).
  - `BaseAsyncClient` / `BaseSyncClient`: conflict validation (`config` + kwargs, external `channel` + channel options), lazy channel creation (instantiable outside event loop!), single-channel reuse across multiple RPC calls, external channel NOT closed on `close()` / `__aexit__`, owned channel closed idempotently, default + per-call metadata merging, per-call timeout override, sync `grpc.intercept_channel` wrapping.
  - `load_descriptor_pool` round-trip isolation.
- **`tests/test_client_gen.py`** (New):
  - Enum non-sequential wire values (`OK=0, NOT_FOUND=404` → `404`, NOT `1`!), empty-strip / leading-digit (`STATUS_404`) / Python keyword (`STATUS_FROM`) / collision safe naming.
  - Nested messages (`Outer.Inner.Deep`) exact full-name lookup without `pb2.Outer_Inner`.
  - `google.protobuf.Timestamp` → `datetime`, `proto3_optional` → `T | None = None`, `repeated`/`map` default factories, distinct-type `oneof` → `Union`, duplicate-type `oneof` → flat optional fields, recursive models → `from __future__ import annotations` + `model_rebuild()`.
  - Generated code compiles cleanly with `compile(..., "<gen>", "exec")` and has zero unused imports (`ruff` / AST check).
  - `from_file_schema` works with zero `protoc` invocation (even with `subprocess.run` patched to fail!).
  - `from_proto` works with third-party imports (`google/protobuf/timestamp.proto`, sibling `common.proto`) and raises `ImportError` when `grpc_tools` is missing.
- **`tests/test_cli.py`, `tests/test_app.py`, `tests/test_proto.py`**:
  - `fast-grpc client generate` for both `<app_target>` (directory & single `.py` output, multi-proto `.py` rejection, `--sync`/`--async`, `--strict-numbers`) and `--proto` (with `-I`).
  - `app.generate_client()` and `app.export_client()`.
  - Verify `jinja2` is removed from `pyproject.toml` and `fast_grpc/`.

### 6.2 Real End-to-End Integration Tests (`tests/test_e2e.py`)
1. **Generated Async Client ↔ Live `FastGRPC` Server (All 4 RPC Modes + Rich Types)**:
   - Define a real `FastGRPC` app with all 4 RPC modes, nested/recursive models, `Timestamp`, `bytes`, non-sequential `IntEnum` (`CODE_NOT_FOUND = 404`), `Optional`, `oneof`, `list`, `dict`, and auth middleware checking `authorization` metadata.
   - Generate a standalone `client.py` via `app.export_client(tmp_path, is_async=True)` (zero `protoc`!) and dynamically import it from an isolated directory (with zero `.proto` or `*_pb2.py` files present!).
   - Use `async with GeneratedClient(...) as client:` to verify:
     - All 4 RPC modes (`unary_unary`, `unary_stream`, `stream_unary` accepting both `list` and async generator, `stream_stream`);
     - Single persistent channel reused across multiple RPCs;
     - Default & per-call `metadata` auth header passing;
     - Per-call `timeout` triggering `DEADLINE_EXCEEDED`;
     - Exact round-trip of `404` enum, `Timestamp`, raw `bytes`, `Optional` `None` vs falsy, `oneof`, and recursive tree!
2. **Generated Sync Client (`--sync`) ↔ Live `FastGRPC` Server (All 4 RPC Modes + TLS/mTLS)**:
   - Export sync client (`is_async=False`) from a hand-written `.proto` containing nested messages (`Outer.Inner`), non-sequential enum, and duplicate-type `oneof` (`string email` vs `string username`) via `proto_to_python_client(proto, is_async=False)`.
   - Run sync client calls in a worker thread (`asyncio.to_thread`) against a live TLS/mTLS `FastGRPC` server using `with GeneratedSyncClient(...) as client:`, verifying all 4 RPC modes, TLS/mTLS handshake, nested message round-trip, and sync channel interceptor execution!

---

## 7. What's Left to the Builder

- Exact formatting layout of the generated Python code (indentation, blank lines, docstrings) as long as it is deterministic, syntactically valid, and passes `ruff check` / `mypy`.
- Exact internal helper decomposition inside `client.py` and `client_gen.py`.
- Commit granularity across tasks.
