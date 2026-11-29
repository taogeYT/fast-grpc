# Stage 2: Build/Runtime Decoupling & Schema Evolution Engine Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate runtime `.proto` disk writes and `protoc` subprocesses by introducing a unified Schema IR (`schema.py`), in-memory `FileDescriptorProto` compilation (`descriptor.py`), a native descriptor-driven Protobuf ↔ Pydantic codec (`codec.py`), and a build-time CLI (`cli.py`) with full schema evolution (`ProtoField`, `__proto_reserved__`, `Optional`, `oneof`, recursion).

**Architecture:** One unified Schema IR (`FileSchema`) built from Pydantic models and `Service` definitions feeds two backends: (1) an in-memory `FileDescriptorProto` → per-binding isolated `DescriptorPool` → `grpc.method_handlers_generic_handler` runtime backend (zero disk writes, zero `protoc`, full `grpc_reflection.v1alpha` compatibility with `Pb2Service` & `HealthManager`), and (2) a `.proto` renderer + fixed single-file `protoc_compile` exposed via `FastGRPC.export_proto()`/`compile_proto()` and `fast-grpc proto export|compile`. A descriptor-driven `codec.py` replaces `model_dump()` + `ParseDict()` for both `Service` and `Pb2Service`.

**Tech Stack:** Python `>=3.10`, `protobuf >=4.21.1`, `grpcio >=1.60.0`, `grpcio-health-checking >=1.60.0`, `grpcio-reflection >=1.60.0`, optional `grpcio-tools >=1.60.0` (`[tools]` extra), Pydantic v2, stdlib `argparse`, `pytest`/`pytest-asyncio`, `ruff`, `mypy`.

**Spec:** `docs/superpowers/specs/2026-11-29-stage2-schema-and-runtime-decoupling-design.md`

## Global Constraints

- Zero files written to disk and zero `protoc` subprocesses during `FastGRPC.add_to_server()`, `ServerRunner.start()`, or `app.run()`.
- `grpcio-tools` is an optional extra (`[tool.poetry.extras]` `tools = ["grpcio-tools"]`, kept in dev deps); calling `protoc_compile` or `fast-grpc proto compile` without it raises `ImportError` with installation instructions.
- CLI entrypoint `fast-grpc = "fast_grpc.cli:main"` uses stdlib `argparse` only (no new runtime dependencies).
- Both in-memory `FileDescriptorProto` and rendered `.proto` text MUST be produced from the exact same `FileSchema` IR.
- Real `oneof_decl` entries MUST precede synthetic `proto3_optional` `oneof_decl` entries in `DescriptorProto`; `reserved_range.end` is exclusive in `FileDescriptorProto` and inclusive in `.proto` text.
- `FastGRPC.__init__` removes `auto_gen_proto`, `compile_proto`, `generate_mypy`, and `FastGRPC.setup()`; adds `strict_field_numbers: bool = False`.
- Stay strictly within Stage 2 scope: do NOT alter `ServerErrorMiddleware` exception mapping, `logzero`, or `ClientBuilder` internals (beyond renaming its internal field struct to `ClientProtoField` to avoid colliding with public `fast_grpc.types.ProtoField`).

## Review Focus

1. **Timezone-aware vs naive `datetime` round-trip on `google.protobuf.Timestamp` and ISO `string` fields** — Both `Timestamp` (`FromDatetime`/`ToDatetime`) and ISO `string` `datetime` fields must round-trip cleanly across scalars, nested models, lists, and maps without `ParseError`. (Pinned in Task 4)
2. **`bool` vs `int` and `IntEnum` vs `int` branch matching inside `oneof`** — Because `bool` and `IntEnum` subclass `int` in Python, `codec.py` must check `bool` and `IntEnum` before `int` so `True` or enum values are never silently routed into an `int32` branch. (Pinned in Task 4)
3. **Explicit empty nested message (`Child()`) vs `None` on `Optional[Child]`** — Assigning `Child()` must set `HasField("child") == True` via `CopyFrom`, while `None` keeps `HasField("child") == False`, so deserialization faithfully distinguishes `None` from `Child()`. (Pinned in Task 4)
4. **Nested relative `service.proto="sub/greeter.proto"` with `export_proto`/`compile_proto` and absolute path guard** — `compile_proto(tmp_path)` must preserve `sub/` under `tmp_path`, pass `-I<tmp_path>` ahead of `-I<tmp_path>/sub` so stubs land at `tmp_path/sub/*_pb2*.py` without touching CWD, and reject an absolute `service.proto` when a non-`"."` `output_dir` is given. (Pinned in Task 6)
5. **`grpc_reflection.v1alpha` `file_containing_symbol` across mixed server (in-memory `Service` with `Timestamp` WKT + precompiled `Pb2Service` + `HealthManager`)** — The isolated `DescriptorPool` must seed transitive WKT deps, `Pb2Service` deps, `health_pb2.DESCRIPTOR`, and `reflection_pb2.DESCRIPTOR` so symbol queries resolve for all three. (Pinned in Task 8)

---

## File Structure

| File | Action | Responsibility |
|---|---|---|
| `pyproject.toml` | Modify | Move `grpcio-tools` to optional `[tools]` extra + dev group; add `fast-grpc = "fast_grpc.cli:main"` script |
| `fast_grpc/types.py` | Modify | Add `ProtoField(number, *, name=None)`, `Sint32`, `Sint64`, `Float`, `Timestamp` |
| `fast_grpc/schema.py` | Create | Frozen Schema IR dataclasses, fixed `generate_type_name`, `SchemaBuilder` (numbering, `__proto_reserved__`, strict mode, recursion, `Optional`, `oneof`, collision checks, map/enum validation) |
| `fast_grpc/descriptor.py` | Create | `build_file_descriptor_proto`, `seed_file_descriptor`, `register_file_schema` (isolated `DescriptorPool` + WKT/Default seeding) |
| `fast_grpc/codec.py` | Create | Native `FieldDescriptor`-driven `pydantic_to_message`, `dict_to_message`, `message_to_pydantic` |
| `fast_grpc/proto.py` | Modify | `render_proto_file(FileSchema)`, `ProtoBuilder` delegating to `SchemaBuilder`, rename `ClientBuilder`'s internal field model to `ClientProtoField` |
| `fast_grpc/utils.py` | Modify | Re-export `codec` functions; fix `protoc_compile` (optional `grpc_tools` check, single-file compile, ordered `-I` paths, stderr capture) |
| `fast_grpc/service.py` | Modify | Extend `BoundService` with `descriptor_pool` & `service_descriptor`; add `bind_service_with_descriptor` using `grpc.method_handlers_generic_handler`; make `Service.bind_to_server` purely in-memory |
| `fast_grpc/app.py` | Modify | Remove runtime `setup()`/`auto_gen_proto`/`compile_proto`/`generate_mypy`; add `strict_field_numbers`, `build_schemas`, `export_proto`, `compile_proto`; in-memory `add_to_server` with shared isolated `DescriptorPool`; `enable_server_reflection(..., pool=...)` |
| `fast_grpc/server.py` | Modify | Pass isolated `DescriptorPool` from `bound_services` into `enable_server_reflection` |
| `fast_grpc/cli.py` | Create | Stdlib `argparse` CLI: `load_app_target`, `fast-grpc proto export`, `fast-grpc proto compile` |
| `fast_grpc/__init__.py` | Modify | Export `ProtoField`, `Sint32`, `Sint64`, `Float`, `Timestamp` |
| `tests/test_schema.py`, `tests/test_descriptor.py`, `tests/test_codec.py`, `tests/test_cli.py` | Create | Unit test suites for Schema IR, Descriptor compiler, Codec, and CLI |
| `tests/test_types.py`, `tests/test_proto.py`, `tests/test_utils.py`, `tests/test_service.py`, `tests/test_app.py`, `tests/test_server.py`, `tests/test_e2e.py`, `tests/test_production_features.py`, `tests/test_compatibility.py` | Modify | Update tests for Stage 2 APIs & add wire-compatibility + read-only CWD + multi-app isolation E2E tests |

