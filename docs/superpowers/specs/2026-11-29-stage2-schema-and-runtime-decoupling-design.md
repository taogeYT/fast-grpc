# Stage 2 Design: Build/Runtime Decoupling & Protobuf/Pydantic Schema Evolution Engine

Date: 2026-11-29
Status: Approved
Target Release Line: FastGRPC 1.0 (Stage 2 of 4)

## 1. Intent & Why

Stage 1 hardened FastGRPC's server runtime (async health checking, cancellable deadlines, `lifespan`, `ServerRunner`, real E2E tests). However, two structural flaws still block production adoption:

1. **Build-time and runtime remain tightly coupled**:
   - `FastGRPC.add_to_server()` calls `setup()`, which writes `.proto` files to disk and forks `python -m grpc_tools.protoc` at server startup. This fails on read-only container filesystems, races across multi-worker startups, and forces production images to ship the build-time compiler `grpcio-tools`.
   - `protoc_compile()` blindly compiles *every* `.proto` file in `proto.parent` with hardcoded `-I.` and `--python_out=.`, breaking on absolute paths or sibling `.proto` files.
2. **Schema generation and serialization are fragile and unsafe for evolution**:
   - Field numbers are assigned solely by declaration order (`enumerate(..., 1)`), with no explicit field numbering or `reserved` support — inserting or removing a field silently breaks wire compatibility with existing clients.
   - `ProtoBuilder.convert_message()` puts models in `messages` *after* recursing through fields, causing `RecursionError` on self-referential/tree models; it ignores Python 3.10+ `X | None` (`types.UnionType`), silently drops extra types in `Union[A, B]`, loses proto3 `optional` explicit presence, fails to detect cross-module class name collisions, and has unreachable generic naming code (`isinstance(list[str], type)` is `False`).
   - `pydantic_to_message()` passes raw `schema.model_dump()` to `google.protobuf.json_format.ParseDict()`, which empirically fails with `ParseError` on `datetime`, `UUID`, and raw `bytes` (or silently corrupts 4-byte ASCII values by base64-decoding them). `message_to_pydantic()` loses `None` semantics for unset optional scalar and nested message fields.

Stage 2 replaces runtime disk compilation with an **in-memory `FileDescriptorProto` runtime + build-time CLI**, introduces a **unified Schema IR with explicit field numbering & full type support**, and replaces `ParseDict` with a **native descriptor-driven Protobuf ↔ Pydantic codec**.

### 4-Stage Roadmap Position
1. **Stage 1 (Done)**: Runtime reliability, `ServerRunner`, `HealthManager`, real timeouts, E2E tests.
2. **Stage 2 (This Spec)**: In-memory runtime descriptors, build-time CLI, Schema IR & evolution (explicit field numbers, `reserved`, `optional`, `oneof`, recursive models), and native codec.
3. **Stage 3 (Next)**: Unified middleware / `grpc.aio.ServerInterceptor`, customizable exception mapping, service-level middleware, migration from `logzero` to stdlib `logging`.
4. **Stage 4**: `ClientBuilder` overhaul (reusable channels, streaming modes, enum/nested message fixes).

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Zero-disk, zero-`protoc` runtime for `Service`**: Compile Pydantic models and `Service` definitions directly into in-memory `FileDescriptorProto`s registered in a per-binding isolated `DescriptorPool`, mounted onto `grpc.aio.Server` via `grpc.method_handlers_generic_handler`, and fully visible to `grpc_reflection.v1alpha` alongside `Pb2Service` and `HealthManager`.
2. **Clean build-time export & CLI**: Provide `app.export_proto()`, `app.compile_proto()`, and a stdlib `argparse` CLI (`fast-grpc proto export` / `fast-grpc proto compile`). Fix `protoc_compile()` for single-file and arbitrary-path compilation. Demote `grpcio-tools` from a core runtime dependency to optional extra `[tools]`.
3. **Production-safe Schema Evolution**:
   - Explicit field numbers via `Annotated[T, ProtoField(n)]` (compatible with existing `ProtoTag` aliases such as `Uint64`).
   - Model-level `reserved` numbers, ranges, and names via `__proto_reserved__`.
   - Strict rejection of mixed numbered/unnumbered fields in the same model, plus opt-in `strict_field_numbers=True` / CLI `--strict-numbers` to require explicit numbering across all models.
   - Recursive/self-referential models, Python 3.10+ `X | None` & `Optional[T]` → proto3 `optional`, multi-type `Union[A, B]` → proto3 `oneof`, cross-module duplicate message/enum name collision detection, valid map key checks, and proto3 enum zero-value rules.
4. **Lossless native Protobuf ↔ Pydantic codec (`fast_grpc/codec.py`)**: Directly read/write protobuf messages by `FieldDescriptor` for both in-memory `Service` and precompiled `Pb2Service`, supporting raw `bytes`, `datetime` (ISO string and `google.protobuf.Timestamp`), `UUID`, `IntEnum`, `Optional` (`HasField` presence for scalars & nested messages), `oneof` (`WhichOneof`), `repeated`, and `map`.
5. **Wire-level proof**: E2E tests verify that official `protoc`-generated gRPC client stubs interoperate seamlessly with FastGRPC's pure in-memory server (including from a read-only working directory).

### Non-Goals (Deferred to Stages 3–4)
- Redesigning `ServerErrorMiddleware` exception mapping, unifying unary/streaming middleware pipelines, or migrating off `logzero` (Stage 3).
- Rewriting `ClientBuilder` / `PYTHON_TEMPLATE` (Stage 4; Stage 2 keeps existing `ClientBuilder` working without regressions).
- Supporting arbitrary custom third-party `.proto` `import`s purely in memory without their compiled `*_pb2` module already loaded (those use `Pb2Service` or pre-imported `*_pb2` modules registered in `descriptor_pool.Default()`).
- Supporting proto2 syntax or Protobuf Editions (`2023+`); FastGRPC targets `proto3`.

