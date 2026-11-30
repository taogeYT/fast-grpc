# Stage 4: Production-Grade Python gRPC Client & Self-Contained Code Generator Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace FastGRPC's broken template-based `ClientBuilder` with a reusable HTTP/2 client runtime (`BaseAsyncClient` / `BaseSyncClient` / `ClientConfig`), a deterministic single-file self-contained `ClientGenerator` (embedding a compressed `FileDescriptorSet`), `FastGRPC` + CLI client generation entrypoints, and remove `jinja2`.

**Architecture:** `fast_grpc/client.py` provides lazy single-channel HTTP/2 reuse, TLS/mTLS, interceptors (including `grpc.intercept_channel` for sync), per-call `timeout`/`metadata`, and 4-mode RPC helpers backed by `codec.py`. `fast_grpc/client_gen.py` compiles from `FastGRPC`/`FileSchema` (zero `protoc`), `FileDescriptor`, or `.proto` (`protoc --descriptor_set_out --include_imports`) into one standalone `.py` module embedding a zlib+base64 `FileDescriptorSet` into an isolated `DescriptorPool`, looking up every message by exact protobuf full name. `proto.py` drops `jinja2` and legacy templates while retaining `ClientBuilder`/`proto_to_python_client` facades.

**Tech Stack:** Python `>=3.10`, `grpcio >=1.60.0`, `protobuf >=4.21.1`, Pydantic v2, optional `grpcio-tools >=1.60.0` (only for `--proto` input), stdlib `zlib`/`base64`/`argparse`/`keyword`, `pytest`/`pytest-asyncio`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-11-30-stage4-client-generator-design.md`

## Global Constraints

- Remove `jinja2` completely from `pyproject.toml` and `fast_grpc/`; FastGRPC 1.0 core runtime dependencies must be strictly 5 packages (`protobuf`, `grpcio`, `grpcio-reflection`, `grpcio-health-checking`, `pydantic`).
- Delete dead `PROTO_TEMPLATE`, `PYTHON_TEMPLATE`, `ProtoDefine`, `ProtoStruct`, `ProtoService`, `ProtoMethod`, `ClientProtoField` from `fast_grpc/proto.py`.
- Never use experimental `grpc.protos()` or `grpc.protos_and_services()`.
- Never create a gRPC channel per RPC call, and never call `grpc.aio.insecure_channel()`/`secure_channel()` inside `__init__` (lazy creation on `__aenter__` or first RPC so instantiation outside a running event loop always works).
- External injected `channel` is non-owning (`close()` / `__aexit__` MUST NOT close it) and rejects channel-construction options (`ssl_*`, `credentials`, `options`, `interceptors`, `compression`).
- Generated single-file clients must require zero `.proto` or `*_pb2.py` files at runtime and pass `compile(..., "exec")` with minimal imports (zero unused imports).

## Review Focus

1. **Instantiating `BaseAsyncClient` outside a running event loop & reusing one channel across RPCs** — Constructing an async client in synchronous code must not raise `RuntimeError: no running event loop`; one channel is lazily created and reused across calls, and externally injected channels are never closed by the client. (Pinned in Task 1)
2. **Sync `BaseSyncClient` with `interceptors` wrapping and clean teardown** — Because sync `grpc.insecure_channel`/`secure_channel` do not accept `interceptors=`, `BaseSyncClient` must wrap via `grpc.intercept_channel(raw_channel, *interceptors)` and still close the underlying `raw_channel` cleanly on `close()` / `with` exit. (Pinned in Task 1 & Task 5)
3. **Enum edge cases: non-sequential wire numbers (`404`), empty/digit/keyword strips (`STATUS`, `STATUS_404`, `STATUS_FROM`), and post-strip collisions (`STATUS_OK` + `OK`)** — `ClientGenerator` must use `value.number` (never `value.index`) and only strip the enum prefix when the result is non-empty, a valid identifier, non-keyword, and unique within the enum. (Pinned in Task 2)
4. **Generated code hygiene (zero unused imports, clean `compile()` across minimal & rich schemas)** — Minimal services without enums, `Timestamp`, `list`/`dict`, or streaming methods must omit unused imports (`IntEnum`, `datetime`, `Field`, `AsyncIterable`/`AsyncIterator`) so generated SDKs pass `ruff`/`mypy` cleanly. (Pinned in Task 2)
5. **CLI `fast-grpc client generate` `-o` guard for multi-proto apps and `--proto` transitive `-I` imports** — Passing a `.py` file to `-o` for a multi-proto app must fail with exit code `1` (preventing silent overwrite), and `--proto` with `-I` must embed transitive imported `.proto` descriptors so the standalone client runs without any `.proto` files present. (Pinned in Task 4)

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `fast_grpc/client.py` | Create | `load_descriptor_pool`, `ClientConfig`, `BaseAsyncClient`, `BaseSyncClient` (lazy channel reuse, TLS/mTLS, interceptors, 4-mode typed RPC helpers) |
| `fast_grpc/client_gen.py` | Create | `ClientGenerator` (`from_file_descriptor`, `from_file_schema`, `from_proto`, `render(is_async=...)`) producing standalone single-file `.py` clients |
| `fast_grpc/proto.py` | Modify | Remove `jinja2` and legacy template/struct classes; update `ClientBuilder` and `proto_to_python_client` to delegate to `ClientGenerator` |
| `fast_grpc/app.py` | Modify | Add `FastGRPC.generate_client()` and `FastGRPC.export_client()` |
| `fast_grpc/cli.py` | Modify | Add `fast-grpc client generate <target | --proto> [-o PATH] [--async | --sync] [-I DIR ...] [--strict-numbers]` |
| `fast_grpc/__init__.py` | Modify | Export `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `ClientGenerator` |
| `pyproject.toml` | Modify | Remove `jinja2` dependency |
| `tests/test_client.py`, `tests/test_client_gen.py` | Create | Unit tests for client runtime & code generator |
| `tests/test_proto.py`, `tests/test_app.py`, `tests/test_cli.py`, `tests/test_e2e.py` | Modify | Update tests for removed legacy templates + add CLI, app, and real async/sync generated-client E2E tests |