---

### Task 1: Type System Extensions (`fast_grpc/types.py`) & Packaging (`pyproject.toml`)

**Files:**
- Modify: `fast_grpc/types.py:1-38`
- Modify: `pyproject.toml:10-40`
- Modify: `tests/test_types.py`

**Interfaces:**
- Consumes: existing `ProtoTag`, `PYTHON_TO_PROTOBUF_TYPES` in `fast_grpc/types.py`
- Produces:
  ```python
  class ProtoField:
      __slots__ = ("number", "name")
      number: int
      name: str | None
      def __init__(self, number: int, *, name: str | None = None) -> None: ...

  Sint32 = Annotated[int, Field(ge=-(2**31), lt=2**31), ProtoTag(name="sint32")]
  Sint64 = Annotated[int, Field(ge=-(2**63), lt=2**63), ProtoTag(name="sint64")]
  Float = Annotated[float, ProtoTag(name="float")]
  Timestamp = Annotated[datetime, ProtoTag(name="google.protobuf.Timestamp", package="google/protobuf/timestamp.proto")]
  ```
  Plus `pyproject.toml` `[tool.poetry.extras]` `tools = ["grpcio-tools"]` and `[tool.poetry.scripts]` `fast-grpc = "fast_grpc.cli:main"`.

- [ ] **Step 1: Write failing tests in `tests/test_types.py`**

```python
class TestProtoFieldAnnotation:
    def test_valid_number_and_name(self):
        pf = ProtoField(1)
        assert pf.number == 1 and pf.name is None
        pf2 = ProtoField(42, name="text_payload")
        assert pf2.number == 42 and pf2.name == "text_payload"

    @pytest.mark.parametrize("bad", [0, -1, True, False, 19000, 19500, 19999, 536_870_912])
    def test_invalid_numbers_raise(self, bad):
        with pytest.raises(ValueError):
            ProtoField(bad)

    @pytest.mark.parametrize("bad_name", ["", "123abc", "bad-name", "a b"])
    def test_invalid_names_raise(self, bad_name):
        with pytest.raises(ValueError):
            ProtoField(1, name=bad_name)


def test_new_type_aliases():
    for alias, expected_name, expected_pkg in (
        (Sint32, "sint32", ""),
        (Sint64, "sint64", ""),
        (Float, "float", ""),
        (Timestamp, "google.protobuf.Timestamp", "google/protobuf/timestamp.proto"),
    ):
        tags = [a for a in get_args(alias)[1:] if isinstance(a, ProtoTag)]
        assert len(tags) == 1
        assert tags[0].name == expected_name
        assert tags[0].package == expected_pkg
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_types.py -v`
Expected: FAIL (`ImportError` for `ProtoField`, `Sint32`, `Sint64`, `Float`, `Timestamp`)

- [ ] **Step 3: Update `fast_grpc/types.py` and `pyproject.toml`**

1. In `fast_grpc/types.py`: implement `ProtoField` (with `__slots__`, `__repr__`, `__eq__`, `__hash__`, validating `isinstance(number, int) and not isinstance(number, bool)`, `1 <= number <= 536_870_911`, not `19_000 <= number <= 19_999`, and `re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)` when `name is not None`), and add `Sint32`, `Sint64`, `Float`, `Timestamp`.
2. In `pyproject.toml`: mark `grpcio-tools = {version = ">=1.60.0", optional = true}` under `[tool.poetry.dependencies]`, add `[tool.poetry.extras]` `tools = ["grpcio-tools"]`, add `grpcio-tools = ">=1.60.0"` under `[tool.poetry.group.dev.dependencies]`, and add `[tool.poetry.scripts]` `fast-grpc = "fast_grpc.cli:main"`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_types.py -v && poetry run mypy fast_grpc/types.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/types.py pyproject.toml tests/test_types.py
git commit -m "feat(types): add ProtoField, Timestamp, Sint32/64, Float aliases and configure tools extra + CLI script"
```

---

### Task 2: Unified Schema IR & `SchemaBuilder` (`fast_grpc/schema.py`)

**Files:**
- Create: `fast_grpc/schema.py`
- Create: `tests/test_schema.py`

**Interfaces:**
- Consumes: `ProtoField`, `ProtoTag`, `PYTHON_TO_PROTOBUF_TYPES`, `Empty` (Task 1); `MethodMode`, `Service` (`fast_grpc/service.py`); `camel_to_snake` (`fast_grpc/utils.py`)
- Produces:
  ```python
  @dataclass(frozen=True)
  class EnumValueSchema:
      name: str
      number: int

  @dataclass(frozen=True)
  class EnumSchema:
      name: str
      values: tuple[EnumValueSchema, ...]

  @dataclass(frozen=True)
  class FieldSchema:
      name: str
      number: int
      proto_type: str
      kind: Literal["scalar", "message", "enum", "repeated", "map"]
      optional: bool = False
      map_key_type: str | None = None
      map_value_kind: Literal["scalar", "message", "enum"] | None = None
      map_value_type: str | None = None
      element_kind: Literal["scalar", "message", "enum"] | None = None
      package: str = ""
      oneof_name: str | None = None

  @dataclass(frozen=True)
  class OneofSchema:
      name: str
      fields: tuple[FieldSchema, ...]

  @dataclass(frozen=True)
  class MessageSchema:
      name: str
      fields: tuple[FieldSchema, ...]
      oneofs: tuple[OneofSchema, ...] = ()
      reserved_numbers: tuple[int | tuple[int, int], ...] = ()
      reserved_names: tuple[str, ...] = ()

  @dataclass(frozen=True)
  class MethodSchema:
      name: str
      input_type: str
      output_type: str
      client_streaming: bool = False
      server_streaming: bool = False

  @dataclass(frozen=True)
  class ServiceSchema:
      name: str
      methods: tuple[MethodSchema, ...]

  @dataclass(frozen=True)
  class FileSchema:
      name: str
      package: str
      dependencies: tuple[str, ...]
      enums: dict[str, EnumSchema]
      messages: dict[str, MessageSchema]
      services: tuple[ServiceSchema, ...]

  def generate_type_name(type_: Any) -> str: ...

  class SchemaBuilder:
      def __init__(
          self,
          package: str,
          *,
          file_name: str | None = None,
          type_mapping: dict[type, ProtoTag] | None = None,
          strict_field_numbers: bool = False,
      ) -> None: ...
      def add_service(self, service: Service) -> "SchemaBuilder": ...
      def convert_message(self, schema: type[BaseModel]) -> MessageSchema: ...
      def convert_enum(self, schema: type[IntEnum]) -> EnumSchema: ...
      def build(self) -> FileSchema: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_schema.py`**

Pin every schema rule from Spec Section 5.3:
```python
def test_generate_type_name_handles_generics():
    T = TypeVar("T")
    class User(BaseModel):
        name: str
    class Resp(BaseModel, Generic[T]):
        data: T
    assert generate_type_name(list[User]) == "UserList"
    assert generate_type_name(dict[str, User]) == "StrUserDict"
    assert generate_type_name(Resp[list[User]]) == "UserListResp"


