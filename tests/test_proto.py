from enum import IntEnum
from typing import Annotated, AsyncIterator, Optional, Union

import pytest
from pydantic import BaseModel

import fast_grpc.proto as proto_mod
from fast_grpc.client import BaseAsyncClient, BaseSyncClient
from fast_grpc.proto import (
    ClientBuilder,
    ProtoBuilder,
    generate_type_name,
    proto_to_python_client,
    render_proto_file,
)
from fast_grpc.schema import MessageSchema, SchemaBuilder
from fast_grpc.service import Service
from fast_grpc.types import ProtoField, ProtoTag, Timestamp, Uint64


class SimpleModel(BaseModel):
    name: str
    age: int


class StatusEnum(IntEnum):
    ACTIVE = 0
    INACTIVE = 1


class TestGenerateTypeName:
    def test_basemodel(self):
        assert generate_type_name(SimpleModel) == "SimpleModel"

    def test_int_enum(self):
        assert generate_type_name(StatusEnum) == "StatusEnum"

    def test_builtin_types(self):
        assert generate_type_name(str) == "Str"
        assert generate_type_name(int) == "Int"
        assert generate_type_name(bool) == "Bool"

    def test_unsupported_type_raises(self):
        with pytest.raises(ValueError, match="must be a type"):
            generate_type_name(Union[str, int])


def test_legacy_template_symbols_removed():
    for removed in (
        "PROTO_TEMPLATE",
        "PYTHON_TEMPLATE",
        "ProtoDefine",
        "ProtoStruct",
        "ProtoService",
        "ProtoMethod",
        "ClientProtoField",
    ):
        assert not hasattr(proto_mod, removed)


class TestProtoBuilderGetTypeName:
    def setup_method(self):
        self.builder = ProtoBuilder("test_package")

    def test_str_type(self):
        assert self.builder._get_type_name(str) == "string"

    def test_int_type(self):
        assert self.builder._get_type_name(int) == "int32"

    def test_float_type(self):
        assert self.builder._get_type_name(float) == "float"

    def test_bool_type(self):
        assert self.builder._get_type_name(bool) == "bool"

    def test_bytes_type(self):
        assert self.builder._get_type_name(bytes) == "bytes"

    def test_basemodel_type(self):
        result = self.builder._get_type_name(SimpleModel)
        assert result == "SimpleModel"

    def test_sequence_type(self):
        from typing import List
        result = self.builder._get_type_name(List[str])
        assert result == "repeated string"

    def test_dict_type(self):
        from typing import Dict
        result = self.builder._get_type_name(Dict[str, int])
        assert result == "map <string, int32>"

    def test_optional_type(self):
        result = self.builder._get_type_name(Optional[str])
        assert result == "string"

    def test_annotated_with_proto_tag(self):
        from typing import Annotated
        MyType = Annotated[int, ProtoTag("uint32")]
        result = self.builder._get_type_name(MyType)
        assert result == "uint32"

    def test_custom_type_mapping_does_not_mutate_global(self):
        from fast_grpc.types import PYTHON_TO_PROTOBUF_TYPES

        builder = ProtoBuilder("test", type_mapping={str: ProtoTag("custom_string")})
        assert builder._get_type_name(str) == "custom_string"
        assert PYTHON_TO_PROTOBUF_TYPES[str].name == "string"
        fresh = ProtoBuilder("other")
        assert fresh._get_type_name(str) == "string"

    def test_string_literal_passthrough(self):
        assert self.builder._get_type_name("int64") == "int64"


class TestProtoBuilderConvertMessage:
    def setup_method(self):
        from fast_grpc.types import PYTHON_TO_PROTOBUF_TYPES
        self.builder = ProtoBuilder("test_package", type_mapping=dict(PYTHON_TO_PROTOBUF_TYPES))

    def test_creates_message_schema_with_fields(self):
        result = self.builder.convert_message(SimpleModel)
        assert isinstance(result, MessageSchema)
        assert result.name == "SimpleModel"
        assert len(result.fields) == 2
        assert result.fields[0].name == "name"
        assert result.fields[0].proto_type == "string"
        assert result.fields[0].number == 1
        assert result.fields[1].name == "age"
        assert result.fields[1].proto_type == "int32"
        assert result.fields[1].number == 2

    def test_caches_message(self):
        first = self.builder.convert_message(SimpleModel)
        second = self.builder.convert_message(SimpleModel)
        assert first is second


def test_proto_to_python_client_and_client_builder_zero_stray_pb2(tmp_path):
    proto_file = tmp_path / "greet.proto"
    proto_file.write_text(
        'syntax = "proto3";\n'
        "package greet;\n"
        "message HelloReq { string name = 1; }\n"
        "message HelloResp { string msg = 1; }\n"
        "service Greeter {\n"
        "    rpc SayHello(HelloReq) returns (HelloResp);\n"
        "}\n"
    )

    sync_code = proto_to_python_client(proto_file, is_async=False)
    async_code = ClientBuilder(proto_file).render(is_async=True)

    # Zero stray *_pb2.py written next to proto_file
    assert sorted(p.name for p in tmp_path.iterdir()) == ["greet.proto"]

    sync_ns: dict[str, object] = {}
    exec(compile(sync_code, "<sync_client>", "exec"), sync_ns)
    assert isinstance(sync_ns["GreeterClient"](), BaseSyncClient)

    async_ns: dict[str, object] = {}
    exec(compile(async_code, "<async_client>", "exec"), async_ns)
    assert isinstance(async_ns["GreeterClient"](), BaseAsyncClient)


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

    file_schema = SchemaBuilder("demo", file_name="demo.proto").add_service(srv).build()
    text = render_proto_file(file_schema)
    assert file_schema.render_proto_file() == text
    assert 'syntax = "proto3";' in text
    assert 'import "google/protobuf/timestamp.proto";' in text
    assert "reserved 2, 5 to 7;" in text
    assert 'reserved "old_name";' in text
    assert "optional string note = 3;" in text
    assert "oneof body {" in text
    assert "map<string, int32> meta = 11;" in text
    assert "rpc chat(stream Req) returns (stream Req);" in text or "rpc Chat(stream Req) returns (stream Req);" in text