### Anti-Goals
- Running `protoc` or writing any files to disk during `FastGRPC.add_to_server()`, `ServerRunner.start()`, or `app.run()`.
- Diverging between in-memory `FileDescriptorProto` wire layout and exported `.proto` file output (both MUST be produced from the exact same Schema IR).
- Silently dropping types in `Union[A, B]` or silently renumbering fields when a model mixes numbered and unnumbered fields.
- Keeping `json_format.ParseDict` in the hot Pydantic → Protobuf path.

---

## 3. Constraints & Breaking Changes Policy

Follows the approved **Strategy A (disciplined `1.0` breaking cleanup)**:

### Dependency Changes
- **`grpcio-tools`**: Moved from core `[tool.poetry.dependencies]` to optional extra `[tool.poetry.extras]` `tools = ["grpcio-tools"]` (and kept in dev dependencies for tests). Calling `protoc_compile()` or `fast-grpc proto compile` without `grpcio-tools` installed raises a clear `ImportError` with installation instructions.
- **CLI entrypoint**: Added under `[tool.poetry.scripts]`: `fast-grpc = "fast_grpc.cli:main"` using stdlib `argparse` (zero new runtime dependencies).

### Intentional `1.0` Breaking Changes in Stage 2
1. **Runtime compilation removed from `FastGRPC`**:
   - Removed `auto_gen_proto`, `compile_proto`, and `generate_mypy` parameters from `FastGRPC.__init__()`, and removed `FastGRPC.setup()`.
   - `FastGRPC.add_to_server()` / `app.run()` always register `Service` definitions in memory with zero disk writes.
   - Users needing `.proto` files or `*_pb2.py` stubs call `app.export_proto(...)`, `app.compile_proto(...)`, or `fast-grpc proto export` / `fast-grpc proto compile`.
2. **Stricter Schema validation**:
   - Mixing explicit `ProtoField(n)` and unnumbered fields in the same `BaseModel` raises `ValueError`.
   - Two distinct Python models/enums in the same `.proto` file resolving to the same protobuf message/enum name raise `ValueError`.
   - Proto3 enums with no member equal to `0`, invalid map key types (e.g., `dict[float, str]`, `dict[bytes, str]`), `repeated` inside `repeated`/`oneof`, or `map` inside `oneof` raise `ValueError`.
3. **`proto.py` internal struct naming**: `ProtoField` exported from `fast_grpc` / `fast_grpc.types` is now the field-number annotation metadata class (`ProtoField(number=1)`). `ClientBuilder`'s internal template helper in `fast_grpc/proto.py` is renamed to `ClientProtoField` (retaining `ProtoField` alias only if needed internally? No — clean break under Strategy A; `tests/test_proto.py` updated accordingly).

---

## 4. Approaches Considered

### Approach 1: Pure In-Memory `FileDescriptorProto` Runtime + Build-Time CLI (Selected)
Extract a single **Schema IR** from Pydantic models and `Service` definitions, driving two backends:
1. **Runtime backend**: IR → `FileDescriptorProto` → isolated `DescriptorPool` (seeded with `Pb2Service`, `Health`, `Reflection`, and well-known type descriptors) → `GetMessageClass` + `grpc.method_handlers_generic_handler`.
2. **Build-time backend**: IR → `.proto` text (`app.export_proto()` / `fast-grpc proto export`) + optional `protoc_compile` (`app.compile_proto()` / `fast-grpc proto compile`). `grpcio-tools` becomes optional `[tools]`.

- **Trade-offs**: Requires building and testing a `FileDescriptorProto` compiler from IR, and third-party custom `.proto` imports require pre-imported `pb2` or `Pb2Service`. In exchange, runtime is 100% disk-free, `protoc`-free, read-only-container-safe, millisecond startup, isolated across multiple apps in one process, and preserves FastAPI's edit-and-run DX.

### Approach 2: Build-Time CLI Only + Runtime Read-Only Precompiled `pb2` Loader
Move `.proto` generation and `protoc_compile()` into a CLI; runtime refuses to start unless precompiled `*_pb2.py`/`*_pb2_grpc.py` exist on disk.
- **Trade-offs**: Zero custom descriptor-construction code and full `protoc` feature parity, but forces a manual build/codegen step after every Pydantic model edit, losing FastGRPC's zero-boilerplate code-first DX.

### Approach 3: Keep Startup Compilation, Fix Only `protoc_compile()` and Schema Engine
Fix `protoc_compile()` path handling and Schema/codec bugs while keeping `auto_gen_proto`/`compile_proto` on `FastGRPC`.
- **Trade-offs**: Smallest diff, but fails to separate build-time from runtime and leaves production containers carrying `grpcio-tools` and risking startup disk writes.

**Why Approach 1 won**: A shared Schema IR feeding both in-memory descriptors and exported `.proto` files delivers both FastAPI-like developer ergonomics and true read-only-container production architecture.

---

## 5. Detailed Architecture Design

### 5.1 Module Architecture Overview