def test_explicit_field_numbers_reserved_and_stacked_annotations():
    class TextMsg(BaseModel):
        text: Annotated[str, ProtoField(1)]
    class ImgMsg(BaseModel):
        url: Annotated[str, ProtoField(1)]
    class User(BaseModel):
        __proto_reserved__ = (2, (5, 7), "legacy")
        id: Annotated[Uint64, ProtoField(1)]
        email: Annotated[str | None, ProtoField(3)] = None
        bio: Annotated[str, ProtoField(4)] | None = None
        created_at: Annotated[Timestamp, ProtoField(8)]
        payload: Annotated[TextMsg, ProtoField(9)] | Annotated[ImgMsg, ProtoField(10, name="img")]

    builder = SchemaBuilder("users", strict_field_numbers=True)
    msg = builder.convert_message(User)
    by_name = {f.name: f for f in msg.fields}
    assert by_name["id"].number == 1 and by_name["id"].proto_type == "uint64"
    assert by_name["email"].number == 3 and by_name["email"].optional is True
    assert by_name["bio"].number == 4 and by_name["bio"].optional is True
    assert by_name["created_at"].number == 8 and by_name["created_at"].proto_type == "google.protobuf.Timestamp"
    assert len(msg.oneofs) == 1
    assert [(f.name, f.number, f.proto_type) for f in msg.oneofs[0].fields] == [
        ("payload_text_msg", 9, "TextMsg"),
        ("img", 10, "ImgMsg"),
    ]
    assert msg.reserved_numbers == (2, (5, 7))
    assert msg.reserved_names == ("legacy",)
    assert "google/protobuf/timestamp.proto" in builder.build().dependencies


def test_numbering_validation_errors():
    class Mixed(BaseModel):
        a: Annotated[str, ProtoField(1)]
        b: str
    with pytest.raises(ValueError, match="mixes"):
        SchemaBuilder("p").convert_message(Mixed)

    class Unnumbered(BaseModel):
        a: str
    with pytest.raises(ValueError, match="strict_field_numbers"):
        SchemaBuilder("p", strict_field_numbers=True).convert_message(Unnumbered)

    class Dup(BaseModel):
        a: Annotated[str, ProtoField(1)]
        b: Annotated[int, ProtoField(1)]
    with pytest.raises(ValueError, match="Duplicate field number"):
        SchemaBuilder("p").convert_message(Dup)

    class HitsReserved(BaseModel):
        __proto_reserved__ = ((2, 4), "old")
        a: Annotated[str, ProtoField(3)]
    with pytest.raises(ValueError, match="reserved"):
        SchemaBuilder("p").convert_message(HitsReserved)

    class HitsReservedName(BaseModel):
        __proto_reserved__ = ("old",)
        old: Annotated[str, ProtoField(1)]
    with pytest.raises(ValueError, match="reserved"):
        SchemaBuilder("p").convert_message(HitsReservedName)

    class OuterOneofNumber(BaseModel):
        x: Annotated[int | str, ProtoField(1)]
    with pytest.raises(ValueError, match="oneof|Union"):
        SchemaBuilder("p").convert_message(OuterOneofNumber)


def test_unnumbered_auto_assignment_skips_reserved():
    class Auto(BaseModel):
        __proto_reserved__ = (1, (3, 4))
        a: str
        b: int
    msg = SchemaBuilder("p").convert_message(Auto)
    assert [f.number for f in msg.fields] == [2, 5]


def test_recursive_self_referential_model():
    class Node(BaseModel):
        value: str
        children: list["Node"] = []
        parent: "Node | None" = None
    Node.model_rebuild()
    file_schema = SchemaBuilder("tree")
    msg = file_schema.convert_message(Node)
    by_name = {f.name: f for f in msg.fields}
    assert by_name["children"].kind == "repeated" and by_name["children"].proto_type == "Node"
    assert by_name["parent"].kind == "message" and by_name["parent"].optional is True


def test_cross_module_duplicate_name_collision():
    M1 = type("Shared", (BaseModel,), {"__annotations__": {"x": str}})
    M2 = type("Shared", (BaseModel,), {"__annotations__": {"y": int}})
    builder = SchemaBuilder("p")
    builder.convert_message(M1)
    with pytest.raises(ValueError, match="Duplicate protobuf type name"):
        builder.convert_message(M2)


def test_union_optional_map_repeated_and_enum_validations():
    class BadMapKey(BaseModel):
        m: dict[float, str]
    with pytest.raises(ValueError, match="map key"):
        SchemaBuilder("p").convert_message(BadMapKey)

    class NestedList(BaseModel):
        xs: list[list[int]]
    with pytest.raises(ValueError, match="repeated"):
        SchemaBuilder("p").convert_message(NestedList)

    class RepeatedInOneof(BaseModel):
        x: list[str] | int
    with pytest.raises(ValueError, match="oneof"):
        SchemaBuilder("p").convert_message(RepeatedInOneof)

    class DupProtoTypeOneof(BaseModel):
        x: int | Int32
    with pytest.raises(ValueError, match="Duplicate"):
        SchemaBuilder("p").convert_message(DupProtoTypeOneof)

    class OptContainers(BaseModel):
        tags: list[str] | None = None
        meta: dict[str, int] | None = None
    msg = SchemaBuilder("p").convert_message(OptContainers)
    assert all(not f.optional for f in msg.fields)

    class NoZero(IntEnum):
        ONE = 1
    with pytest.raises(ValueError, match="0"):
        SchemaBuilder("p").convert_enum(NoZero)

    class ZeroSecond(IntEnum):
        ACTIVE = 1
        UNKNOWN = 0
        DISABLED = 2
    enum_schema = SchemaBuilder("p").convert_enum(ZeroSecond)
    assert [(v.name, v.number) for v in enum_schema.values] == [
        ("ZERO_SECOND_UNKNOWN", 0),
        ("ZERO_SECOND_ACTIVE", 1),
        ("ZERO_SECOND_DISABLED", 2),
    ]
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_schema.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.schema'`)

- [ ] **Step 3: Implement `fast_grpc/schema.py`**

