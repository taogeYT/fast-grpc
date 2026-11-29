# -*- coding: utf-8 -*-
from collections.abc import Sequence
from enum import IntEnum
from pathlib import Path
from typing import Any, Type

from google.protobuf import descriptor_pb2
from google.protobuf.descriptor import FileDescriptor
from pydantic import BaseModel

from fast_grpc.client_gen import ClientGenerator
from fast_grpc.schema import (
    EnumSchema,
    FieldSchema,
    FileSchema,
    MessageSchema,
    SchemaBuilder,
    generate_type_name,
)
from fast_grpc.service import Service
from fast_grpc.types import ProtoTag


def _render_field_line(field: FieldSchema) -> str:
    if field.kind == "map":
        return f"    map<{field.map_key_type}, {field.map_value_type}> {field.name} = {field.number};"
    if field.kind == "repeated":
        return f"    repeated {field.proto_type} {field.name} = {field.number};"
    prefix = "optional " if field.optional else ""
    return f"    {prefix}{field.proto_type} {field.name} = {field.number};"


def _render_message_block(msg: MessageSchema) -> list[str]:
    lines = [f"message {msg.name} {{"]
    if msg.reserved_numbers:
        parts = [
            str(entry) if isinstance(entry, int) else f"{entry[0]} to {entry[1]}"
            for entry in msg.reserved_numbers
        ]
        lines.append(f"    reserved {', '.join(parts)};")
    if msg.reserved_names:
        quoted = ", ".join(f'"{name}"' for name in msg.reserved_names)
        lines.append(f"    reserved {quoted};")
    for field in msg.fields:
        lines.append(_render_field_line(field))
    for oneof in msg.oneofs:
        lines.append(f"    oneof {oneof.name} {{")
        for bf in oneof.fields:
            lines.append(f"        {bf.proto_type} {bf.name} = {bf.number};")
        lines.append("    }")
    lines.append("}")
    return lines


def render_proto_file(file_schema: FileSchema) -> str:
    """Render a FileSchema IR into deterministic proto3 syntax text."""
    lines: list[str] = ['syntax = "proto3";']
    if file_schema.package:
        lines.extend(["", f"package {file_schema.package};"])
    if file_schema.dependencies:
        lines.append("")
        for dep in file_schema.dependencies:
            lines.append(f'import "{dep}";')

    for enum_schema in file_schema.enums.values():
        lines.append("")
        lines.append(f"enum {enum_schema.name} {{")
        for val in enum_schema.values:
            lines.append(f"    {val.name} = {val.number};")
        lines.append("}")

    for msg_schema in file_schema.messages.values():
        lines.append("")
        lines.extend(_render_message_block(msg_schema))

    for svc_schema in file_schema.services:
        lines.append("")
        lines.append(f"service {svc_schema.name} {{")
        for method in svc_schema.methods:
            req = (
                f"stream {method.input_type}"
                if method.client_streaming
                else method.input_type
            )
            resp = (
                f"stream {method.output_type}"
                if method.server_streaming
                else method.output_type
            )
            lines.append(f"    rpc {method.name}({req}) returns ({resp});")
        lines.append("}")

    return "\n".join(lines) + "\n"


class ProtoBuilder:
    """Compatibility facade delegating schema construction to SchemaBuilder."""

    def __init__(
        self,
        package: str,
        type_mapping: dict[type, ProtoTag] | None = None,
        *,
        file_name: str | None = None,
        strict_field_numbers: bool = False,
    ):
        self._schema_builder = SchemaBuilder(
            package,
            file_name=file_name,
            type_mapping=type_mapping,
            strict_field_numbers=strict_field_numbers,
        )

    def add_service(self, service: Service) -> "ProtoBuilder":
        self._schema_builder.add_service(service)
        return self

    def get_proto(self) -> FileSchema:
        return self._schema_builder.build()

    def convert_message(self, schema: Type[BaseModel]) -> MessageSchema:
        return self._schema_builder.convert_message(schema)

    def convert_enum(self, schema: Type[IntEnum]) -> EnumSchema:
        return self._schema_builder.convert_enum(schema)

    def _get_type_name(self, type_: Any) -> str:
        if isinstance(type_, str):
            return type_
        entries, _ = self._schema_builder._build_field_entries(
            "ProtoBuilder", "field", type_, ()
        )
        entry = entries[0]
        if entry.kind == "repeated":
            return f"repeated {entry.proto_type}"
        if entry.kind == "map":
            return f"map <{entry.map_key_type}, {entry.map_value_type}>"
        return entry.proto_type


class ClientBuilder(ClientGenerator):
    """Compatibility facade wrapping ClientGenerator."""

    def __init__(
        self,
        proto_or_descriptor: str | Path | FileDescriptor,
        *,
        proto_paths: Sequence[str | Path] = (),
        file_descriptor_set: descriptor_pb2.FileDescriptorSet | None = None,
    ) -> None:
        if isinstance(proto_or_descriptor, FileDescriptor):
            super().__init__(
                proto_or_descriptor,
                file_descriptor_set=file_descriptor_set,
            )
            return
        gen = ClientGenerator.from_proto(proto_or_descriptor, proto_paths=proto_paths)
        super().__init__(
            gen.file_descriptor,
            file_descriptor_set=gen.file_descriptor_set,
        )


def proto_to_python_client(
    proto_path: str | Path,
    is_async: bool = False,
    *,
    proto_paths: Sequence[str | Path] = (),
) -> str:
    """Compile a .proto file into a self-contained single-file Python gRPC client."""
    return ClientGenerator.from_proto(proto_path, proto_paths=proto_paths).render(
        is_async=is_async
    )


__all__ = [
    "ClientBuilder",
    "ProtoBuilder",
    "generate_type_name",
    "proto_to_python_client",
    "render_proto_file",
]