```text
User Pydantic Models + Service / Pb2Service + FastGRPC
  │
  ├── fast_grpc/types.py         ProtoField(number, name), ProtoTag, Timestamp, Sint32/64, Float, Uint/Int/Double, Empty
  │
  ├── fast_grpc/schema.py        Unified Schema IR + SchemaBuilder (Pydantic/Service → FileSchema)
  │     │                         Handles explicit numbers, reserved, strict mode, recursion, Optional, oneof,
  │     │                         name-collision detection, map/enum/oneof validation, generic naming
  │     ├──▶ fast_grpc/descriptor.py   Runtime backend: FileSchema → FileDescriptorProto → isolated DescriptorPool
  │     │                              (seeds WKT, Pb2Service, Health, Reflection descriptors)
  │     └──▶ fast_grpc/proto.py        Text backend: FileSchema → .proto file rendering (ProtoBuilder facade)
  │                                    (+ preserves ClientBuilder untouched for Stage 4)
  │
  ├── fast_grpc/codec.py         Native FieldDescriptor-driven Protobuf ↔ Pydantic codec
  │                               (bytes, datetime/Timestamp, UUID, IntEnum, Optional/HasField, oneof/WhichOneof, repeated, map)
  │
  ├── fast_grpc/service.py       Service mounts via generic_rpc_handler + DescriptorPool; Pb2Service mounts via pb2_grpc;
  │                               BoundService carries descriptor_pool & service_descriptor
  │
  ├── fast_grpc/app.py           Declarative FastGRPC (strict_field_numbers, build_schemas, export_proto, compile_proto,
  │                               in-memory add_to_server) + ServerRunner passes isolated DescriptorPool to reflection
  │
  └── fast_grpc/cli.py           stdlib argparse CLI: `fast-grpc proto export` & `fast-grpc proto compile`
```

---

### 5.2 User-Facing Type & Evolution Annotations (`fast_grpc/types.py`)

#### New `ProtoField` Annotation
```python
class ProtoField:
    __slots__ = ("number", "name")

    def __init__(self, number: int, *, name: str | None = None) -> None:
        ...
```
- Validation in `__init__`:
  - `number` must be an `int` (not `bool`), `1 <= number <= 536_870_911`, and NOT in protobuf's reserved implementation range `19_000 <= number <= 19_999` → else `ValueError`.
  - `name` (optional override for `oneof` branch field name or proto field name): if provided, must be a valid proto identifier matching `^[A-Za-z_][A-Za-z0-9_]*$` → else `ValueError`.
- Composes naturally with existing `ProtoTag` aliases and `Optional` / `Union`:
  ```python
  class User(BaseModel):
      __proto_reserved__ = (2, (5, 7), "legacy_nick")

      id: Annotated[Uint64, ProtoField(1)]
      email: Annotated[str | None, ProtoField(3)] = None          # outer Annotated
      bio: Annotated[str, ProtoField(4)] | None = None            # inner Annotated (both supported!)
      created_at: Annotated[Timestamp, ProtoField(8)]             # google.protobuf.Timestamp
      contact: Annotated[EmailContact, ProtoField(9)] | Annotated[PhoneContact, ProtoField(10)]
  ```

#### Additional Convenience Type Aliases
- Keep: `Empty`, `ProtoTag`, `PYTHON_TO_PROTOBUF_TYPES`, `Uint32`, `Uint64`, `Int32`, `Int64`, `Double`.
- Add:
  - `Sint32 = Annotated[int, Field(ge=-(2**31), lt=2**31), ProtoTag(name="sint32")]`
  - `Sint64 = Annotated[int, Field(ge=-(2**63), lt=2**63), ProtoTag(name="sint64")]`
  - `Float = Annotated[float, ProtoTag(name="float")]`
  - `Timestamp = Annotated[datetime, ProtoTag(name="google.protobuf.Timestamp", package="google/protobuf/timestamp.proto")]`
- Export `ProtoField`, `Sint32`, `Sint64`, `Float`, `Timestamp` in `fast_grpc/__init__.py`.

#### Model-Level `reserved` Declaration
- Declared on any `BaseModel` subclass via a class attribute (ignored by Pydantic v2 as dunder):
  ```python
  __proto_reserved__: ClassVar[Sequence[int | tuple[int, int] | str]]
  ```
- Each item is validated:
  - `int` (not `bool`): single reserved field number (`1 <= n <= 536_870_911`).
  - `tuple[int, int]`: inclusive range `(start, end)` with `1 <= start <= end <= 536_870_911`. (Note: converted to `reserved start to end;` in `.proto` text and `reserved_range(start=start, end=end + 1)` — exclusive end — in `FileDescriptorProto`!)
  - `str`: valid proto identifier reserved field name.
  - Any other type or invalid range raises `ValueError`.

---

### 5.3 Unified Schema IR & `SchemaBuilder` (`fast_grpc/schema.py`)

#### IR Dataclasses (Frozen/Clean)
- `EnumValueSchema(name: str, number: int)`
- `EnumSchema(name: str, values: tuple[EnumValueSchema, ...])`
- `FieldSchema`:
  - `name: str`
  - `number: int`
  - `proto_type: str` (e.g. `"string"`, `"int32"`, `"bytes"`, `"Address"`, `"google.protobuf.Timestamp"`)
  - `kind: Literal["scalar", "message", "enum", "repeated", "map"]`
  - `optional: bool = False` (true for proto3 explicit-presence `optional` fields)
  - `map_key_type: str | None = None` (scalar key type when `kind == "map"`)
  - `map_value_kind: Literal["scalar", "message", "enum"] | None = None`
  - `map_value_type: str | None = None`
  - `element_kind: Literal["scalar", "message", "enum"] | None = None` (when `kind == "repeated"`)
  - `package: str = ""` (external proto import path, e.g. `"google/protobuf/timestamp.proto"`)
  - `oneof_name: str | None = None` (set when field belongs to a real `oneof`)
- `OneofSchema(name: str, fields: tuple[FieldSchema, ...])`
- `MessageSchema(name: str, fields: tuple[FieldSchema, ...], oneofs: tuple[OneofSchema, ...], reserved_numbers: tuple[int | tuple[int, int], ...], reserved_names: tuple[str, ...])`
- `MethodSchema(name: str, input_type: str, output_type: str, client_streaming: bool, server_streaming: bool)`
- `ServiceSchema(name: str, methods: tuple[MethodSchema, ...])`
- `FileSchema(name: str, package: str, dependencies: tuple[str, ...], enums: dict[str, EnumSchema], messages: dict[str, MessageSchema], services: tuple[ServiceSchema, ...])`