---

### Task 1: Production Client Runtime (`fast_grpc/client.py`)

**Files:**
- Create: `fast_grpc/client.py`
- Create: `tests/test_client.py`

**Interfaces:**
- Consumes: `pydantic_to_message`, `message_to_pydantic` (`fast_grpc/codec.py`)
- Produces:
  ```python
  MetadataType = Sequence[tuple[str, str | bytes]]

  def load_descriptor_pool(encoded_descriptor_set: str) -> descriptor_pool.DescriptorPool: ...

  @dataclass
  class ClientConfig:
      target: str = "127.0.0.1:50051"
      ssl_root_certificates: str | Path | bytes | None = None
      ssl_private_key: str | Path | bytes | None = None
      ssl_certificate_chain: str | Path | bytes | None = None
      credentials: grpc.ChannelCredentials | None = None
      timeout: float | None = None
      metadata: MetadataType | None = None
      options: Sequence[tuple[str, Any]] | None = None
      interceptors: Sequence[Any] | None = None
      compression: grpc.Compression | None = None

  class BaseAsyncClient:
      def __init__(self, target: str = "127.0.0.1:50051", *, config: ClientConfig | None = None, channel: grpc.aio.Channel | None = None, ...) -> None: ...
      async def close(self) -> None: ...
      async def __aenter__(self) -> Self: ...
      async def __aexit__(self, exc_type, exc, tb) -> None: ...
      async def _unary_unary(self, method: str, request: BaseModel, req_cls: type[Message], resp_cls: type[Message], resp_model: type[TResp], *, timeout: float | None = None, metadata: MetadataType | None = None) -> TResp: ...
      async def _unary_stream(...) -> AsyncIterator[TResp]: ...
      async def _stream_unary(..., requests: AsyncIterable[BaseModel] | Iterable[BaseModel], ...) -> TResp: ...
      async def _stream_stream(..., requests: AsyncIterable[BaseModel] | Iterable[BaseModel], ...) -> AsyncIterator[TResp]: ...

  class BaseSyncClient:
      def __init__(self, target: str = "127.0.0.1:50051", *, config: ClientConfig | None = None, channel: grpc.Channel | None = None, ...) -> None: ...
      def close(self) -> None: ...
      def __enter__(self) -> Self: ...
      def __exit__(self, exc_type, exc, tb) -> None: ...
      def _unary_unary(...) -> TResp: ...
      def _unary_stream(...) -> Iterator[TResp]: ...
      def _stream_unary(..., requests: Iterable[BaseModel], ...) -> TResp: ...
      def _stream_stream(..., requests: Iterable[BaseModel], ...) -> Iterator[TResp]: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_client.py` (pinning Review Focus #1 & #2)**

Cover:
- `test_client_config_validation`: `timeout <= 0`, mismatched `ssl_private_key` without `ssl_certificate_chain`, `credentials` + `ssl_root_certificates` conflict all raise `ValueError`.
- `test_client_constructor_conflicts`: passing `config` + shortcut kwarg (or non-default `target`) raises `ValueError`; passing external `channel` + any of `ssl_*`/`credentials`/`options`/`interceptors`/`compression` raises `ValueError`.
- `test_async_client_lazy_creation_outside_loop_reuse_and_ownership`: sync test function constructs `BaseAsyncClient("127.0.0.1:50051")` outside any event loop without error (channel still `None`); inside `asyncio.run(...)` entering `async with` creates ONE channel via `grpc.aio.insecure_channel` (reused across two `_unary_unary` calls) and closes it idempotently on exit; external injected `channel` is NOT closed on `close()` / `__aexit__`; default + per-call metadata merged and per-call timeout validated (`<= 0` raises `ValueError`) and overrides default timeout.
- `test_sync_client_intercept_channel_wrapping_and_close`: `BaseSyncClient` with `interceptors=[ic]` calls `grpc.insecure_channel(target, options=..., compression=...)` (no `interceptors` kwarg!), wraps via `grpc.intercept_channel(raw_channel, ic)`, and `close()` closes the underlying `raw_channel` idempotently.
- `test_load_descriptor_pool_roundtrip_and_isolation`: encodes a `FileDescriptorSet` with `zlib` + `base64`, loads into two independent pools via `load_descriptor_pool`, verifies both resolve `FindMessageTypeByName` without touching `descriptor_pool.Default()`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_client.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.client'`)

- [ ] **Step 3: Implement `fast_grpc/client.py`**

Implement `load_descriptor_pool`, `ClientConfig`, `BaseAsyncClient`, and `BaseSyncClient` per Spec Section 5.1:
- Use a sentinel `_UNSET` for `target` default detection so passing `BaseAsyncClient("other:50051", config=ClientConfig())` reliably raises `ValueError`.
- `_resolve_credentials(config)` supports both `bytes` and `str | Path` file paths for `ssl_root_certificates`, `ssl_private_key`, `ssl_certificate_chain`.
- `BaseSyncClient._ensure_channel()` creates `raw = grpc.secure_channel(...)` or `grpc.insecure_channel(...)`, keeps `self._raw_channel = raw`, wraps `self._channel = grpc.intercept_channel(raw, *interceptors)` when interceptors are configured, and `close()` closes `self._raw_channel` (or `self._channel`) idempotently when `self._owns_channel`.
- `BaseAsyncClient._stream_unary` and `_stream_stream` check `isinstance(requests, AsyncIterable)` to build an async generator `(pydantic_to_message(r, req_cls) async for r in requests)`, else a sync generator `(pydantic_to_message(r, req_cls) for r in requests)`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_client.py -v && poetry run mypy fast_grpc/client.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/client.py tests/test_client.py
git commit -m "feat(client): add ClientConfig, BaseAsyncClient, BaseSyncClient, and load_descriptor_pool"
```

---

### Task 2: Self-Contained Single-File Client Generator (`fast_grpc/client_gen.py`)

**Files:**
- Create: `fast_grpc/client_gen.py`
- Create: `tests/test_client_gen.py`

**Interfaces:**
- Consumes: `BaseAsyncClient`, `BaseSyncClient`, `load_descriptor_pool` (Task 1); `FileSchema` (`schema.py`); `register_file_schema` (`descriptor.py`); `camel_to_snake` (`utils.py`)
- Produces:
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

- [ ] **Step 1: Write failing tests in `tests/test_client_gen.py` (pinning Review Focus #3 & #4)**

Cover:
- `test_client_gen_enum_wire_numbers_and_safe_identifiers`: builds a proto containing:
  - non-sequential enum values (`CODE_OK = 0`, `CODE_NOT_FOUND = 404`, `CODE_INTERNAL = 500`) → generated enum has `OK = 0`, `NOT_FOUND = 404`, `INTERNAL = 500` (NOT `1`/`2`!);
  - tricky enum member names (`STATUS = 0`, `STATUS_404 = 404`, `STATUS_class = 1`, `STATUS_OK = 2`, `OK = 3`) → `STATUS` stays `STATUS` (not empty), `STATUS_404` stays `STATUS_404` (not `404`), `STATUS_class` stays `STATUS_class` (stripped `class` is a Python keyword), and colliding `STATUS_OK` + `OK` keeps both distinct without duplicate attribute names; executes generated code via `exec()` and validates the `IntEnum` values!
- `test_client_gen_nested_messages_timestamp_optional_oneof_recursive`: compiles a `.proto` via `ClientGenerator.from_proto(...)` featuring:
  - 3-level nested message `Outer.Inner.Deep` → `_get_message_class("pkg.Outer.Inner.Deep")` (no `pb2.Outer_Inner`!),
  - `google.protobuf.Timestamp` → `datetime` (no `google_protobuf_Timestamp` class!),
  - `optional string note = ...` → `note: str | None = None`,
  - distinct-type `oneof payload { Inner inner_val = ...; int32 num_val = ...; }` → `payload: Outer_Inner | int | None = None`,
  - duplicate-type `oneof identity { string email = ...; string username = ...; }` → flat `email: str | None = None` and `username: str | None = None`,
  - recursive `Node` (`repeated Node children`, `optional Node parent`) → `Node.model_rebuild()` works at runtime when `exec`'d!
- `test_client_gen_all_four_rpc_modes_async_and_sync`: verifies rendered async (`BaseAsyncClient`, `async def`, `AsyncIterable`/`AsyncIterator`, `self._unary_unary`/`_unary_stream`/`_stream_unary`/`_stream_stream`) AND sync (`BaseSyncClient`, `def`, `Iterable`/`Iterator`, `yield from`) client classes compile and instantiate cleanly via `exec()`.
- `test_client_gen_from_file_schema_zero_protoc`: patches `subprocess.run` to fail if called, generates async client directly from `SchemaBuilder(...).add_service(srv).build()` via `ClientGenerator.from_file_schema(schema).render(is_async=True)`, and executes it cleanly!
- `test_client_gen_minimal_imports_and_valid_syntax`: generates client for a minimal service with 1 simple unary method and no enums/timestamps/lists/dicts; parses AST to verify zero unused imports (`IntEnum`, `datetime`, `Field`, `AsyncIterable`, `AsyncIterator` absent) and clean `compile(..., "<gen>", "exec")`.
- `test_client_gen_from_proto_missing_grpc_tools_raises_import_error`: patches `importlib.util.find_spec` to return `None` and asserts `ImportError` mentioning `grpcio-tools`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_client_gen.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.client_gen'`)