Implement all IR dataclasses, fixed `generate_type_name` (check `get_origin(type_)` BEFORE `isinstance(type_, type)`), and `SchemaBuilder` per Spec Section 5.3:
- Copy `PYTHON_TO_PROTOBUF_TYPES` into `self._type_mapping`.
- Unwrap both outer `field_info.metadata` and inner `typing.Annotated[...]` (extracting `ProtoField` and `ProtoTag`), and handle both `typing.Union` and `types.UnionType`.
- Register `self._name_to_python_type[name] = schema` and placeholder entry BEFORE recursing into `schema.model_fields` to break recursion cycles cleanly and detect cross-module name collisions.
- Validate `__proto_reserved__`, numbering consistency (no mixing, `strict_field_numbers`, reserved collision checks, skip reserved & `19000..19999` on auto-numbering), map key whitelist, `repeated`/`map` nesting limits, `oneof` rules, and proto3 enum zero-first ordering.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_schema.py -v && poetry run mypy fast_grpc/schema.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/schema.py tests/test_schema.py
git commit -m "feat(schema): add unified Schema IR and SchemaBuilder with field numbers, reserved, optional, oneof, and recursion"
```

---

### Task 3: In-Memory Descriptor Compiler (`fast_grpc/descriptor.py`)

**Files:**
- Create: `fast_grpc/descriptor.py`
- Create: `tests/test_descriptor.py`

**Interfaces:**
- Consumes: `FileSchema`, `MessageSchema`, `FieldSchema`, `OneofSchema`, `EnumSchema`, `ServiceSchema` (Task 2); `snake_to_camel` (`fast_grpc/utils.py`)
- Produces:
  ```python
  def build_file_descriptor_proto(schema: FileSchema) -> descriptor_pb2.FileDescriptorProto: ...

  def seed_file_descriptor(
      pool: descriptor_pool.DescriptorPool,
      file_descriptor: FileDescriptor,
  ) -> None: ...

  def register_file_schema(
      pool: descriptor_pool.DescriptorPool,
      schema: FileSchema,
  ) -> FileDescriptor: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_descriptor.py`**

```python
def test_build_and_register_complex_schema_in_memory():
    class Leaf(BaseModel):
        tag: Annotated[str, ProtoField(1)]

    class Tree(BaseModel):
        __proto_reserved__ = (2, (10, 12), "legacy")
        name: Annotated[str, ProtoField(1)]
        opt_note: Annotated[str | None, ProtoField(3)] = None
        parent: Annotated["Tree | None", ProtoField(4)] = None
        children: Annotated[list["Tree"], ProtoField(5)] = []
        labels: Annotated[dict[str, int], ProtoField(6)] = {}
        payload: Annotated[Leaf, ProtoField(7)] | Annotated[int, ProtoField(8)] | None = None
        created_at: Annotated[Timestamp | None, ProtoField(9)] = None
    Tree.model_rebuild()

    srv = Service("TreeSvc", "tree.proto")
    @srv.unary_unary()
    async def echo(req: Tree) -> Tree:
        return req

    file_schema = SchemaBuilder("tree", file_name="tree.proto").add_service(srv).build()
    fdp = build_file_descriptor_proto(file_schema)
    tree_dp = next(m for m in fdp.message_type if m.name == "Tree")
    # Reserved range end is exclusive: (10, 12) inclusive -> start=10, end=13
    assert any(r.start == 10 and r.end == 13 for r in tree_dp.reserved_range)
    assert "legacy" in list(tree_dp.reserved_name)
    # Real oneof ("payload") MUST precede synthetic proto3_optional oneofs ("_opt_note", ...)
    assert tree_dp.oneof_decl[0].name == "payload"

    pool = descriptor_pool.DescriptorPool()
    fd = register_file_schema(pool, file_schema)
    TreeCls = message_factory.GetMessageClass(fd.message_types_by_name["Tree"])
    msg = TreeCls(name="root", labels={"k": 1}, payload_int32=99)
    assert msg.WhichOneof("payload") == "payload_int32"
    assert not msg.HasField("opt_note")
    assert fd.services_by_name["TreeSvc"].full_name == "tree.TreeSvc"


def test_isolated_pools_allow_same_proto_filename_without_collision():
    class A(BaseModel):
        x: str
    class B(BaseModel):
        y: int
    b1 = SchemaBuilder("same", file_name="same.proto")
    b1.convert_message(A)
    b2 = SchemaBuilder("same", file_name="same.proto")
    b2.convert_message(B)
    fd1 = register_file_schema(descriptor_pool.DescriptorPool(), b1.build())
    fd2 = register_file_schema(descriptor_pool.DescriptorPool(), b2.build())
    assert "A" in fd1.message_types_by_name and "B" in fd2.message_types_by_name


def test_unknown_dependency_raises_clear_error():
    bad = FileSchema(
        name="bad.proto", package="bad", dependencies=("nonexistent/foo.proto",),
        enums={}, messages={}, services=(),
    )
    with pytest.raises(ValueError, match="nonexistent/foo.proto"):
        register_file_schema(descriptor_pool.DescriptorPool(), bad)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_descriptor.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.descriptor'`)

- [ ] **Step 3: Implement `fast_grpc/descriptor.py`**

Implement `build_file_descriptor_proto`, `seed_file_descriptor`, and `register_file_schema` per Spec Section 5.4:
- Map all 15 proto3 scalar names to `FieldDescriptorProto.TYPE_*`.
- Emit real `OneofSchema` entries into `msg_dp.oneof_decl` FIRST, then emit synthetic `_{field.name}` `oneof_decl` entries for `field.optional` fields with `proto3_optional=True`.
- Emit nested map entry message `snake_to_camel(field.name) + "Entry"` with `options.map_entry = True`, `key=1`, `value=2`, and `LABEL_REPEATED` `TYPE_MESSAGE` referencing `f".{schema.package}.{msg.name}.{entry_name}"` (when `schema.package` is non-empty, else `f".{msg.name}.{entry_name}"`).
- Convert `reserved_numbers`: single `int` → `start=n, end=n+1`; tuple `(s, e)` → `start=s, end=e+1`.
- Built-in WKT map (`google/protobuf/timestamp.proto`, `duration.proto`, `empty.proto`, `struct.proto`, `any.proto`, `wrappers.proto`, `field_mask.proto`) + `descriptor_pool.Default().FindFileByName(dep)` fallback + recursive idempotent `seed_file_descriptor`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_descriptor.py -v && poetry run mypy fast_grpc/descriptor.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/descriptor.py tests/test_descriptor.py
git commit -m "feat(descriptor): add in-memory FileDescriptorProto compiler and isolated DescriptorPool seeder"
```

---

### Task 4: Native Descriptor-Driven Codec (`fast_grpc/codec.py`)

**Files:**
- Create: `fast_grpc/codec.py`
- Modify: `fast_grpc/utils.py:138-165`
- Create: `tests/test_codec.py`
- Verify: `tests/test_compatibility.py`

**Interfaces:**
- Consumes: `google.protobuf.descriptor.FieldDescriptor`, `Message`, `pydantic.BaseModel`
- Produces:
  ```python
  def pydantic_to_message(schema: BaseModel, message_cls: type[Message]) -> Message: ...
  def dict_to_message(data: dict[str, Any], message_cls: type[Message]) -> Message: ...
  def message_to_pydantic(message: Message, pydantic_model: type[TModel]) -> TModel: ...
  ```
  Re-exported in `fast_grpc/utils.py`.

- [ ] **Step 1: Write failing tests in `tests/test_codec.py` (including Review Focus items #1, #2, #3)**

```python
def test_codec_datetime_string_and_timestamp_roundtrip():
    class Event(BaseModel):
        iso_dt: Annotated[datetime, ProtoField(1)]
        ts_naive: Annotated[Timestamp, ProtoField(2)]
        ts_aware: Annotated[Timestamp, ProtoField(3)]
        uid: Annotated[UUID, ProtoField(4)]
        raw_ascii4: Annotated[bytes, ProtoField(5)]
        raw_bin: Annotated[bytes, ProtoField(6)]
        dt_list: Annotated[list[Timestamp], ProtoField(7)] = []

    cls = _compile_cls(Event)
    uid = uuid4()
    dt_naive = datetime(2026, 11, 29, 12, 30, 0)
    dt_aware = datetime(2026, 11, 29, 12, 30, 0, tzinfo=timezone.utc)
    orig = Event(
        iso_dt=dt_naive, ts_naive=dt_naive, ts_aware=dt_aware,
        uid=uid, raw_ascii4=b"abcd", raw_bin=b"\x00\xff\xfe\x01",
        dt_list=[dt_naive],
    )
    pb = pydantic_to_message(orig, cls)
    assert pb.raw_ascii4 == b"abcd"  # NOT base64-decoded!
    assert pb.raw_bin == b"\x00\xff\xfe\x01"
    restored = message_to_pydantic(pb, Event)
    assert restored.iso_dt == dt_naive
    assert restored.ts_naive == dt_naive
    assert restored.ts_aware.replace(tzinfo=None) == dt_naive
    assert restored.uid == uid
    assert restored.raw_ascii4 == b"abcd"
    assert restored.raw_bin == b"\x00\xff\xfe\x01"
    assert restored.dt_list == [dt_naive]