#### `SchemaBuilder` Rules (Pinned Precisely)
1. **Recursive / Self-Referential Models**:
   - Register placeholder entry (`self._in_progress` / pre-allocated name mapping `self._message_names[schema] = msg_name`) **before** recursing into `schema.model_fields`.
   - Handle forward references already resolved by Pydantic v2 (`model.model_rebuild()` / `model_fields` annotations).
2. **Duplicate Name Collision Detection**:
   - Track `self._name_to_python_type: dict[str, type]` across all messages and enums in a `FileSchema`.
   - If two distinct Python classes (`cls_a is not cls_b`) produce the same protobuf message/enum name in the same file, raise `ValueError(f"Duplicate protobuf type name '{name}': {cls_a} vs {cls_b}")`.
3. **Generic Type Naming (`generate_type_name`)**:
   - Remove the broken `if not isinstance(type_, type): raise ValueError` gate before `get_origin(type_)`!
   - Check `origin = get_origin(type_)` first so `list[User]` → `UserList`, `dict[str, User]` → `StrUserDict`, `Response[list[User]]` → `UserListResponse`, `Response[User]` → `UserResponse`.
4. **Field Numbering & `reserved` Rules**:
   - Extract `ProtoField` from both outer `field_info.metadata` and inner `Annotated[...]` (for `Optional` / `Union` branches).
   - For a `BaseModel`, inspect all effective proto fields (normal fields + every branch of every `oneof`):
     - If `strict_field_numbers=True` and any field lacks `ProtoField(n)` → `ValueError`.
     - If some fields have `ProtoField(n)` and others do not → `ValueError("Model 'X' mixes explicit ProtoField numbers with unnumbered fields")`.
     - If all fields are unnumbered → assign sequential numbers starting from `1`, skipping any numbers in `__proto_reserved__` and `19000..19999`.
     - If all fields are numbered → verify no duplicate numbers, no number colliding with `__proto_reserved__` numbers/ranges, and no field name colliding with `__proto_reserved__` names → else `ValueError`.
     - Placing `ProtoField(n)` on the *outer* `Union[A, B]` (a multi-type `oneof`) instead of on individual branches raises `ValueError`.
5. **Type Unwrapping (`Optional`, `X | None`, `Union[A, B]`, `Annotated`, `Sequence`, `dict`)**:
   - Recognize BOTH `typing.Union` AND `types.UnionType` (Python 3.10+ `X | Y`)!
   - Strip `type(None)` from union args:
     - **0 non-None args** (e.g., bare `NoneType`) → `ValueError`.
     - **1 non-None arg** (`Optional[T]` / `T | None`):
       - If inner type is `Sequence` (excluding `str`/`bytes`) or `dict`: proto3 forbids `optional repeated` and `optional map` → emit standard `repeated` / `map` (since empty collection is already the proto3 representation, or if `None` is passed at runtime the codec omits populating the field). Wait — let's pin this clearly: for `Optional[list[T]]` / `Optional[dict[K, V]]`, emit `repeated` / `map` without `optional` keyword; on deserialization keep empty `[]` / `{}` (consistent with proto3 wire semantics).
       - For scalar, enum, or message `T`: set `optional=True` (proto3 explicit presence!).
     - **2+ non-None args** (`Union[A, B]` or `A | B | None`):
       - Emit a real `OneofSchema(name=field_name, fields=...)`.
       - Each branch is unwrapped independently (extracting branch-level `ProtoField(n, name=...)` and `ProtoTag(...)`).
       - Reject `Sequence` (other than `str`/`bytes`) or `dict` as a `oneof` branch → `ValueError("Protobuf oneof does not support repeated or map fields")`.
       - Branch field name: explicit `ProtoField.name` if provided, else `f"{field_name}_{camel_to_snake(branch_proto_type_leaf)}"` (where `branch_proto_type_leaf` is the unqualified type name, e.g. `TextMsg` → `text_msg`, `int32` → `int32`, `google.protobuf.Timestamp` → `timestamp`).
       - Reject duplicate branch field names or duplicate protobuf types within the same `oneof` (e.g., `int | Int32` both mapping to `int32` is ambiguous during deserialization) → `ValueError`.
   - **`Sequence` (`list[T]`, `tuple[T, ...]`, `Sequence[T]`)**:
     - Reject bare unparameterized `list` / `Sequence` (no type arg) → `ValueError`.
     - Reject nested `repeated` (`list[list[T]]`) and `list[dict[K, V]]` (illegal in proto3) → `ValueError`.
   - **`dict` (`dict[K, V]`)**:
     - Reject bare unparameterized `dict` → `ValueError`.
     - Validate `key` proto type is in valid protobuf map key set: `{"int32", "int64", "uint32", "uint64", "sint32", "sint64", "fixed32", "fixed64", "sfixed32", "sfixed64", "bool", "string"}` → else `ValueError` (rejecting `float`, `double`, `bytes`, messages, enums).
     - Reject `repeated` or `map` as map value → `ValueError`.
   - **`IntEnum`**:
     - Require at least one member with `member.value == 0` → else `ValueError(f"Proto3 enum '{schema.__name__}' must define a member with value 0")`.
     - Emit the `0`-valued member first in `EnumSchema.values` (preserving declaration order for all remaining members) to satisfy proto3's open-enum invariant.
     - Apply prefixing: `member.name` if already prefixed with `f"{camel_to_snake(schema.__name__).upper()}_"` or equal to prefix, else `f"{prefix}_{member.name}"`.
   - **Scalar / `ProtoTag` mapping**:
     - Copy `PYTHON_TO_PROTOBUF_TYPES` per builder instance (never mutate global dict).
     - Recognize all standard proto3 scalar names (`double`, `float`, `int32`, `int64`, `uint32`, `uint64`, `sint32`, `sint64`, `fixed32`, `fixed64`, `sfixed32`, `sfixed64`, `bool`, `string`, `bytes`).
     - Any non-scalar `ProtoTag` with a `package` (e.g. `ProtoTag("google.protobuf.Timestamp", "google/protobuf/timestamp.proto")`) adds `package` to `FileSchema.dependencies` and marks the field as `kind="message"`.