- [ ] **Step 3: Implement `fast_grpc/client_gen.py`**

Implement `ClientGenerator` per Spec Section 5.2:
- `from_file_descriptor`: recursively collect transitive `file_descriptor.dependencies` into a `FileDescriptorSet` via `CopyToProto` when `file_descriptor_set is None`.
- `from_file_schema`: create fresh `DescriptorPool`, call `register_file_schema(pool, file_schema)`, delegate to `from_file_descriptor(fd)`.
- `from_proto`: verify `importlib.util.find_spec("grpc_tools") is not None`, run `grpc_tools.protoc` with ordered deduplicated `-I` paths (`proto_paths`, `proto.parent`, `"."` if relative), `--include_imports`, `--descriptor_set_out=<tmp>`, load `FileDescriptorSet` into fresh `DescriptorPool`, locate target `FileDescriptor` (matching normalized relative path or suffix `proto_path.name`), delegate to `from_file_descriptor(fd, file_descriptor_set=fds)`.
- Safe enum naming: track candidate stripped names across all values of an enum; strip `f"{camel_to_snake(enum_class_name).upper()}_"` ONLY when result matches `^[A-Za-z_][A-Za-z0-9_]*$`, is not `keyword.iskeyword`, and causes zero collision with any other value's stripped or raw name; append `_` if even raw name is a Python keyword. Emit `value.number` (never `value.index`).
- Track `oneof` branch type uniqueness by `(python_type, proto_wire_kind)` (where `proto_wire_kind` distinguishes `bool`, `enum`, `int`, `float`, `str`, `bytes`, `datetime`, and each `message_type.full_name`): distinct → single Union field `<oneof.name>: T1 | T2 | None = None`; duplicate → flat optional branch fields.
- Emit ONLY imports actually referenced by the generated models and client methods; emit `from __future__ import annotations`, compressed `_ENCODED_DESCRIPTOR_SET`, `_DESCRIPTOR_POOL = load_descriptor_pool(...)`, `_get_message_class`, `_MSG_<Name>` constants, enums, Pydantic models, `<Model>.model_rebuild()`, and client classes.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_client_gen.py -v && poetry run mypy fast_grpc/client_gen.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/client_gen.py tests/test_client_gen.py
git commit -m "feat(client-gen): add single-file self-contained ClientGenerator with embedded FileDescriptorSet"
```

---

### Task 3: Wire `proto.py`, `app.py`, `__init__.py`, and Remove `jinja2` (`pyproject.toml`)

**Files:**
- Modify: `fast_grpc/proto.py`
- Modify: `fast_grpc/app.py`
- Modify: `fast_grpc/__init__.py`
- Modify: `pyproject.toml`
- Modify: `tests/test_proto.py`, `tests/test_app.py`

**Interfaces:**
- Consumes: `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig` (Task 1); `ClientGenerator` (Task 2)
- Produces:
  - `fast_grpc/proto.py`: `ClientBuilder` (clean subclass/wrapper of `ClientGenerator` supporting `ClientBuilder(proto_path)` + classmethods), `proto_to_python_client(proto_path: str | Path, is_async: bool = False, *, proto_paths: Sequence[str | Path] = ()) -> str`, `ProtoBuilder`, `render_proto_file`, `generate_type_name` (NO `jinja2`, NO `PROTO_TEMPLATE`/`PYTHON_TEMPLATE`/`ProtoDefine`/`ProtoStruct`/`ProtoService`/`ProtoMethod`/`ClientProtoField`).
  - `FastGRPC.generate_client(self, *, is_async: bool = True, strict_field_numbers: bool | None = None) -> dict[str, str]`
  - `FastGRPC.export_client(self, output_dir: str | Path = ".", *, is_async: bool = True, strict_field_numbers: bool | None = None) -> list[Path]`
  - `fast_grpc/__init__.py`: exports `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `ClientGenerator`.
  - `pyproject.toml`: `jinja2` removed.