def test_codec_optional_scalars_and_optional_nested_message_none_vs_empty():
    class Child(BaseModel):
        label: str = ""
    class Parent(BaseModel):
        opt_str: str | None = None
        opt_int: int | None = None
        opt_bool: bool | None = None
        child: Child | None = None

    cls = _compile_cls(Parent)
    # 1. All None -> HasField False -> restored as None
    pb_none = pydantic_to_message(Parent(), cls)
    for f in ("opt_str", "opt_int", "opt_bool", "child"):
        assert not pb_none.HasField(f)
    assert message_to_pydantic(pb_none, Parent) == Parent()

    # 2. Explicitly set to falsy / empty values -> HasField True -> restored as non-None!
    explicit = Parent(opt_str="", opt_int=0, opt_bool=False, child=Child())
    pb_set = pydantic_to_message(explicit, cls)
    for f in ("opt_str", "opt_int", "opt_bool", "child"):
        assert pb_set.HasField(f)
    restored = message_to_pydantic(pb_set, Parent)
    assert restored.opt_str == ""
    assert restored.opt_int == 0
    assert restored.opt_bool is False
    assert restored.child == Child()


def test_codec_oneof_bool_enum_int_precedence_and_models_and_flat_pb2():
    class Color(IntEnum):
        UNKNOWN = 0
        RED = 1
    class Alpha(BaseModel):
        a: str
    class Beta(BaseModel):
        b: int
    class MixedOneof(BaseModel):
        flag_or_num: bool | Color | int | None = None
        body: Alpha | Beta | None = None

    cls = _compile_cls(MixedOneof)
    for val, expected_branch in (
        (True, "flag_or_num_bool"),
        (Color.RED, "flag_or_num_color"),
        (7, "flag_or_num_int32"),
    ):
        pb = pydantic_to_message(MixedOneof(flag_or_num=val), cls)
        assert pb.WhichOneof("flag_or_num") == expected_branch
        assert message_to_pydantic(pb, MixedOneof).flag_or_num == val

    pb_alpha = pydantic_to_message(MixedOneof(body=Alpha(a="hi")), cls)
    assert pb_alpha.WhichOneof("body") == "body_alpha"
    assert message_to_pydantic(pb_alpha, MixedOneof).body == Alpha(a="hi")

    # Flat-field Pydantic model over same proto oneof (Pb2Service style)
    class FlatBody(BaseModel):
        body_alpha: Alpha | None = None
        body_beta: Beta | None = None
    assert message_to_pydantic(pb_alpha, FlatBody) == FlatBody(body_alpha=Alpha(a="hi"), body_beta=None)


def test_codec_maps_repeated_and_recursive_trees():
    class Item(BaseModel):
        title: str
    class Node(BaseModel):
        name: str
        items: dict[str, Item] = {}
        counts: dict[str, int] = {}
        children: list["Node"] = []
    Node.model_rebuild()

    cls = _compile_cls(Node)
    tree = Node(name="r", items={"a": Item(title="t")}, counts={"x": 2}, children=[Node(name="c")])
    restored = message_to_pydantic(pydantic_to_message(tree, cls), Node)
    assert restored == tree
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_codec.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.codec'`)

- [ ] **Step 3: Implement `fast_grpc/codec.py` and re-export in `fast_grpc/utils.py`**

