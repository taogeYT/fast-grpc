# -*- coding: utf-8 -*-
from __future__ import annotations

import re
import types
import typing
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import IntEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel

from fast_grpc.types import PYTHON_TO_PROTOBUF_TYPES, Empty, ProtoField, ProtoTag
from fast_grpc.utils import camel_to_snake

if TYPE_CHECKING:
    from fast_grpc.service import Service

_PROTO_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_FIELD_NUMBER = 536_870_911
_IMPL_RESERVED_START = 19_000
_IMPL_RESERVED_END = 19_999

PROTO_SCALAR_TYPES = frozenset(
    {
        "double",
        "float",
        "int32",
        "int64",
        "uint32",
        "uint64",
        "sint32",
        "sint64",
        "fixed32",
        "fixed64",
        "sfixed32",
        "sfixed64",
        "bool",
        "string",
        "bytes",
    }
)

VALID_MAP_KEY_TYPES = frozenset(
    {
        "int32",
        "int64",
        "uint32",
        "uint64",
        "sint32",
        "sint64",
        "fixed32",
        "fixed64",
        "sfixed32",
        "sfixed64",
        "bool",
        "string",
    }
)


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

    def render_proto_file(self) -> str:
        from fast_grpc.proto import render_proto_file

        return render_proto_file(self)


def _is_union_origin(origin: Any) -> bool:
    return origin is typing.Union or origin is types.UnionType


def _is_sequence_type(origin: Any) -> bool:
    return (
        isinstance(origin, type)
        and issubclass(origin, Sequence)
        and not issubclass(origin, (str, bytes))
    )


def _is_dict_type(origin: Any) -> bool:
    return isinstance(origin, type) and issubclass(origin, dict)


def generate_type_name(type_: Any) -> str:
    """Generate a protobuf identifier for a Python/Pydantic/generic type."""
    origin = get_origin(type_)
    args = get_args(type_)

    if origin is Annotated:
        return generate_type_name(args[0])

    if origin is None:
        if not isinstance(type_, type):
            raise ValueError(f"'{type_}' must be a type")
        if type_ in (bytes, int, float, bool, str, datetime, UUID):
            return type_.__name__.capitalize()
        if issubclass(type_, BaseModel):
            metadata = type_.__pydantic_generic_metadata__
            generic_args = metadata["args"]
            model_origin = metadata["origin"] or type_
            type_names = [generate_type_name(t) for t in generic_args]
            return "".join(type_names + [model_origin.__name__])
        if issubclass(type_, IntEnum):
            return type_.__name__
    else:
        if _is_sequence_type(origin):
            if not args:
                raise ValueError(
                    f"Sequence type '{type_}' must specify an element type"
                )
            return f"{generate_type_name(args[0])}List"
        if _is_dict_type(origin):
            if len(args) != 2:
                raise ValueError(
                    f"Dict type '{type_}' must specify key and value types"
                )
            return f"{generate_type_name(args[0])}{generate_type_name(args[1])}Dict"

    raise ValueError(
        f"Unsupported type '{type_}' (must be a type or supported generic)"
    )


def _unwrap_annotated(
    type_: Any, extra_metadata: Sequence[Any] = ()
) -> tuple[Any, list[ProtoField], list[ProtoTag]]:
    """Strip Annotated wrappers and collect ProtoField/ProtoTag metadata."""
    proto_fields: list[ProtoField] = []
    proto_tags: list[ProtoTag] = []

    def _collect(meta: Sequence[Any]) -> None:
        for item in meta:
            if isinstance(item, ProtoField):
                proto_fields.append(item)
            elif isinstance(item, ProtoTag):
                proto_tags.append(item)

    current = type_
    while get_origin(current) is Annotated:
        args = get_args(current)
        current = args[0]
        _collect(args[1:])
    _collect(extra_metadata)
    return current, proto_fields, proto_tags


def _parse_reserved(
    schema: type[BaseModel],
) -> tuple[tuple[int | tuple[int, int], ...], tuple[str, ...]]:
    raw = getattr(schema, "__proto_reserved__", None)
    if raw is None:
        return (), ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (Sequence, set, frozenset)):
        raise ValueError(
            f"Invalid __proto_reserved__ on '{schema.__name__}': expected a sequence of ints, (start, end) tuples, or strings"
        )

    numbers: list[int | tuple[int, int]] = []
    names: list[str] = []
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool):
            if not (1 <= item <= _MAX_FIELD_NUMBER):
                raise ValueError(
                    f"Invalid reserved field number {item} on '{schema.__name__}'"
                )
            numbers.append(item)
        elif isinstance(item, tuple) and len(item) == 2:
            start, end = item
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or not (1 <= start <= end <= _MAX_FIELD_NUMBER)
            ):
                raise ValueError(
                    f"Invalid reserved field range {item!r} on '{schema.__name__}'"
                )
            numbers.append((start, end))
        elif isinstance(item, str):
            if not _PROTO_IDENT_RE.fullmatch(item):
                raise ValueError(
                    f"Invalid reserved field name {item!r} on '{schema.__name__}'"
                )
            names.append(item)
        else:
            raise ValueError(f"Invalid reserved entry {item!r} on '{schema.__name__}'")
    return tuple(numbers), tuple(names)