- [ ] **Step 1: Write failing tests in `tests/test_proto.py` and `tests/test_app.py`**

In `tests/test_proto.py`:
- Replace legacy `ProtoDefine`/`ClientProtoField` tests with tests verifying:
  - Legacy template symbols (`PROTO_TEMPLATE`, `PYTHON_TEMPLATE`, `ProtoDefine`, `ProtoStruct`, `ProtoService`, `ProtoMethod`, `ClientProtoField`) are removed from `fast_grpc.proto`.
  - `proto_to_python_client(proto_path, is_async=False)` and `ClientBuilder(proto_path).render(is_async=True)` generate runnable self-contained client code with zero stray `*_pb2.py` written next to `proto_path`.

In `tests/test_app.py`:
- Add:
  - `test_app_generate_and_export_client_zero_protoc(tmp_path)`: patches `subprocess.run` to fail if called; calls `app.generate_client(is_async=True)` and `app.export_client(tmp_path, is_async=True)` (including nested `proto="sub/greeter.proto"` → `tmp_path / "sub" / "greeter_client.py"`), and rejects absolute `service.proto` with explicit different `output_dir`.
  - `test_stage4_public_exports_and_jinja2_removed`: verifies `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `ClientGenerator` exported from `fast_grpc`, and `jinja2` is absent from `pyproject.toml` and `fast_grpc/`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_proto.py tests/test_app.py -v`
