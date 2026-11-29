from typing import Annotated

import pytest
from google.protobuf import descriptor_pool, message_factory
from pydantic import BaseModel

from fast_grpc.descriptor import (
    build_file_descriptor_proto,
    register_file_schema,
    seed_file_descriptor,
)
from fast_grpc.schema import FileSchema, SchemaBuilder
from fast_grpc.service import Service
from fast_grpc.types import ProtoField, Timestamp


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
    assert any(r.start == 2 and r.end == 3 for r in tree_dp.reserved_range)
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
        name="bad.proto",
        package="bad",
        dependencies=("nonexistent/foo.proto",),
        enums={},
        messages={},
        services=(),
    )
    with pytest.raises(ValueError, match="nonexistent/foo.proto"):
        register_file_schema(descriptor_pool.DescriptorPool(), bad)


def test_seed_file_descriptor_is_idempotent():
    from google.protobuf import timestamp_pb2

    pool = descriptor_pool.DescriptorPool()
    seed_file_descriptor(pool, timestamp_pb2.DESCRIPTOR)
    seed_file_descriptor(pool, timestamp_pb2.DESCRIPTOR)
    fd = pool.FindFileByName("google/protobuf/timestamp.proto")
    assert fd.name == "google/protobuf/timestamp.proto"