---

### 5.4 In-Memory Descriptor Compiler (`fast_grpc/descriptor.py`)

Compiles `FileSchema` directly into `descriptor_pb2.FileDescriptorProto` and registers it into an isolated `descriptor_pool.DescriptorPool`.

#### Key Functions
```python
def build_file_descriptor_proto(schema: FileSchema) -> descriptor_pb2.FileDescriptorProto: ...

def seed_file_descriptor(
    pool: descriptor_pool.DescriptorPool,
    file_descriptor: FileDescriptor,
) -> None:
    """Recursively copy file_descriptor and its transitive dependencies into pool (idempotent)."""

def register_file_schema(
    pool: descriptor_pool.DescriptorPool,
    schema: FileSchema,
) -> FileDescriptor:
    """Seed external dependencies (WKTs / Default pool) and register schema into pool."""
```

#### Critical Protobuf Descriptor Invariants (Empirically Verified on `protobuf 6.33.6`)
1. **`oneof_decl` ordering**: Real `OneofSchema` declarations MUST be added to `DescriptorProto.oneof_decl` **before** synthetic proto3-optional oneofs (`name=f"_{field.name}"`).
2. **Proto3 optional fields**: Set `label=LABEL_OPTIONAL`, `proto3_optional=True`, and `oneof_index=<index of synthetic oneof_decl>`.
3. **Map fields**: For each `map<K, V>` field `foo`, generate a nested message `FooEntry` (`snake_to_camel(field.name) + "Entry"`) with `options.map_entry = True`, `key` (`number=1`), `value` (`number=2`), and add field `foo` with `label=LABEL_REPEATED`, `type=TYPE_MESSAGE`, `type_name=f".{package}.{msg.name}.{entry_name}"`.
4. **Reserved ranges**: `reserved_range.add(start=s, end=e + 1)` (exclusive end in `FileDescriptorProto`!).
5. **External dependency seeding**:
   - Built-in map of standard `google/protobuf/*.proto` well-known types (`timestamp`, `duration`, `empty`, `struct`, `any`, `wrappers`, `field_mask`) lazily imported from `google.protobuf.*_pb2`.
   - Fallback lookup via `descriptor_pool.Default().FindFileByName(dep_name)` for any user-imported compiled `*_pb2.py`.
   - If unresolved, raise `ValueError(f"Unknown proto dependency '{dep_name}' ...")`.
   - `seed_file_descriptor` also seeds `Pb2Service`'s `pb2.DESCRIPTOR`, `health_pb2.DESCRIPTOR`, and `reflection_pb2.DESCRIPTOR` (and their transitive deps) into the server's isolated `DescriptorPool` so `grpc_reflection.v1alpha` resolves every symbol on the server!

---

### 5.5 Native Descriptor-Driven Codec (`fast_grpc/codec.py`)

Replaces `ParseDict(schema.model_dump(), ...)` and raw `model_validate(message, from_attributes=True)`.

#### Public Interface
```python
def pydantic_to_message(schema: BaseModel, message_cls: type[Message]) -> Message: ...
def dict_to_message(data: dict[str, Any], message_cls: type[Message]) -> Message: ...
def message_to_pydantic(message: Message, pydantic_model: type[TModel]) -> TModel: ...
```
(Existing `fast_grpc.utils.pydantic_to_message`, `dict_to_message`, `message_to_pydantic` re-export these functions so all existing imports stay working.)

#### Conversion Semantics

**Pydantic / Dict → Protobuf (`_populate_message`)**:
1. Inspect `descriptor = message_cls.DESCRIPTOR`.
2. **Real `oneof` handling**: Identify real oneofs (`not (len(o.fields) == 1 and o.fields[0].proto3_optional)`).
   - If `oneof.name` is present in the source Pydantic model / dict:
     - Value `None` → leave all branches unset.
     - Non-`None` value → match branch descriptor by runtime type (checking `BaseModel` subclass name match first, then `bool` before `int`, `IntEnum` before `int`, `datetime`/`UUID`/`bytes`/`str`/`float`), then populate that branch field!
     - If no branch matches → raise `TypeError` / `ValueError`.
   - Else (flat branch-field style, e.g., hand-written `Pb2Service` proto): treat each branch field as a normal field on the model (only setting the non-`None` one).