Expected: FAIL

- [ ] **Step 3: Update `proto.py`, `app.py`, `__init__.py`, and `pyproject.toml`**

1. In `fast_grpc/proto.py`: remove `jinja2` import and all legacy template/struct classes (`PROTO_TEMPLATE`, `PYTHON_TEMPLATE`, `ProtoDefine`, `ProtoStruct`, `ProtoService`, `ProtoMethod`, `ClientProtoField`); wrap `ClientGenerator` in `ClientBuilder` (allowing `ClientBuilder(proto_path, proto_paths=...)` plus `.from_proto`, `.from_file_descriptor`, `.from_file_schema`, `.render(is_async=...)`) and delegate `proto_to_python_client(proto_path, is_async=False, *, proto_paths=())` to `ClientGenerator.from_proto(proto_path, proto_paths=proto_paths).render(is_async=is_async)`.
2. In `fast_grpc/app.py`: implement `generate_client()` and `export_client()` using `self.build_schemas(strict_field_numbers=...)` and `ClientGenerator.from_file_schema(file_schema).render(is_async=is_async)`.
3. In `fast_grpc/__init__.py`: export `BaseAsyncClient`, `BaseSyncClient`, `ClientConfig`, `ClientGenerator`.
4. In `pyproject.toml`: remove `jinja2 = ">=2.11.2"`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_proto.py tests/test_app.py -v && poetry run mypy fast_grpc`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/proto.py fast_grpc/app.py fast_grpc/__init__.py pyproject.toml tests/test_proto.py tests/test_app.py
git commit -m "feat(app,proto): wire ClientGenerator to FastGRPC/proto facades and remove jinja2 dependency"
```

