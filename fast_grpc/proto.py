# -*- coding: utf-8 -*-
from enum import IntEnum
from pathlib import Path
from typing import Any, Type

import grpc
from google.protobuf.descriptor import (
    Descriptor,
    EnumDescriptor,
    FieldDescriptor,
    ServiceDescriptor,
)
from jinja2 import Template
from pydantic import BaseModel, Field

from fast_grpc.schema import (
    EnumSchema,
    FieldSchema,
    FileSchema,
    MessageSchema,
    SchemaBuilder,
    generate_type_name,
)
from fast_grpc.service import MethodMode, Service
from fast_grpc.types import ProtoTag
from fast_grpc.utils import camel_to_snake, protoc_compile

PROTO_TEMPLATE = """
syntax = "proto3";

package {{ proto_define.package }};
{% for depend in proto_define.dependencies %}
{%- if depend %}
import "{{ depend }}";
{%- endif %}
{%- endfor %}
{% for enum in proto_define.enums.values() %}
enum {{ enum.name }} {
    {% for field in enum.fields -%}
    {{ field.name }} = {{ field.index }};
    {%- if not loop.last %}
    {% endif %}
    {%- endfor %}
}
{% endfor %}
{% for message in proto_define.messages.values() %}
message {{ message.name }} {
    {% for field in message.fields -%}
    {{ field.type }} {{ field.name }} = {{ field.index }};
    {%- if not loop.last %}
    {% endif %}
    {%- endfor %}
}
{% endfor %}
{% for service in proto_define.services %}
service {{ service.name }} {
    {% for method in service.methods -%}
    rpc {{ method.name }}({{ method.request }}) returns ({{ method.response }});
    {%- if not loop.last %}
    {% endif %}
    {%- endfor %}
}
{% endfor %}
"""
PYTHON_TEMPLATE = """
import grpc
from enum import IntEnum
from pydantic import BaseModel
from fast_grpc.utils import message_to_pydantic, pydantic_to_message

pb2, pb2_grpc = grpc.protos_and_services("{{ proto_define.package }}")
{% for enum in proto_define.enums.values() %}
class {{ enum.name }}(IntEnum):
    {%- for field in enum.fields %}
    {{ field.name }} = {{ field.index }}
    {%- endfor %}
{% endfor %}
{% for message in proto_define.messages.values() %}
class {{ message.name }}(BaseModel):
    {%- if message.fields %}
    {%- for field in message.fields %}
    {{ field.name }}: {{ field.type }}
    {%- endfor %}
    {% else %}
    pass
    {%- endif %}
{% endfor %}{% for service in proto_define.services %}
class {{ service.name }}Client:
    def __init__(self, target: str="127.0.0.1:50051"):
        self.target = target
    {% for method in service.methods %}{% if not proto_define.is_async %}
    def {{ method.name }}(self, request: {{ method.request }}) -> {{ method.response }}:
        with grpc.insecure_channel(self.target) as channel:
            client = pb2_grpc.{{ service.name }}Stub(channel)
            response = client.{{ method.name }}(pydantic_to_message(request, pb2.{{ method.request }}))
            return message_to_pydantic(response, {{ method.response }})
    {% else %}
    async def {{ method.name }}(self, request: {{ method.request }}) -> {{ method.response }}:
        async with grpc.aio.insecure_channel(self.target) as channel:
            client = pb2_grpc.{{ service.name }}Stub(channel)
            response = await client.{{ method.name }}(pydantic_to_message(request, pb2.{{ method.request }}))
            return message_to_pydantic(response, {{ method.response }})
    {% endif %}{% endfor %}{% endfor %}
"""


class ClientProtoField(BaseModel):
    name: str
    index: int
    type: str = ""

    @property
    def proto_string(self) -> str:
        return f"{self.type} {self.name} = {self.index}".strip()


class ProtoStruct(BaseModel):
    name: str
    fields: list[ClientProtoField]


class ProtoMethod(BaseModel):
    name: str
    request: str
    response: str
    mode: MethodMode = MethodMode.UNARY_UNARY
    client_streaming: bool = False
    server_streaming: bool = False


class ProtoService(BaseModel):
    name: str
    methods: list[ProtoMethod]


class ProtoDefine(BaseModel):
    package: str
    services: list[ProtoService]
    messages: dict[Any, ProtoStruct]
    enums: dict[Any, ProtoStruct]
    dependencies: set[str] = Field(default_factory=set)
    is_async: bool = True

    def render(self, proto_template: str) -> str:
        template = Template(proto_template)
        return template.render(proto_define=self)

    def render_proto_file(self) -> str:
        return self.render(PROTO_TEMPLATE)

    def render_python_file(self, is_async: bool = False) -> str:
        self.is_async = is_async
        return self.render(PYTHON_TEMPLATE)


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