3. **Normal / `proto3_optional` / `repeated` / `map` fields**:
   - Missing or `None` value → omit (keeps `HasField(name) == False` for `proto3_optional` and message fields; leaves repeated/map empty).
   - **`TYPE_BYTES`**: assign `bytes` directly (no base64!).
   - **`TYPE_STRING`**: if `isinstance(val, datetime)` → `val.isoformat()`; if `isinstance(val, UUID)` → `str(val)`; else `str(val)`.
   - **`TYPE_ENUM`**: assign `int(val)` (handles both `IntEnum` and `int`).
   - **`google.protobuf.Timestamp` message** (`field.message_type.full_name == "google.protobuf.Timestamp"`): if `isinstance(val, datetime)` → `getattr(msg, field.name).FromDatetime(val)` (handles both naive and timezone-aware datetimes cleanly via protobuf's `FromDatetime`!).
   - **Nested `TYPE_MESSAGE`**: recursively populate sub-message (`getattr(msg, field.name).CopyFrom(sub_msg)` so even an empty nested message explicitly sets `HasField(name) == True`!).
   - **Map (`field.message_type.GetOptions().map_entry`)**:
     - Scalar/enum value: `map_container[converted_k] = converted_v`.
     - Message value: `map_container[converted_k].CopyFrom(converted_sub_msg)`.
   - **Repeated (`LABEL_REPEATED`, non-map)**:
     - Scalar/enum: `getattr(msg, field.name).extend(converted_items)`.
     - Message: for each item, `elem = getattr(msg, field.name).add(); _populate_message(item, elem)`.

**Protobuf → Pydantic (`message_to_pydantic`)**:
1. Extract `data: dict[str, Any] = {}` from `message` using `message.DESCRIPTOR`, guided by `pydantic_model.model_fields`:
2. **Real `oneof` groups**:
   - If `oneof.name in pydantic_model.model_fields`:
     - `active = message.WhichOneof(oneof.name)`.
     - If `active is None`: set `data[oneof.name] = None` (if field has no default or allows `None`; omitting lets Pydantic default apply when a non-None default exists, wait — if the field annotation accepts `None` or has default `None`, setting `data[oneof.name] = None` works for both `A | B | None` without default and `A | B | None = None`!).
     - Else: convert the active branch field value and set `data[oneof.name] = converted_value`.
   - Else (flat branch-field style): populate only the active branch field (and `None` for inactive branches that exist in `model_fields` and accept `None`).
3. **Normal / `proto3_optional` / `repeated` / `map` fields**:
   - **Map**: `{k: _decode_field_value(v, val_field) for k, v in getattr(message, field.name).items()}`.
   - **Repeated**: `[_decode_field_value(item, field) for item in getattr(message, field.name)]`.
   - **`proto3_optional` scalar/enum OR `TYPE_MESSAGE` (has presence)**:
     - If `not message.HasField(field.name)`:
       - If field exists in `pydantic_model.model_fields` and allows `None` (or has a Pydantic default), set `data[field.name] = None` (when `None` is allowed and no non-None default is intended) or omit if non-Optional with default — concretely: if `not message.HasField(field.name)`:
         - For `proto3_optional` fields: pass `None` when `field.name` accepts `None` (otherwise omit so Pydantic default applies).
         - For non-optional `TYPE_MESSAGE` fields: if `field.name` accepts `None`, pass `None`; else convert the empty message so required nested models receive their empty defaults or fail validation predictably.
     - Else (`HasField` is `True`):
       - For `google.protobuf.Timestamp`: `getattr(message, field.name).ToDatetime()`.
       - For nested `TYPE_MESSAGE`: recursively decode to nested dict (or nested Pydantic model via target field annotation).
       - For scalar/enum: read value directly (including `""`, `0`, `False` when explicitly set!).
   - **Plain proto3 scalar/enum (no presence)**: read `getattr(message, field.name)` directly (`bytes`, `str`, `int`, `float`, `bool`).
4. Validate and return `pydantic_model.model_validate(data)`.

---

### 5.6 Runtime Service Binding & Server Reflection Coordination (`service.py`, `app.py`, `server.py`)

#### `BoundService` Update (`fast_grpc/service.py`)
```python
@dataclass(frozen=True)
class BoundService:
    service: BaseService
    pb_full_name: str
    servicer_class: type | None         # None for generic-handler in-memory Service; class for Pb2Service
    servicer_instance: Any              # GenericRpcHandler for in-memory Service; servicer for Pb2Service
    descriptor_pool: descriptor_pool.DescriptorPool | None = None
    service_descriptor: ServiceDescriptor | None = None
```

#### In-Memory Generic Handler Mounting (`fast_grpc/service.py`)
Add `bind_service_with_descriptor(service, server, service_descriptor, descriptor_pool, middlewares, server_streaming_middlewares, default_timeout) -> BoundService`:
- For each `method` in `service.methods.values()`:
  - Look up `method_descriptor = service_descriptor.methods_by_name[method.name]`.
  - Resolve `input_cls = GetMessageClass(method_descriptor.input_type)` and `output_cls = GetMessageClass(method_descriptor.output_type)`.
  - Resolve `effective_timeout` (`method > service > default_timeout`, non-mutating).
  - Wrap `method.__call__` with middleware chain (exact same order as Stage 1) and construct the async handler function creating `ServiceContext(context, method, method_descriptor, timeout=effective_timeout)`.
  - Wrap in the matching gRPC handler factory:
    - `UNARY_UNARY` → `grpc.unary_unary_rpc_method_handler(fn, request_deserializer=input_cls.FromString, response_serializer=output_cls.SerializeToString)`
    - `UNARY_STREAM` → `grpc.unary_stream_rpc_method_handler(...)`
    - `STREAM_UNARY` → `grpc.stream_unary_rpc_method_handler(...)`
    - `STREAM_STREAM` → `grpc.stream_stream_rpc_method_handler(...)`
- Build `generic_handler = grpc.method_handlers_generic_handler(service_descriptor.full_name, rpc_method_handlers)` and register via `server.add_generic_rpc_handlers((generic_handler,))`.
- Return `BoundService(service=service, pb_full_name=service_descriptor.full_name, servicer_class=None, servicer_instance=generic_handler, descriptor_pool=descriptor_pool, service_descriptor=service_descriptor)`.

#### `Service.bind_to_server()` (Standalone Convenience) & `FastGRPC.add_to_server()`
- **`Service.bind_to_server(...)`** (when someone binds a standalone `Service` directly without `FastGRPC`): builds a single-service `FileSchema`, registers it into a fresh `DescriptorPool`, and mounts via `bind_service_with_descriptor(...)` — zero disk/protoc needed even standalone!
- **`FastGRPC.add_to_server(server) -> list[BoundService]`**:
  1. Creates ONE fresh isolated `pool = descriptor_pool.DescriptorPool()`.
  2. Groups all non-empty `Service` instances by `Path(service.proto)` (preserving order).
  3. For each group: builds ONE `FileSchema` via `SchemaBuilder`, registers it into `pool` via `register_file_schema(pool, file_schema)`, and mounts each `Service` in that group via `bind_service_with_descriptor(...)`.
  4. For each non-empty `Pb2Service`: binds via `pb2_service.bind_to_server(...)`, seeds its `pb2.DESCRIPTOR` into `pool` via `seed_file_descriptor(pool, pb2.DESCRIPTOR)`, and attaches `pool` onto the returned `BoundService`.
  5. Returns `list[BoundService]`.
- **`FastGRPC.enable_server_reflection(server, bound_services=None, extra_service_names=(), pool=None)`**:
  - Resolves `pool`: uses explicit `pool`, else extracts the first non-`None` `descriptor_pool` from `bound_services`, else `descriptor_pool.Default()`.
  - If `pool` is not `descriptor_pool.Default()`, seeds `reflection_pb2.DESCRIPTOR` (and `health_pb2.DESCRIPTOR` if `HealthManager.SERVICE_NAME` is in `extra_service_names`) into `pool`.
  - Calls `reflection.enable_server_reflection(deduped_service_names, server, pool=pool)`.
- **`ServerRunner.start()`** (`fast_grpc/server.py`):
  - Passes the `DescriptorPool` from `self.bound_services` to `enable_server_reflection(...)` (no changes needed to `HealthManager`!).

---

### 5.7 Build-Time Export, Fixed `protoc_compile`, and CLI (`app.py`, `proto.py`, `utils.py`, `cli.py`)

#### `ProtoBuilder` & `.proto` Text Rendering (`fast_grpc/proto.py`)
- `render_proto_file(file_schema: FileSchema) -> str` renders directly from `FileSchema` (clean Jinja2 template or deterministic builder):
  - `syntax = "proto3";`
  - `package <pkg>;`
  - Sorted `import "<dep>";`
  - `enum` blocks
  - `message` blocks with `reserved` numbers/ranges/names, `optional <type> <name> = <n>;`, `repeated`, `map<K, V>`, and `oneof <name> { ... }` blocks
  - `service` blocks with `stream` prefixes when `client_streaming`/`server_streaming` is `True`.
- `ProtoBuilder` delegates schema construction to `SchemaBuilder` and rendering to `render_proto_file` (preserving backward-friendly `ProtoBuilder(package, type_mapping=..., strict_field_numbers=...).add_service(svc).get_proto()` API for callers and tests).
- `ClientBuilder` and `proto_to_python_client` remain functional in `fast_grpc/proto.py` (Stage 4 will replace them).

#### `FastGRPC` Build-Time Methods (`fast_grpc/app.py`)
- `build_schemas(self, *, strict_field_numbers: bool | None = None) -> list[FileSchema]`: groups non-empty `Service`s by `Path(service.proto)` and builds `FileSchema`s (without touching disk).
- `export_proto(self, output_dir: str | Path = ".", *, strict_field_numbers: bool | None = None) -> list[Path]`: writes `<output_dir>/<service.proto>` (preserving relative subpaths under `output_dir`; if `service.proto` is an absolute path, writes to that exact path when `output_dir == "."` or raises `ValueError` if an explicit different `output_dir` is given), creates parent dirs, and returns the list of written `.proto` paths.
- `compile_proto(self, output_dir: str | Path = ".", *, python_out: str | Path | None = None, grpc_python_out: str | Path | None = None, proto_paths: Sequence[str | Path] = (), generate_mypy: bool = False, strict_field_numbers: bool | None = None) -> list[Path]`:
  - Default resolution (our call): `resolved_python_out = Path(python_out) if python_out is not None else Path(output_dir)`, and `resolved_grpc_python_out = Path(grpc_python_out) if grpc_python_out is not None else resolved_python_out` (so `app.compile_proto(tmp_path)` keeps all generated files self-contained inside `tmp_path` and never pollutes CWD).
  - Exports `.proto` files via `export_proto(output_dir)`, creates `resolved_python_out` / `resolved_grpc_python_out` directories if needed, and runs `protoc_compile(proto_path, python_out=resolved_python_out, grpc_python_out=resolved_grpc_python_out, proto_paths=(output_dir, *proto_paths), generate_mypy=generate_mypy)` for each exported `.proto`.
  - Return value (our call): returns the list of compiled stub `Path`s generated (`<python_out>/<rel_dir>/<stem>_pb2.py`, `<grpc_python_out>/<rel_dir>/<stem>_pb2_grpc.py`, plus `<python_out>/<rel_dir>/<stem>_pb2.pyi` when `generate_mypy=True`), cleanly distinguishing `export_proto()` (returns `.proto` paths) from `compile_proto()` (returns compiled stub paths).

#### Fixed `protoc_compile()` (`fast_grpc/utils.py`)
```python
def protoc_compile(
    proto: Path,
    python_out: str | Path = ".",
    grpc_python_out: str | Path = ".",
    proto_paths: Optional[Sequence[str | Path]] = None,
    generate_mypy: bool = False,
) -> None:
```
- Checks `importlib.util.find_spec("grpc_tools") is not None`; if missing, raises `ImportError("Compiling proto files requires grpcio-tools. Install it with: pip install 'python-fast-grpc[tools]'")`.
- If `proto.is_file()`: compiles **only `[str(proto)]`** (NEVER compiles unrelated sibling `.proto` files!).
- If `proto.is_dir()`: compiles sorted `*.proto` files in `proto`.
- Automatically determines `-I` include paths: user-supplied `proto_paths` first (so an explicit export root like `-I<output_dir>` takes precedence for nested relative paths like `sub/greeter.proto`), then `str(proto.parent)` (or `str(proto)` for dir), plus `"."` when `proto` is relative (all deduplicated preserving order). Works cleanly with both relative paths and absolute `tmp_path` paths!
- Uses `subprocess.run(..., capture_output=True, text=True)` and includes `stderr` in `RuntimeError` message on failure.

#### CLI (`fast_grpc/cli.py`)
- Entrypoint: `fast-grpc = "fast_grpc.cli:main"` (stdlib `argparse`, zero new deps).
- Target loader: `load_app_target(target: str) -> FastGRPC` parses `"module.path:attr"` (adds `os.getcwd()` to `sys.path` if not present, resolves nested attributes like `pkg.mod:container.app`, validates result is a `FastGRPC` instance).
- Commands:
  - `fast-grpc proto export <target> [-o/--out DIR] [--strict-numbers]` — prints each exported `.proto` path (one per line) to stdout.
  - `fast-grpc proto compile <target> [-o/--out DIR] [--python-out DIR] [--grpc-python-out DIR] [--mypy] [-I/--proto-path DIR ...] [--strict-numbers]` — `--python-out` defaults to `--out` (`DIR`), `--grpc-python-out` defaults to `--python-out`; prints each compiled stub path returned by `compile_proto()` (one per line) to stdout.
- Returns exit code `0` on success, `1` with actionable error message on stderr on failure.

---

## 6. Testing Strategy

### 6.1 Unit Tests
- **`tests/test_schema.py`** (New):
  - Explicit `ProtoField(n)` (both outer `Annotated[T | None, ProtoField(n)]` and inner `Annotated[T, ProtoField(n)] | None`, plus stacked with `Uint64` / `Timestamp`).
  - Field numbering rules: all unnumbered auto-assign (skipping reserved & `19000..19999`), all numbered, mixed numbered/unnumbered → `ValueError`, duplicate numbers → `ValueError`, number in reserved range → `ValueError`, `strict_field_numbers=True` rejects unnumbered models.
  - `__proto_reserved__` validation (single int, inclusive range tuple, field name, invalid range/type).
  - Recursive/self-referential models (`Node` with `children: list["Node"]` and `parent: Optional["Node"]`).
  - Python 3.10+ `X | None` and `Optional[T]` → `optional=True`; `Union[A, B]` and `A | B | None` → `OneofSchema` with branch numbers; illegal `repeated`/`map` inside `oneof`, duplicate protobuf types in `oneof`, outer `ProtoField` on multi-type `Union` → `ValueError`.
  - Cross-module duplicate class name collision → `ValueError`.
  - Generic `generate_type_name` for `list[User]`, `dict[str, User]`, `Response[list[User]]`.
  - Invalid map keys (`dict[float, str]`, `dict[bytes, str]`) and nested `list[list[int]]` → `ValueError`.
  - Proto3 enum missing `0` → `ValueError`; enum with `0` declared second reordered with `0` first.
- **`tests/test_descriptor.py`** (New):
  - In-memory `FileDescriptorProto` compilation for scalars, `proto3_optional`, real `oneof` + synthetic `optional` coexistence, `map`, `repeated`, recursive messages, `reserved` exclusive-end range conversion, enums, and `google.protobuf.Timestamp` WKT seeding.
  - Isolated `DescriptorPool` allows two apps in the same process to register different schemas under the exact same `"greeter.proto"` filename without collision.
- **`tests/test_codec.py`** (New):
  - Lossless round-trip (`pydantic_to_message` ↔ `message_to_pydantic`) for: `datetime` (ISO string AND `google.protobuf.Timestamp`), `UUID`, raw `bytes` (including 4-byte ASCII `b"abcd"` and arbitrary binary `b"\x00\xff\xfe"`), `IntEnum`, `bool` vs `int` in `oneof`, `Optional` scalar distinguishing `None` vs `""`/`0`/`False`, `Optional` nested message distinguishing `None` vs empty `Child()`, `Union` (`oneof`) active branch & `None`, flat-field `oneof` on `Pb2Service`, `repeated`, `map<string, scalar>` and `map<string, Message>`, and recursive trees.
- **`tests/test_cli.py`** (New):
  - `fast-grpc proto export` and `fast-grpc proto compile` via `main([...])` (with `--out`, `--strict-numbers`, `--mypy`), error exit codes on bad target / strict-number violation / missing `grpcio-tools`.
  - Fixed `protoc_compile`: single-file compilation ignores broken sibling `.proto` files; works with absolute paths in `tmp_path`.

### 6.2 Real Wire-Compatibility E2E Tests (`tests/test_e2e.py`)
1. **Zero-disk read-only directory test**: `chmod 0555` on a temp working directory, start a `FastGRPC` server with `ServerRunner`, invoke RPCs over real `grpc.aio` channel → succeeds with zero files created on disk!
2. **Official `protoc`-client ↔ Pure-In-Memory-Server wire compatibility test**:
   - Start a pure in-memory `FastGRPC` server (serving models with explicit `ProtoField` numbers, `__proto_reserved__`, `datetime`, `Timestamp`, `UUID`, raw `bytes`, `IntEnum`, `Optional` scalar & nested message, `oneof` union, `list`, `dict`, and recursive tree).
   - Independently call `app.compile_proto(tmp_path)` to generate official `*_pb2.py` / `*_pb2_grpc.py` via `protoc`.
   - Call the pure in-memory server using the official `protoc`-generated `Stub` across all fields and verify exact wire-level fidelity!
3. **Same-process multi-app isolation + Reflection + Health + `Pb2Service` coexistence**:
   - Two `FastGRPC` apps both using `proto="same.proto"` with completely different services/messages run concurrently on two ephemeral ports without `DescriptorPool` collision.
   - Server with BOTH an in-memory `Service`, a precompiled `Pb2Service`, and `HealthManager` serves real `grpc_reflection.v1alpha` `list_services` and `file_containing_symbol` queries for all three!
4. **Update existing Stage 1 E2E tests in `tests/test_e2e.py`**: Verify all Stage 1 guarantees (4 RPC modes, metadata, timeouts, health, drain, TLS/mTLS, lifespan, port collision) continue passing against the pure in-memory runtime.

---

## 7. What's Left to the Builder

- Choice between Jinja2 template vs structured string builder in `render_proto_file(file_schema)`.
- Exact internal helper organization inside `schema.py`, `descriptor.py`, `codec.py`, and `cli.py`.
- Exact wording of validation error messages (as long as the exception types and key identifiers match).
- Commit granularity across tasks.