---

### Task 4: CLI `fast-grpc client generate` (`fast_grpc/cli.py`)

**Files:**
- Modify: `fast_grpc/cli.py`
- Modify: `tests/test_cli.py`

**Interfaces:**
- Consumes: `FastGRPC.generate_client()`, `FastGRPC.export_client()` (Task 3); `ClientGenerator.from_proto()` (Task 2)
- Produces:
  - `fast-grpc client generate <target> [-o/--out PATH] [--async | --sync] [--strict-numbers]`
  - `fast-grpc client generate --proto <proto_file> [-o/--out PATH] [--async | --sync] [-I/--proto-path DIR ...]`

- [ ] **Step 1: Write failing tests in `tests/test_cli.py` (pinning Review Focus #5)**

Add:
- `test_cli_client_generate_from_app_dir_and_single_file(tmp_path, monkeypatch, capsys)`: generates async client into directory (`-o out_dir` → `cli_svc_client.py`) and sync client into explicit `.py` path (`-o custom.py --sync`), verifies generated code compiles and uses `BaseAsyncClient` / `BaseSyncClient`, verifies `--strict-numbers` enforcement.
- `test_cli_client_generate_multi_proto_file_guard_and_proto_imports(tmp_path, monkeypatch, capsys)`:
  - Multi-proto `FastGRPC` app (two services with `a.proto` and `b.proto`): passing `-o single.py` returns exit code `1` with clear stderr error; passing `-o out_dir` returns `0` and writes both `a_client.py` and `b_client.py`.
  - `--proto main.proto -I common_dir -o out/main_client.py` where `main.proto` imports `common.proto` from `common_dir`: returns `0`, then importing and executing `out/main_client.py` AFTER deleting `common_dir` & `main.proto` succeeds (proving transitive descriptors are embedded!).
  - Passing both `<target>` and `--proto`, or neither, returns exit code `1`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_cli.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `client generate` subcommand in `fast_grpc/cli.py`**

Add `client` subparser group with `generate` command (`target` optional positional `nargs="?"`, `--proto`, `-o/--out` default `"."`, mutually exclusive `--async` default / `--sync`, `-I/--proto-path` repeatable, `--strict-numbers`). Implement the exact `-o` `.py` vs directory routing rules from Spec Section 5.3, printing each written path to stdout and returning `0` on success or `1` on error.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_cli.py -v && poetry run mypy fast_grpc/cli.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/cli.py tests/test_cli.py
git commit -m "feat(cli): add fast-grpc client generate command for app targets and .proto files"
```

---

### Task 5: Real Async & Sync Generated-Client E2E Tests (`tests/test_e2e.py`) & Final 1.0 Verification

**Files:**
- Modify: `tests/test_e2e.py`

**Interfaces:**
- Consumes: Complete FastGRPC 1.0 public API (Stages 1–4) + real `grpc.aio` server + dynamically imported standalone generated async & sync clients
- Produces: 2 comprehensive real-network E2E tests proving end-to-end production readiness of both generated async and sync clients.

- [ ] **Step 1: Add the 2 Stage 4 E2E tests in `tests/test_e2e.py`**

1. `test_e2e_generated_async_client_all_modes_and_rich_types(tmp_path)`:
   - Define a real `FastGRPC` app (`strict_field_numbers=True`) with `@app.middleware()` requiring `authorization == "Bearer tok"`, all 4 RPC modes (`unary_unary`, `unary_stream`, `stream_unary`, `stream_stream`, plus a slow method `await asyncio.sleep(2.0)`), and rich models featuring non-sequential `IntEnum` (`OK=0, NOT_FOUND=404`), `Timestamp`, raw `bytes` (`b"abcd"`, `b"\x00\xff"`), `Optional` scalar & nested message, `Union` `oneof`, `list`, `dict`, and recursive `TreeNode`.
   - Export standalone client into `client_dir = tmp_path / "isolated_sdk"` via `app.export_client(client_dir, is_async=True)` (zero `protoc`!) and assert ONLY `*_client.py` exists in `client_dir` (no `.proto`, no `*_pb2.py`).
   - Dynamically load the generated client module via `importlib.util.spec_from_file_location`.
   - Start `ServerRunner(app, ServerConfig(host="127.0.0.1", port=0, reflection_enable=False))` and connect via `async with mod.RichSvcClient(f"127.0.0.1:{runner.bound_port}", metadata=[("authorization", "Bearer tok")]) as client:`:
     - Verify single channel object identity (`ch_before = client._channel`) is reused across multiple calls;
     - Verify all 4 RPC modes succeed (testing BOTH `list[Req]` and an async generator for `stream_unary` / `stream_stream`);
     - Verify lossless round-trip of `404` enum, `Timestamp`, `b"abcd"`, `b"\x00\xff"`, `Optional` `None` vs falsy `""`/`0`, `oneof`, and recursive tree;
     - Verify per-call `timeout=0.1` against slow method raises `grpc.aio.AioRpcError` with `DEADLINE_EXCEEDED`;
     - Verify per-call metadata override works and unauthorized client without metadata gets `UNAUTHENTICATED`.
2. `test_e2e_generated_sync_client_tls_mtls_nested_and_flat_oneof(tmp_path)`:
   - Write a hand-crafted `.proto` containing nested `Outer.Inner`, non-sequential enum (`CODE_MISSING = 404`), duplicate-type `oneof identity { string email = 1; string username = 2; }`, and all 4 RPC modes; generate standalone sync client via `proto_to_python_client(proto_file, is_async=False)` into an isolated `sync_sdk/sync_client.py` (deleting `.proto` before importing the client!).
   - Mount a matching `Pb2Service` on a live TLS + mTLS `FastGRPC` server (reusing `openssl` cert generation helper in `tmp_path`).
   - Run sync client calls via `await asyncio.to_thread(...)` using `with mod.SyncSvcClient(..., ssl_root_certificates=ca_crt, ssl_private_key=cli_key, ssl_certificate_chain=cli_crt, interceptors=[recording_sync_interceptor]) as client:`:
     - Verify all 4 RPC modes succeed over real mTLS;
     - Verify sync `UnaryUnaryClientInterceptor` executed;
     - Verify `Outer.Inner`, `404` enum, and duplicate-type `oneof` (`email` vs `username`) round-trip losslessly;
     - Verify unauthenticated TLS-only client without client cert is rejected under mTLS.

- [ ] **Step 2: Run E2E tests**

Run: `poetry run pytest tests/test_e2e.py -v`
Expected: All E2E tests PASS

- [ ] **Step 3: Run full 1.0 release-readiness verification**

Run:
```bash
poetry run ruff check fast_grpc examples
poetry run ruff format --check fast_grpc examples
poetry run mypy fast_grpc
poetry run pytest tests -v
! grep -rn "jinja2\|logzero" fast_grpc/ pyproject.toml
git status --short
```
Expected: All checks PASS, zero `jinja2` or `logzero` hits, spotless working tree.

- [ ] **Step 4: Commit**

```bash
git add tests/test_e2e.py
git commit -m "test(e2e): add real async and sync generated-client E2E tests for Stage 4"
```