class ClientBuilder:
    def __init__(self, package: str):
        self._proto_define = ProtoDefine(
            package=package, services=[], messages={}, enums={}
        )
        self.pb2 = grpc.protos(self._proto_define.package)
        self._proto_package = self.pb2.DESCRIPTOR.package
        self._processed_messages: list[Any] = []
        self._processing_stack: set[Any] = set()

    def get_proto(self) -> ProtoDefine:
        for service in self.pb2.DESCRIPTOR.services_by_name.values():
            self.add_service(service)
        messages = {}
        for message in self._processed_messages:
            if message not in messages:
                messages[message] = self._proto_define.messages[message]
        self._proto_define.messages = messages
        return self._proto_define

    def add_service(self, service: ServiceDescriptor) -> "ClientBuilder":
        srv = ProtoService(name=service.name, methods=[])
        self._proto_define.services.append(srv)
        for name, method in service.methods_by_name.items():
            request = self.convert_message(method.input_type)
            response = self.convert_message(method.output_type)
            proto_method = ProtoMethod(
                name=name,
                request=request.name,
                response=response.name,
                client_streaming=method.client_streaming,
                server_streaming=method.server_streaming,
            )
            if method.client_streaming and method.server_streaming:
                proto_method.mode = MethodMode.STREAM_STREAM
            elif method.client_streaming:
                proto_method.mode = MethodMode.STREAM_UNARY
            elif method.server_streaming:
                proto_method.mode = MethodMode.UNARY_STREAM
            else:
                proto_method.mode = MethodMode.UNARY_UNARY
            srv.methods.append(proto_method)
        return self

    def _gen_class_name(self, name: str) -> str:
        return "_".join(name.removeprefix(f"{self._proto_package}.").split("."))

    def convert_message(self, message: Descriptor) -> ProtoStruct:
        if message in self._proto_define.messages:
            return self._proto_define.messages[message]
        name = self._gen_class_name(message.full_name)
        schema = ProtoStruct(name=name, fields=[])
        self._proto_define.messages[message] = schema
        self._processing_stack.add(message)
        for i, field in enumerate(message.fields):
            type_name = self._get_type_name(field)
            schema.fields.append(
                ClientProtoField(name=field.name, type=type_name, index=i)
            )
        self._processing_stack.remove(message)
        self._processed_messages.append(message)
        return schema

    def convert_enum(self, enum_meta: EnumDescriptor) -> ProtoStruct:
        if enum_meta in self._proto_define.enums:
            return self._proto_define.enums[enum_meta]
        name = self._gen_class_name(enum_meta.full_name)
        member_prefix = camel_to_snake(name).upper()
        enum_struct = ProtoStruct(
            name=name,
            fields=[
                ClientProtoField(
                    name=name.removeprefix(member_prefix).removeprefix("_"),
                    index=value.index,
                )
                for name, value in enum_meta.values_by_name.items()
            ],
        )
        self._proto_define.enums[enum_meta] = enum_struct
        return enum_struct

    def _get_type_name(self, field: FieldDescriptor) -> str:
        if field.message_type and field.message_type.GetOptions().map_entry:
            key_type = self._get_type_name(field.message_type.fields_by_name["key"])
            value_type = self._get_type_name(field.message_type.fields_by_name["value"])
            return f"dict[{key_type}, {value_type}]"

        def get_base_type() -> str:
            if field.type == FieldDescriptor.TYPE_MESSAGE:
                message = self.convert_message(field.message_type)
                if field.message_type in self._processing_stack:
                    return f"'{message.name}'"
                return message.name
            elif field.type == FieldDescriptor.TYPE_ENUM:
                struct = self.convert_enum(field.enum_type)
                return struct.name

            type_map = {
                FieldDescriptor.TYPE_DOUBLE: "float",
                FieldDescriptor.TYPE_FLOAT: "float",
                FieldDescriptor.TYPE_INT64: "int",
                FieldDescriptor.TYPE_UINT64: "int",
                FieldDescriptor.TYPE_INT32: "int",
                FieldDescriptor.TYPE_FIXED64: "int",
                FieldDescriptor.TYPE_FIXED32: "int",
                FieldDescriptor.TYPE_UINT32: "int",
                FieldDescriptor.TYPE_SFIXED32: "int",
                FieldDescriptor.TYPE_SFIXED64: "int",
                FieldDescriptor.TYPE_SINT32: "int",
                FieldDescriptor.TYPE_SINT64: "int",
                FieldDescriptor.TYPE_BOOL: "bool",
                FieldDescriptor.TYPE_STRING: "str",
                FieldDescriptor.TYPE_BYTES: "bytes",
            }

            if field.type in type_map:
                return type_map[field.type]

            raise ValueError(f"Unsupported field type: {field.type}")

        base_type = get_base_type()

        if field.label == FieldDescriptor.LABEL_REPEATED:
            return f"list[{base_type}]"

        return base_type


def proto_to_python_client(proto_path: str, is_async: bool = False) -> str:
    protoc_compile(Path(proto_path))
    builder = ClientBuilder(proto_path)
    proto_define = builder.get_proto()
    return proto_define.render_python_file(is_async)


__all__ = [
    "ClientBuilder",
    "ClientProtoField",
    "PROTO_TEMPLATE",
    "PYTHON_TEMPLATE",
    "ProtoBuilder",
    "ProtoDefine",
    "ProtoMethod",
    "ProtoService",
    "ProtoStruct",
    "generate_type_name",
    "proto_to_python_client",
    "render_proto_file",
]