def _is_number_reserved(
    number: int, reserved_numbers: tuple[int | tuple[int, int], ...]
) -> bool:
    for entry in reserved_numbers:
        if isinstance(entry, int):
            if number == entry:
                return True
        else:
            start, end = entry
            if start <= number <= end:
                return True
    return False


@dataclass
class _PendingField:
    name: str
    proto_type: str
    kind: Literal["scalar", "message", "enum", "repeated", "map"]
    explicit_number: int | None
    optional: bool = False
    map_key_type: str | None = None
    map_value_kind: Literal["scalar", "message", "enum"] | None = None
    map_value_type: str | None = None
    element_kind: Literal["scalar", "message", "enum"] | None = None
    package: str = ""
    oneof_name: str | None = None


class SchemaBuilder:
    """Converts Pydantic models, IntEnums, and FastGRPC Services into a FileSchema IR."""

    def __init__(
        self,
        package: str,
        *,
        file_name: str | None = None,
        type_mapping: dict[type, ProtoTag] | None = None,
        strict_field_numbers: bool = False,
    ) -> None:
        self.package = package
        self.file_name = file_name or f"{package}.proto"
        self.strict_field_numbers = strict_field_numbers
        self._type_mapping: dict[type, ProtoTag] = dict(PYTHON_TO_PROTOBUF_TYPES)
        if type_mapping:
            self._type_mapping.update(type_mapping)

        self._services: list[Service] = []
        self._service_schemas: list[ServiceSchema] = []
        self._enums: dict[str, EnumSchema] = {}
        self._messages: dict[str, MessageSchema] = {}
        self._dependencies: set[str] = set()
        self._name_to_python_type: dict[str, type] = {}
        self._converted_models: dict[type[BaseModel], MessageSchema] = {}
        self._converted_enums: dict[type[IntEnum], EnumSchema] = {}
        self._in_progress: set[type[BaseModel]] = set()

    def add_service(self, service: "Service") -> "SchemaBuilder":
        self._services.append(service)
        return self

    def _register_type_name(self, name: str, python_type: type) -> None:
        existing = self._name_to_python_type.get(name)
        if existing is not None and existing is not python_type:
            raise ValueError(
                f"Duplicate protobuf type name '{name}': {existing} vs {python_type}"
            )
        self._name_to_python_type[name] = python_type

    def _add_dependency(self, package: str) -> None:
        if package:
            self._dependencies.add(package)

    def convert_enum(self, schema: type[IntEnum]) -> EnumSchema:
        if schema in self._converted_enums:
            return self._converted_enums[schema]

        enum_name = schema.__name__
        self._register_type_name(enum_name, schema)

        members = list(schema)
        if not any(m.value == 0 for m in members):
            raise ValueError(
                f"Proto3 enum '{enum_name}' must define a member with value 0"
            )

        ordered = [m for m in members if m.value == 0] + [
            m for m in members if m.value != 0
        ]
        prefix = camel_to_snake(enum_name).upper()
        values = tuple(
            EnumValueSchema(
                name=(
                    m.name
                    if (m.name == prefix or m.name.startswith(f"{prefix}_"))
                    else f"{prefix}_{m.name}"
                ),
                number=m.value,
            )
            for m in ordered
        )
        enum_schema = EnumSchema(name=enum_name, values=values)
        self._enums[enum_name] = enum_schema
        self._converted_enums[schema] = enum_schema
        return enum_schema

    def convert_message(self, schema: type[BaseModel]) -> MessageSchema:
        if schema in self._converted_models:
            return self._converted_models[schema]

        msg_name = generate_type_name(schema)
        self._register_type_name(msg_name, schema)

        if schema in self._in_progress:
            return self._messages[msg_name]

        reserved_numbers, reserved_names = _parse_reserved(schema)
        reserved_name_set = set(reserved_names)

        self._in_progress.add(schema)
        self._messages[msg_name] = MessageSchema(
            name=msg_name,
            fields=(),
            oneofs=(),
            reserved_numbers=reserved_numbers,
            reserved_names=reserved_names,
        )
        try:
            pending_entries: list[_PendingField] = []
            oneof_order: list[str] = []

            for field_name, field_info in schema.model_fields.items():
                annotation = field_info.annotation
                if annotation is None:
                    raise ValueError(
                        f"Field '{field_name}' on '{schema.__name__}' has no type annotation"
                    )
                entries, oneof_created = self._build_field_entries(
                    schema.__name__,
                    field_name,
                    annotation,
                    field_info.metadata,
                )
                pending_entries.extend(entries)
                if oneof_created is not None:
                    oneof_order.append(oneof_created)

            resolved = self._resolve_numbers_and_validate(
                schema.__name__, pending_entries, reserved_numbers, reserved_name_set
            )
        except Exception:
            self._messages.pop(msg_name, None)
            raise
        finally:
            self._in_progress.discard(schema)

        regular_fields: list[FieldSchema] = []
        oneof_buckets: dict[str, list[FieldSchema]] = {name: [] for name in oneof_order}
        for pf in resolved:
            if pf.oneof_name is not None:
                oneof_buckets[pf.oneof_name].append(pf)
            else:
                regular_fields.append(pf)

        oneofs = tuple(
            OneofSchema(name=o_name, fields=tuple(oneof_buckets[o_name]))
            for o_name in oneof_order
        )
        msg_schema = MessageSchema(
            name=msg_name,
            fields=tuple(regular_fields),
            oneofs=oneofs,
            reserved_numbers=reserved_numbers,
            reserved_names=reserved_names,
        )
        self._messages[msg_name] = msg_schema
        self._converted_models[schema] = msg_schema
        return msg_schema

    def _build_field_entries(
        self,
        model_name: str,
        field_name: str,
        annotation: Any,
        extra_metadata: Sequence[Any],
    ) -> tuple[list[_PendingField], str | None]:
        core_type, outer_pfs, outer_pts = _unwrap_annotated(annotation, extra_metadata)
        origin = get_origin(core_type)

        if _is_union_origin(origin):
            args = get_args(core_type)
            has_none = any(a is type(None) for a in args)
            non_none = [a for a in args if a is not type(None)]
            if not non_none:
                raise ValueError(
                    f"Field '{field_name}' on '{model_name}' cannot be bare NoneType"
                )
            if len(non_none) == 1:
                inner_type, inner_pfs, inner_pts = _unwrap_annotated(non_none[0])
                pfs = outer_pfs + inner_pfs
                pts = outer_pts + inner_pts
                pf = self._single_proto_field(model_name, field_name, pfs)
                return [
                    self._build_single_field(
                        field_name,
                        inner_type,
                        pts,
                        explicit_number=pf.number if pf else None,
                        allow_optional=has_none,
                    )
                ], None

            # Real oneof (2+ non-None union branches)
            if outer_pfs:
                raise ValueError(
                    f"ProtoField cannot be placed on outer Union/oneof field '{field_name}' on '{model_name}'; place ProtoField on each Union branch"
                )
            if outer_pts:
                raise ValueError(
                    f"ProtoTag cannot be placed on outer Union/oneof field '{field_name}' on '{model_name}'"
                )
            branches = self._build_oneof_branches(model_name, field_name, non_none)
            return branches, field_name

        pf = self._single_proto_field(model_name, field_name, outer_pfs)
        return [
            self._build_single_field(
                field_name,
                core_type,
                outer_pts,
                explicit_number=pf.number if pf else None,
                allow_optional=False,
            )
        ], None

    def _single_proto_field(
        self, model_name: str, field_name: str, pfs: list[ProtoField]
    ) -> ProtoField | None:
        if len(pfs) > 1:
            raise ValueError(
                f"Field '{field_name}' on '{model_name}' has multiple ProtoField annotations"
            )
        return pfs[0] if pfs else None

    def _build_oneof_branches(
        self, model_name: str, field_name: str, branches: list[Any]
    ) -> list[_PendingField]:
        result: list[_PendingField] = []
        seen_names: set[str] = set()
        seen_proto_types: set[str] = set()

        for branch_expr in branches:
            b_type, b_pfs, b_pts = _unwrap_annotated(branch_expr)
            pf = self._single_proto_field(model_name, field_name, b_pfs)
            b_origin = get_origin(b_type)

            if _is_union_origin(b_origin):
                raise ValueError(
                    f"Nested Union in oneof field '{field_name}' on '{model_name}' is not supported"
                )
            if _is_sequence_type(b_origin) or _is_dict_type(b_origin):
                raise ValueError(
                    f"Protobuf oneof field '{field_name}' on '{model_name}' does not support repeated or map fields"
                )

            kind, proto_type, package = self._resolve_leaf_type(b_type, b_pts)
            if proto_type in seen_proto_types:
                raise ValueError(
                    f"Duplicate protobuf type '{proto_type}' in oneof field '{field_name}' on '{model_name}'"
                )
            seen_proto_types.add(proto_type)

            if pf is not None and pf.name is not None:
                branch_name = pf.name
            else:
                leaf = proto_type.rsplit(".", 1)[-1]
                branch_name = f"{field_name}_{camel_to_snake(leaf)}"

            if branch_name in seen_names:
                raise ValueError(
                    f"Duplicate branch name '{branch_name}' in oneof field '{field_name}' on '{model_name}'"
                )
            seen_names.add(branch_name)

            result.append(
                _PendingField(
                    name=branch_name,
                    proto_type=proto_type,
                    kind=kind,
                    explicit_number=pf.number if pf else None,
                    optional=False,
                    package=package,
                    oneof_name=field_name,
                )
            )
        return result

    def _build_single_field(
        self,
        field_name: str,
        core_type: Any,
        proto_tags: list[ProtoTag],
        *,
        explicit_number: int | None,
        allow_optional: bool,
    ) -> _PendingField:
        origin = get_origin(core_type)
        args = get_args(core_type)

        # If a ProtoTag is explicitly attached (e.g. Timestamp or custom ProtoTag),
        # prefer it over container inspection unless it's a container without tag.
        if not proto_tags and _is_sequence_type(origin):
            if not args:
                raise ValueError(
                    f"Repeated field '{field_name}' must specify an element type"
                )
            elem_type, elem_pfs, elem_pts = _unwrap_annotated(args[0])
            if elem_pfs:
                raise ValueError(
                    f"ProtoField cannot be placed inside repeated element type of '{field_name}'"
                )
            elem_origin = get_origin(elem_type)
            if _is_sequence_type(elem_origin) or _is_dict_type(elem_origin):
                raise ValueError(
                    f"Protobuf repeated field '{field_name}' cannot contain nested repeated or map types"
                )
            if _is_union_origin(elem_origin):
                raise ValueError(
                    f"Protobuf repeated field '{field_name}' cannot contain Union types"
                )
            elem_kind, elem_proto_type, elem_pkg = self._resolve_leaf_type(
                elem_type, elem_pts
            )
            return _PendingField(
                name=field_name,
                proto_type=elem_proto_type,
                kind="repeated",
                explicit_number=explicit_number,
                optional=False,
                element_kind=elem_kind,
                package=elem_pkg,
            )

        if not proto_tags and _is_dict_type(origin):
            if len(args) != 2:
                raise ValueError(
                    f"Map field '{field_name}' must specify key and value types"
                )
            key_type, key_pfs, key_pts = _unwrap_annotated(args[0])
            val_type, val_pfs, val_pts = _unwrap_annotated(args[1])
            if key_pfs or val_pfs:
                raise ValueError(
                    f"ProtoField cannot be placed inside map key/value types of '{field_name}'"
                )
            key_kind, key_proto_type, _ = self._resolve_leaf_type(key_type, key_pts)
            if key_kind != "scalar" or key_proto_type not in VALID_MAP_KEY_TYPES:
                raise ValueError(
                    f"Invalid protobuf map key type '{key_proto_type}' on field '{field_name}'"
                )
            val_origin = get_origin(val_type)
            if (
                _is_sequence_type(val_origin)
                or _is_dict_type(val_origin)
                or _is_union_origin(val_origin)
            ):
                raise ValueError(
                    f"Protobuf map field '{field_name}' cannot have repeated, map, or Union values"
                )
            val_kind, val_proto_type, val_pkg = self._resolve_leaf_type(
                val_type, val_pts
            )
            return _PendingField(
                name=field_name,
                proto_type=val_proto_type,
                kind="map",
                explicit_number=explicit_number,
                optional=False,
                map_key_type=key_proto_type,
                map_value_kind=val_kind,
                map_value_type=val_proto_type,
                package=val_pkg,
            )

        kind, proto_type, package = self._resolve_leaf_type(core_type, proto_tags)
        return _PendingField(
            name=field_name,
            proto_type=proto_type,
            kind=kind,
            explicit_number=explicit_number,
            optional=allow_optional,
            package=package,
        )

    def _resolve_leaf_type(
        self, type_: Any, proto_tags: list[ProtoTag]
    ) -> tuple[Literal["scalar", "message", "enum"], str, str]:
        if proto_tags:
            tag = proto_tags[-1]
            self._add_dependency(tag.package)
            kind: Literal["scalar", "message", "enum"] = (
                "scalar" if tag.name in PROTO_SCALAR_TYPES else "message"
            )
            return kind, tag.name, tag.package

        if isinstance(type_, str):
            kind = "scalar" if type_ in PROTO_SCALAR_TYPES else "message"
            return kind, type_, ""

        if type_ in self._type_mapping:
            tag = self._type_mapping[type_]
            self._add_dependency(tag.package)
            kind = "scalar" if tag.name in PROTO_SCALAR_TYPES else "message"
            return kind, tag.name, tag.package

        origin = get_origin(type_)
        if origin is None and isinstance(type_, type):
            if issubclass(type_, BaseModel):
                msg = self.convert_message(type_)
                return "message", msg.name, ""
            if issubclass(type_, IntEnum):
                enum_schema = self.convert_enum(type_)
                return "enum", enum_schema.name, ""

        raise ValueError(f"Unsupported type: {type_!r}")

    def _resolve_numbers_and_validate(
        self,
        model_name: str,
        entries: list[_PendingField],
        reserved_numbers: tuple[int | tuple[int, int], ...],
        reserved_names: set[str],
    ) -> list[FieldSchema]:
        seen_names: set[str] = set()
        for entry in entries:
            if entry.name in reserved_names:
                raise ValueError(
                    f"Field name '{entry.name}' is reserved on model '{model_name}'"
                )
            if entry.name in seen_names:
                raise ValueError(
                    f"Duplicate protobuf field name '{entry.name}' on model '{model_name}'"
                )
            seen_names.add(entry.name)

        total = len(entries)
        numbered_count = sum(1 for e in entries if e.explicit_number is not None)

        if self.strict_field_numbers and numbered_count < total:
            raise ValueError(
                f"Model '{model_name}' is missing explicit ProtoField numbers (strict_field_numbers=True)"
            )
        if 0 < numbered_count < total:
            raise ValueError(
                f"Model '{model_name}' mixes explicit ProtoField numbers with unnumbered fields"
            )

        assigned_numbers: list[int] = []
        if numbered_count == total:
            seen_nums: set[int] = set()
            for entry in entries:
                assert entry.explicit_number is not None
                num = entry.explicit_number
                if num in seen_nums:
                    raise ValueError(
                        f"Duplicate field number {num} on model '{model_name}'"
                    )
                if _is_number_reserved(num, reserved_numbers):
                    raise ValueError(
                        f"Field number {num} is reserved on model '{model_name}'"
                    )
                seen_nums.add(num)
                assigned_numbers.append(num)
        else:
            next_num = 1
            for _ in entries:
                while _is_number_reserved(next_num, reserved_numbers) or (
                    _IMPL_RESERVED_START <= next_num <= _IMPL_RESERVED_END
                ):
                    next_num += 1
                if next_num > _MAX_FIELD_NUMBER:
                    raise ValueError(
                        f"Model '{model_name}' exceeds maximum protobuf field number {_MAX_FIELD_NUMBER}"
                    )
                assigned_numbers.append(next_num)
                next_num += 1

        return [
            FieldSchema(
                name=entry.name,
                number=num,
                proto_type=entry.proto_type,
                kind=entry.kind,
                optional=entry.optional,
                map_key_type=entry.map_key_type,
                map_value_kind=entry.map_value_kind,
                map_value_type=entry.map_value_type,
                element_kind=entry.element_kind,
                package=entry.package,
                oneof_name=entry.oneof_name,
            )
            for entry, num in zip(entries, assigned_numbers)
        ]

    def _process_service(self, service: "Service") -> None:
        methods: list[MethodSchema] = []
        for name, method in service.methods.items():
            req_msg = self.convert_message(method.request_model or Empty)
            resp_msg = self.convert_message(method.response_model or Empty)
            methods.append(
                MethodSchema(
                    name=name,
                    input_type=req_msg.name,
                    output_type=resp_msg.name,
                    client_streaming=method.is_request_iterable,
                    server_streaming=method.is_response_iterable,
                )
            )
        self._service_schemas.append(
            ServiceSchema(name=service.name, methods=tuple(methods))
        )

    def build(self) -> FileSchema:
        for service in self._services:
            self._process_service(service)
        self._services.clear()
        return FileSchema(
            name=self.file_name,
            package=self.package,
            dependencies=tuple(sorted(self._dependencies)),
            enums=dict(self._enums),
            messages=dict(self._messages),
            services=tuple(self._service_schemas),
        )