Implement `pydantic_to_message`, `dict_to_message`, and `message_to_pydantic` per Spec Section 5.5:
- Identify real oneofs via `not (len(oneof.fields) == 1 and oneof.fields[0].proto3_optional)`.
- In `_match_oneof_branch(value, oneof_desc)`: check `BaseModel` subclass (matching `generate_type_name(type(val))` == `f.message_type.name`), then `bool` (BEFORE `int`), `IntEnum` (BEFORE `int`), `datetime` (matching `google.protobuf.Timestamp` first, then `TYPE_STRING`), `UUID` (`TYPE_STRING`), `bytes` (`TYPE_BYTES`), `str` (`TYPE_STRING`), `int` (integer scalar types), `float` (`TYPE_FLOAT`/`TYPE_DOUBLE`).
- For nested messages (`TYPE_MESSAGE`), use `sub = GetMessageClass(field.message_type)(); _populate_message(val, sub); getattr(msg, field.name).CopyFrom(sub)` so even an empty `Child()` marks `HasField(field.name) == True`.
- For `google.protobuf.Timestamp`: write via `getattr(msg, field.name).FromDatetime(val)` (preserving UTC for aware datetimes and accepting naive datetimes), read via `getattr(message, field.name).ToDatetime()`.
- For `message_to_pydantic`: inspect `pydantic_model.model_fields` to know whether a field accepts `None` (handling `typing.Union` and `types.UnionType`) and whether a real `oneof` is modeled as a single Union field (`oneof.name in model_fields`) or flat branch fields.
- In `fast_grpc/utils.py`, replace `dict_to_message`, `message_to_pydantic`, `pydantic_to_message` bodies with re-exports from `fast_grpc.codec`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_codec.py tests/test_compatibility.py -v && poetry run mypy fast_grpc/codec.py fast_grpc/utils.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/codec.py fast_grpc/utils.py tests/test_codec.py
git commit -m "feat(codec): add native FieldDescriptor-driven Protobuf <-> Pydantic codec"
```

---

### Task 5: `.proto` Renderer (`fast_grpc/proto.py`) & Fixed `protoc_compile()` (`fast_grpc/utils.py`)

**Files:**
- Modify: `fast_grpc/proto.py`
- Modify: `fast_grpc/utils.py:216-254`
- Modify: `tests/test_proto.py`, `tests/test_utils.py`

**Interfaces:**
- Consumes: `SchemaBuilder`, `FileSchema`, `generate_type_name` (Task 2)
- Produces:
  - `render_proto_file(file_schema: FileSchema) -> str` in `fast_grpc/proto.py`
  - `ProtoBuilder(package: str, type_mapping=None, *, file_name=None, strict_field_numbers=False)` with `.add_service(service)` and `.get_proto()` returning a `FileSchema` (with a `.render_proto_file() -> str` convenience method on `FileSchema` or rendered via `render_proto_file(file_schema)`)
  - `ClientProtoField` (internal template model for `ClientBuilder` in `fast_grpc/proto.py`)
  - Fixed `protoc_compile(proto: Path, python_out: str | Path = ".", grpc_python_out: str | Path = ".", proto_paths: Optional[Sequence[str | Path]] = None, generate_mypy: bool = False) -> None` in `fast_grpc/utils.py`

- [ ] **Step 1: Write failing tests in `tests/test_proto.py` and `tests/test_utils.py`**

In `tests/test_proto.py`, add tests for `render_proto_file` rendering `optional`, `oneof`, `reserved` numbers/ranges/names, `map<K, V>`, `repeated`, `import "google/protobuf/timestamp.proto"`, and streaming RPCs (and update existing `ProtoField` import to `ClientProtoField`):
```python
def test_render_proto_file_full_syntax():
    class A(BaseModel):
        x: Annotated[str, ProtoField(1)]
    class B(BaseModel):
        y: Annotated[int, ProtoField(1)]
    class Req(BaseModel):
        __proto_reserved__ = (2, (5, 7), "old_name")
        id: Annotated[Uint64, ProtoField(1)]
        note: Annotated[str | None, ProtoField(3)] = None
        ts: Annotated[Timestamp, ProtoField(4)]
        body: Annotated[A, ProtoField(8)] | Annotated[B, ProtoField(9)]
        tags: Annotated[list[str], ProtoField(10)] = []
        meta: Annotated[dict[str, int], ProtoField(11)] = {}

    srv = Service("Demo", "demo.proto")
    @srv.stream_stream()
    async def chat(reqs: AsyncIterator[Req]) -> AsyncIterator[Req]:
        async for r in reqs:
            yield r

    text = render_proto_file(SchemaBuilder("demo", file_name="demo.proto").add_service(srv).build())
    assert 'syntax = "proto3";' in text
    assert 'import "google/protobuf/timestamp.proto";' in text
    assert "reserved 2, 5 to 7;" in text
    assert 'reserved "old_name";' in text
    assert "optional string note = 3;" in text
    assert "oneof body {" in text
    assert "map<string, int32> meta = 11;" in text
    assert "rpc Chat(stream Req) returns (stream Req);" in text
```

In `tests/test_utils.py`, add tests for fixed `protoc_compile`:
```python
def test_protoc_compile_single_file_ignores_broken_sibling_and_supports_abs_path(tmp_path):
    (tmp_path / "broken.proto").write_text("THIS IS INVALID PROTO SYNTAX {{{")
    good = tmp_path / "good.proto"
    good.write_text('syntax = "proto3";\npackage good;\nmessage Ping { string msg = 1; }\n')

    protoc_compile(good, python_out=tmp_path, grpc_python_out=tmp_path)
    assert (tmp_path / "good_pb2.py").exists()
    assert (tmp_path / "good_pb2_grpc.py").exists()


def test_protoc_compile_missing_grpc_tools_raises_import_error(tmp_path):
    good = tmp_path / "good.proto"
    good.write_text('syntax = "proto3";\npackage good;\nmessage Ping { string msg = 1; }\n')
    with patch("fast_grpc.utils.importlib.util.find_spec", return_value=None):
        with pytest.raises(ImportError, match="grpcio-tools"):
            protoc_compile(good, python_out=tmp_path, grpc_python_out=tmp_path)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_proto.py tests/test_utils.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `render_proto_file` & delegate `ProtoBuilder` in `fast_grpc/proto.py`, and fix `protoc_compile` in `fast_grpc/utils.py`**

1. In `fast_grpc/proto.py`:
   - Re-export `generate_type_name` from `fast_grpc.schema`.
   - Implement `render_proto_file(file_schema: FileSchema) -> str` emitting valid `proto3` (`reserved` numbers/ranges & names, `optional`, `repeated`, `map<K, V>`, `oneof`, `stream` prefixes, sorted `import`s) and add a `.render_proto_file()` method on `FileSchema` delegating to it.
   - Refactor `ProtoBuilder` to delegate to `SchemaBuilder` (preserving `add_service`, `convert_message`, `convert_enum`, `get_proto`, and `_get_type_name` compatibility where needed) and remove dead `_base_types`.
   - Rename `ClientBuilder`'s internal `ProtoField` class to `ClientProtoField` (keeping `ClientBuilder` and `proto_to_python_client` intact for Stage 4).
2. In `fast_grpc/utils.py`:
   - Update `protoc_compile()` per Spec Section 5.7: check `importlib.util.find_spec("grpc_tools")`, compile ONLY `[str(proto)]` when `proto.is_file()`, build ordered deduplicated `-I` include list (`proto_paths` first, then `proto.parent` / `proto`, then `"."` if relative), create `python_out`/`grpc_python_out` dirs if missing, run `subprocess.run(..., capture_output=True, text=True)`, include `result.stderr` in `RuntimeError`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_proto.py tests/test_utils.py -v && poetry run mypy fast_grpc/proto.py fast_grpc/utils.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/proto.py fast_grpc/utils.py fast_grpc/schema.py tests/test_proto.py tests/test_utils.py
git commit -m "feat(proto): render proto3 from Schema IR and fix single-file/arbitrary-path protoc_compile"
```

---

### Task 6: Pure In-Memory Binding, `FastGRPC` Build/Runtime Separation & `ServerRunner` Pool Coordination

**Files:**
- Modify: `fast_grpc/service.py`
- Modify: `fast_grpc/app.py`
- Modify: `fast_grpc/server.py`
- Modify: `fast_grpc/__init__.py`
- Modify: `tests/test_service.py`, `tests/test_app.py`, `tests/test_server.py`, `tests/test_production_features.py`

**Interfaces:**
- Consumes: `SchemaBuilder`, `FileSchema` (Task 2); `register_file_schema`, `seed_file_descriptor` (Task 3); `render_proto_file`, fixed `protoc_compile` (Task 5)
- Produces:
  - `BoundService(service, pb_full_name, servicer_class=None, servicer_instance=..., descriptor_pool=None, service_descriptor=None)`
  - `bind_service_with_descriptor(service, server, service_descriptor, descriptor_pool, middlewares, server_streaming_middlewares, default_timeout=None) -> BoundService`
  - `Service.bind_to_server(..., type_mapping=None, strict_field_numbers=False) -> BoundService | None` (pure in-memory, zero disk!)
  - `FastGRPC(*, name="FastGRPC", proto="fast_grpc.proto", type_mapping=None, timeout=None, lifespan=None, strict_field_numbers=False)` with:
    - `build_schemas(*, strict_field_numbers: bool | None = None) -> list[FileSchema]`
    - `export_proto(output_dir: str | Path = ".", *, strict_field_numbers: bool | None = None) -> list[Path]`
    - `compile_proto(output_dir: str | Path = ".", *, python_out: str | Path | None = None, grpc_python_out: str | Path | None = None, proto_paths: Sequence[str | Path] = (), generate_mypy: bool = False, strict_field_numbers: bool | None = None) -> list[Path]`
    - `add_to_server(server) -> list[BoundService]` (in-memory isolated `DescriptorPool`, zero disk writes)
    - `enable_server_reflection(server, bound_services=None, extra_service_names=(), pool=None) -> None`
  - `fast_grpc/__init__.py` exports `ProtoField`, `Sint32`, `Sint64`, `Float`, `Timestamp`.

- [ ] **Step 1: Write failing tests in `tests/test_app.py`, `tests/test_service.py`, `tests/test_server.py`, `tests/test_production_features.py`**

Key new tests to add (including Review Focus item #4):
```python
async def test_fastgrpc_removed_runtime_compile_params_and_setup():
    assert not hasattr(FastGRPC, "setup")
    with pytest.raises(TypeError):
        FastGRPC(auto_gen_proto=True)  # type: ignore


