from enum import IntEnum
from typing import Annotated, Generic, Optional, TypeVar, Union

import pytest
from pydantic import BaseModel

from fast_grpc.schema import FileSchema, SchemaBuilder, generate_type_name
from fast_grpc.service import Service
from fast_grpc.types import Int32, ProtoField, ProtoTag, Timestamp, Uint64


def test_generate_type_name_handles_generics():
    T = TypeVar("T")

    class User(BaseModel):
        name: str

    class Resp(BaseModel, Generic[T]):
        data: T

    assert generate_type_name(list[User]) == "UserList"
    assert generate_type_name(dict[str, User]) == "StrUserDict"
    assert generate_type_name(Resp[list[User]]) == "UserListResp"
    assert generate_type_name(Resp[User]) == "UserResp"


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
        payload: Annotated[TextMsg, ProtoField(9)] | Annotated[
            ImgMsg, ProtoField(10, name="img")
        ]

    builder = SchemaBuilder("users", strict_field_numbers=True)
    msg = builder.convert_message(User)
    by_name = {f.name: f for f in msg.fields}
    assert by_name["id"].number == 1 and by_name["id"].proto_type == "uint64"
    assert by_name["email"].number == 3 and by_name["email"].optional is True
    assert by_name["bio"].number == 4 and by_name["bio"].optional is True
    assert (
        by_name["created_at"].number == 8
        and by_name["created_at"].proto_type == "google.protobuf.Timestamp"
    )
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


def test_invalid_reserved_declarations():
    class BadRange(BaseModel):
        __proto_reserved__ = ((5, 3),)
        a: str

    with pytest.raises(ValueError, match="reserved"):
        SchemaBuilder("p").convert_message(BadRange)

    class BadString(BaseModel):
        __proto_reserved__ = "not_a_sequence_of_entries"
        a: str

    with pytest.raises(ValueError, match="reserved"):
        SchemaBuilder("p").convert_message(BadString)

    class BadBool(BaseModel):
        __proto_reserved__ = (True,)
        a: str

    with pytest.raises(ValueError, match="reserved"):
        SchemaBuilder("p").convert_message(BadBool)


def test_unnumbered_auto_assignment_skips_reserved():
    class Auto(BaseModel):
        __proto_reserved__ = (1, (3, 4), (18999, 18999))
        a: str
        b: int

    msg = SchemaBuilder("p").convert_message(Auto)
    assert [f.number for f in msg.fields] == [2, 5]


def test_unnumbered_auto_assignment_skips_protobuf_impl_range():
    reserved = ((1, 18999),)

    class Jump(BaseModel):
        __proto_reserved__ = reserved
        a: str

    msg = SchemaBuilder("p").convert_message(Jump)
    assert msg.fields[0].number == 20000


def test_recursive_self_referential_model():
    class Node(BaseModel):
        value: str
        children: list["Node"] = []
        parent: "Node | None" = None

    Node.model_rebuild()
    builder = SchemaBuilder("tree")
    msg = builder.convert_message(Node)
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


def test_build_service_schema_and_custom_type_mapping_isolation():
    from fast_grpc.types import PYTHON_TO_PROTOBUF_TYPES

    class Ping(BaseModel):
        msg: Annotated[str, ProtoField(1)]

    srv = Service("Echo", "echo.proto")

    @srv.unary_stream()
    async def watch(req: Ping):
        yield req

    builder = SchemaBuilder(
        "echo",
        file_name="echo.proto",
        type_mapping={str: ProtoTag("string")},
    )
    file_schema = builder.add_service(srv).build()
    assert isinstance(file_schema, FileSchema)
    assert file_schema.name == "echo.proto"
    assert file_schema.package == "echo"
    assert len(file_schema.services) == 1
    assert file_schema.services[0].methods[0].server_streaming is True
    assert PYTHON_TO_PROTOBUF_TYPES[str].name == "string"