async def test_add_to_server_pure_in_memory_zero_disk_writes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = FastGRPC(name="MemSvc", proto="mem.proto")
    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    mock_server = Mock(spec=grpc.aio.Server)
    bound = app.add_to_server(mock_server)
    assert len(bound) == 1
    assert bound[0].pb_full_name == "mem.MemSvc"
    assert bound[0].descriptor_pool is not None
    assert bound[0].service_descriptor is not None
    mock_server.add_generic_rpc_handlers.assert_called_once()
    assert list(tmp_path.iterdir()) == []  # ZERO files created on disk!


async def test_export_and_compile_proto_nested_path_and_absolute_guard(tmp_path):
    app = FastGRPC(name="NestedSvc", proto="sub/greeter.proto")
    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)

    exported = app.export_proto(tmp_path)
    assert exported == [tmp_path / "sub" / "greeter.proto"]
    assert exported[0].exists()

    compiled = app.compile_proto(tmp_path)
    assert compiled == [
        tmp_path / "sub" / "greeter_pb2.py",
        tmp_path / "sub" / "greeter_pb2_grpc.py",
    ]
    assert all(p.exists() for p in compiled)

    abs_app = FastGRPC(name="AbsSvc", proto=str(tmp_path / "abs.proto"))
    @abs_app.unary_unary()
    async def p(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)
    with pytest.raises(ValueError, match="absolute"):
        abs_app.export_proto(tmp_path / "other_dir")


async def test_strict_field_numbers_on_app_and_export():
    app = FastGRPC(name="StrictSvc", proto="strict.proto", strict_field_numbers=True)
    @app.unary_unary()
    async def ping(req: RequestModel) -> ResponseModel:
        return ResponseModel(reply=req.message)
    with pytest.raises(ValueError, match="strict_field_numbers"):
        app.build_schemas()
```

Update existing tests in `tests/test_app.py`, `tests/test_service.py`, `tests/test_server.py`, and `tests/test_production_features.py` that passed removed `auto_gen_proto`/`compile_proto` kwargs or mocked `ProtoBuilder`/`protoc_compile` inside `add_to_server`.

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_service.py tests/test_app.py tests/test_server.py tests/test_production_features.py -v`
Expected: FAIL

- [ ] **Step 3: Implement in-memory binding in `service.py`, build/runtime split in `app.py`, pool passing in `server.py`, and exports in `__init__.py`**

1. In `fast_grpc/service.py`:
   - Extend `BoundService` with optional `descriptor_pool: descriptor_pool.DescriptorPool | None = None` and `service_descriptor: ServiceDescriptor | None = None`, and allow `servicer_class: type | None`.
   - Implement `bind_service_with_descriptor(...) -> BoundService`: wires middleware chains + `ServiceContext(..., timeout=effective_timeout)` into `grpc.unary_unary_rpc_method_handler` / `unary_stream_rpc_method_handler` / `stream_unary_rpc_method_handler` / `stream_stream_rpc_method_handler` with `GetMessageClass` deserializers/serializers, mounts via `server.add_generic_rpc_handlers((generic_handler,))`, and returns `BoundService`.
   - Update `Service.bind_to_server` to compile a single-service `FileSchema` into a fresh `DescriptorPool` and delegate to `bind_service_with_descriptor` (zero disk/protoc!). Keep `Pb2Service.bind_to_server` supporting an optional `descriptor_pool` parameter so it seeds `pb2.DESCRIPTOR` into the shared pool and attaches `descriptor_pool` + `service_descriptor` onto its returned `BoundService`.
2. In `fast_grpc/app.py`:
   - Remove `auto_gen_proto`, `compile_proto`, `generate_mypy` params from `__init__` and remove `setup()`; add `strict_field_numbers: bool = False`.
   - Implement `build_schemas()`, `export_proto()`, and `compile_proto()` per Spec Section 5.7 (including `python_out` defaulting to `output_dir`, `grpc_python_out` defaulting to `python_out`, `-I<output_dir>` passed first, absolute `service.proto` guard, and returning generated stub paths from `compile_proto()`).
   - Update `add_to_server(server)` to build ONE isolated `DescriptorPool`, group non-empty `Service`s by `Path(service.proto)`, compile & register each `FileSchema` into `pool`, mount each `Service` via `bind_service_with_descriptor`, and bind each `Pb2Service` seeding its `pb2.DESCRIPTOR` into the same `pool`.
   - Update `enable_server_reflection(server, bound_services=None, extra_service_names=(), pool=None)`: resolve `pool` (explicit → first non-None `bs.descriptor_pool` → `Default()`), seed `reflection_pb2.DESCRIPTOR` (and `health_pb2.DESCRIPTOR` if `HealthManager.SERVICE_NAME` in `extra_service_names`) into non-Default `pool`, and call `reflection.enable_server_reflection(deduped, server, pool=pool)`.
3. In `fast_grpc/server.py`:
   - In `ServerRunner.start()`: extract `pool` from `self.bound_services` (if any) and pass `pool=pool` to `self.app.enable_server_reflection(...)`.
4. In `fast_grpc/__init__.py`: export `ProtoField`, `Sint32`, `Sint64`, `Float`, `Timestamp`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_service.py tests/test_app.py tests/test_server.py tests/test_production_features.py -v && poetry run mypy fast_grpc`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/service.py fast_grpc/app.py fast_grpc/server.py fast_grpc/__init__.py tests/test_service.py tests/test_app.py tests/test_server.py tests/test_production_features.py
git commit -m "feat(runtime): switch FastGRPC/Service to pure in-memory DescriptorPool mounting and add export/compile APIs"
```

---

### Task 7: Build-Time CLI (`fast_grpc/cli.py`)

**Files:**
- Create: `fast_grpc/cli.py`
- Create: `tests/test_cli.py`

**Interfaces:**
- Consumes: `FastGRPC.export_proto()`, `FastGRPC.compile_proto()` (Task 6)
- Produces:
  ```python
  def load_app_target(target: str) -> FastGRPC: ...
  def main(argv: Sequence[str] | None = None) -> int: ...
  ```

- [ ] **Step 1: Write failing tests in `tests/test_cli.py`**

```python
def test_cli_proto_export_and_compile_end_to_end(tmp_path, monkeypatch, capsys):
    mod_file = tmp_path / "sample_cli_app.py"
    mod_file.write_text(
        "from typing import Annotated\n"
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC, ProtoField\n"
        "class Req(BaseModel):\n"
        "    name: Annotated[str, ProtoField(1)]\n"
        "class Resp(BaseModel):\n"
        "    msg: Annotated[str, ProtoField(1)]\n"
        "app = FastGRPC(name='CliSvc', proto='cli_svc.proto')\n"
        "@app.unary_unary()\n"
        "async def greet(req: Req) -> Resp:\n"
        "    return Resp(msg=req.name)\n"
    )
    monkeypatch.chdir(tmp_path)
    out_dir = tmp_path / "gen"

    rc = main(["proto", "export", "sample_cli_app:app", "-o", str(out_dir), "--strict-numbers"])
    assert rc == 0
    assert (out_dir / "cli_svc.proto").exists()
    assert "cli_svc.proto" in capsys.readouterr().out

    rc = main(["proto", "compile", "sample_cli_app:app", "-o", str(out_dir), "--strict-numbers"])
    assert rc == 0
    out = capsys.readouterr().out
    assert (out_dir / "cli_svc_pb2.py").exists()
    assert (out_dir / "cli_svc_pb2_grpc.py").exists()
    assert "cli_svc_pb2.py" in out


def test_cli_error_exit_codes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["proto", "export", "not_a_valid_target"]) == 1
    assert "module:attr" in capsys.readouterr().err

    mod_file = tmp_path / "unnumbered_cli_app.py"
    mod_file.write_text(
        "from pydantic import BaseModel\n"
        "from fast_grpc import FastGRPC\n"
        "class R(BaseModel):\n"
        "    x: str\n"
        "app = FastGRPC(name='S', proto='s.proto')\n"
        "@app.unary_unary()\n"
        "async def f(r: R) -> R:\n"
        "    return r\n"
    )
    assert main(["proto", "export", "unnumbered_cli_app:app", "-o", str(tmp_path), "--strict-numbers"]) == 1
    assert "strict_field_numbers" in capsys.readouterr().err
```

- [ ] **Step 2: Run tests to verify failure**

Run: `poetry run pytest tests/test_cli.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'fast_grpc.cli'`)

- [ ] **Step 3: Implement `fast_grpc/cli.py`**

Implement `load_app_target(target)` (validates `"module:attr"` format, inserts `os.getcwd()` into `sys.path` if missing, imports module, traverses dotted attr path, verifies `isinstance(obj, FastGRPC)`) and `main(argv)` using stdlib `argparse` with subparsers `proto` → `export` / `compile` supporting `-o/--out`, `--python-out`, `--grpc-python-out`, `--mypy`, `-I/--proto-path` (repeatable), and `--strict-numbers`. Print written paths one per line to stdout; catch `(ValueError, ImportError, RuntimeError, FileNotFoundError)` printing error to stderr and returning `1`.

- [ ] **Step 4: Run tests and mypy to verify pass**

Run: `poetry run pytest tests/test_cli.py -v && poetry run mypy fast_grpc/cli.py`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add fast_grpc/cli.py tests/test_cli.py
git commit -m "feat(cli): add fast-grpc proto export and compile CLI commands"
```

---

### Task 8: Wire-Compatibility & Read-Only Runtime E2E Tests (`tests/test_e2e.py`) and Full Verification

**Files:**
- Modify: `tests/test_e2e.py`

**Interfaces:**
- Consumes: Complete Stage 2 public API (`FastGRPC`, `Service`, `Pb2Service`, `ServerConfig`, `ServerRunner`, `ProtoField`, `Timestamp`, `Uint64`, `ServiceContext`) + real `grpc.aio`, `grpc_health.v1`, `grpc_reflection.v1alpha`
- Produces: End-to-end wire-compatibility proof between pure in-memory FastGRPC server and official `protoc`-generated client stubs, read-only CWD proof, and multi-app isolation + mixed reflection proof.

- [ ] **Step 1: Update existing Stage 1 E2E tests in `tests/test_e2e.py` for pure in-memory runtime and add the 3 new Stage 2 E2E tests**

1. Update existing Stage 1 tests in `tests/test_e2e.py`: instead of relying on `ServerRunner` writing `*_pb2.py` to disk, call `app.compile_proto(client_dir)` in a separate temp subdir (or use `GetMessageClass` from `runner.bound_services`) ONLY for constructing client stubs, while the server runs purely in memory!
2. Add the 3 new Stage 2 E2E tests:
   - `test_e2e_zero_disk_readonly_working_directory(tmp_path, monkeypatch)`: create `ro_dir = tmp_path / "readonly"`, `ro_dir.chmod(0o555)`, `monkeypatch.chdir(ro_dir)` (restoring `0o755` in `finally`), patch `fast_grpc.utils.subprocess.run` to fail if called (proving zero `protoc` invocation even when tests run as `root`), start `ServerRunner(app, ServerConfig(host="127.0.0.1", port=0))`, call the server using `GetMessageClass` from `runner.bound_services[0].service_descriptor` over real `grpc.aio.insecure_channel` → succeeds AND `list(ro_dir.iterdir()) == []`!
   - `test_e2e_protoc_client_wire_compatibility_with_in_memory_server(tmp_path)`: define models using explicit `ProtoField`, `__proto_reserved__`, `datetime` (ISO string), `Timestamp`, `UUID`, raw `bytes` (`b"abcd"` & `b"\x00\xff"`), `IntEnum`, `Optional` scalar (`None` vs `""`/`0`), `Optional` nested message (`None` vs empty `Child()`), `Union` (`oneof`), `list`, `dict`, and recursive tree; start server **purely in memory**; independently run `app.compile_proto(tmp_path / "client_stubs")` and load the official `protoc`-generated `pb2` + `pb2_grpc` stub; execute real RPCs verifying exact round-trip fidelity!
   - `test_e2e_multi_app_same_proto_isolation_and_mixed_reflection(tmp_path)` (pins Review Focus #5):
     - Part A: Two `FastGRPC` apps BOTH using `proto="same.proto"` with distinct services & messages run concurrently on two ephemeral ports without `DescriptorPool` collision.
     - Part B: One `FastGRPC` app combining an in-memory `Service` (using `Timestamp` WKT!), a precompiled `Pb2Service` (compiled once into `tmp_path`), AND `health_check=True` + `reflection_enable=True` → real `ServerReflectionStub` `list_services` lists all 3, AND `file_containing_symbol` succeeds for the in-memory service, the `Pb2Service`, AND `grpc.health.v1.Health`!

- [ ] **Step 2: Run E2E tests**

Run: `poetry run pytest tests/test_e2e.py -v`
Expected: All E2E tests PASS

- [ ] **Step 3: Run full lint, format, type check, and complete test suite**

Run:
```bash
poetry run ruff check fast_grpc examples
poetry run ruff format --check fast_grpc examples
poetry run mypy fast_grpc
poetry run pytest tests -v
git status --short
```
Expected: All checks PASS with 0 errors and clean working tree (no stray `.proto` / `*_pb2.py` files).

- [ ] **Step 4: Commit**

```bash
git add tests/test_e2e.py
git commit -m "test(e2e): add read-only runtime, protoc wire-compatibility, and mixed-pool reflection E2E tests"
```
