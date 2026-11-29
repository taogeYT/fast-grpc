# -*- coding: utf-8 -*-
import ast
import importlib.util
from datetime import datetime
from enum import IntEnum
from typing import Annotated, AsyncIterator
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from fast_grpc.client import BaseAsyncClient, BaseSyncClient
from fast_grpc.client_gen import ClientGenerator
from fast_grpc.schema import SchemaBuilder
from fast_grpc.service import Service
from fast_grpc.types import ProtoField, Timestamp


def _exec_generated(code: str) -> dict[str, object]:
    compiled = compile(code, "<generated_client>", "exec")
    ns: dict[str, object] = {}
    exec(compiled, ns)
    return ns


def test_client_gen_enum_wire_numbers_and_safe_identifiers(tmp_path):
    proto_file = tmp_path / "enums.proto"
    proto_file.write_text(
        'syntax = "proto3";\n'
        "package enumtest;\n"
        "enum Code {\n"
        "    CODE_OK = 0;\n"
        "    CODE_NOT_FOUND = 404;\n"
        "    CODE_INTERNAL = 500;\n"
        "}\n"
        "enum Status {\n"
        "    option allow_alias = true;\n"
        "    STATUS = 0;\n"
        "    STATUS_404 = 404;\n"
        "    STATUS_class = 1;\n"
        "    STATUS_from = 2;\n"
        "    STATUS_OK = 3;\n"
        "    OK = 3;\n"
        "}\n"
        "message Req {\n"
        "    Code code = 1;\n"
        "    Status status = 2;\n"
        "}\n"
        "message Resp {\n"
        "    Code code = 1;\n"
        "}\n"
        "service EnumSvc {\n"
        "    rpc Check(Req) returns (Resp);\n"
        "}\n"
    )
    code = ClientGenerator.from_proto(proto_file).render(is_async=True)
    ns = _exec_generated(code)

    Code = ns["Code"]
    assert issubclass(Code, IntEnum)
    assert Code.OK == 0
    assert Code.NOT_FOUND == 404
    assert Code.INTERNAL == 500

    Status = ns["Status"]
    assert issubclass(Status, IntEnum)
    assert Status.STATUS == 0
    assert Status.STATUS_404 == 404
    assert Status.STATUS_class == 1
    assert Status.STATUS_from == 2
    assert Status.STATUS_OK == 3
    assert Status.OK == 3
    assert [m.name for m in Status] == ["STATUS", "STATUS_404", "STATUS_class", "STATUS_from", "STATUS_OK"]

    # Also verify via FileSchema with distinct values STATUS_OK = 2, OK = 3
    class CollidingStatus(IntEnum):
        STATUS = 0
        STATUS_OK = 2
        OK = 3

    class CollReq(BaseModel):
        s: Annotated[CollidingStatus, ProtoField(1)]

    srv = Service("CollSvc", "coll.proto")

    @srv.unary_unary()
    async def check(req: CollReq) -> CollReq:
        return req

    schema = SchemaBuilder("coll", file_name="coll.proto").add_service(srv).build()
    coll_code = ClientGenerator.from_file_schema(schema).render(is_async=True)
    coll_ns = _exec_generated(coll_code)
    GenStatus = coll_ns["CollidingStatus"]
    assert GenStatus.STATUS == 0
    assert GenStatus.STATUS_OK == 2
    assert GenStatus.OK == 3


def test_client_gen_nested_messages_timestamp_optional_oneof_recursive(tmp_path):
    proto_file = tmp_path / "rich.proto"
    proto_file.write_text(
        'syntax = "proto3";\n'
        "package pkg;\n"
        'import "google/protobuf/timestamp.proto";\n'
        "message Outer {\n"
        "    message Inner {\n"
        "        message Deep {\n"
        "            string val = 1;\n"
        "        }\n"
        "        Deep deep = 1;\n"
        "    }\n"
        "    Inner inner = 1;\n"
        "}\n"
        "message Node {\n"
        "    string name = 1;\n"
        "    repeated Node children = 2;\n"
        "    optional Node parent = 3;\n"
        "}\n"
        "message RichMsg {\n"
        "    Outer.Inner.Deep deep = 1;\n"
        "    google.protobuf.Timestamp created_at = 2;\n"
        "    optional string note = 3;\n"
        "    oneof payload {\n"
        "        Outer.Inner inner_val = 4;\n"
        "        int32 num_val = 5;\n"
        "    }\n"
        "    oneof identity {\n"
        "        string email = 6;\n"
        "        string username = 7;\n"
        "    }\n"
        "    Node root = 8;\n"
        "    map<string, int32> scores = 9;\n"
        "}\n"
        "service RichSvc {\n"
        "    rpc Process(RichMsg) returns (RichMsg);\n"
        "}\n"
    )
    code = ClientGenerator.from_proto(proto_file).render(is_async=True)
    assert '_get_message_class("pkg.Outer.Inner.Deep")' in code or "pkg.RichMsg" in code
    assert "pb2." not in code
    assert "google_protobuf_Timestamp" not in code

    ns = _exec_generated(code)
    Deep = ns["Outer_Inner_Deep"]
    Inner = ns["Outer_Inner"]
    Node = ns["Node"]
    RichMsg = ns["RichMsg"]

    # Ensure model_fields and runtime construction work cleanly
    assert "note" in RichMsg.model_fields
    assert "payload" in RichMsg.model_fields
    # Duplicate-type oneof falls back to flat optional fields
    assert "email" in RichMsg.model_fields
    assert "username" in RichMsg.model_fields
    assert "identity" not in RichMsg.model_fields

    now = datetime(2026, 11, 30, 1, 0, 0)
    node = Node(name="root", children=[Node(name="child")])
    msg = RichMsg(
        deep=Deep(val="d"),
        created_at=now,
        note=None,
        payload=Inner(deep=Deep(val="inner")),
        email="a@b.com",
        root=node,
        scores={"k": 1},
    )
    assert msg.created_at == now
    assert msg.deep.val == "d"
    assert msg.root.children[0].name == "child"


def test_client_gen_all_four_rpc_modes_async_and_sync(tmp_path):
    proto_file = tmp_path / "modes.proto"
    proto_file.write_text(
        'syntax = "proto3";\n'
        "package modes;\n"
        "message Req { string x = 1; }\n"
        "message Resp { string y = 1; }\n"
        "service ModeSvc {\n"
        "    rpc UU(Req) returns (Resp);\n"
        "    rpc US(Req) returns (stream Resp);\n"
        "    rpc SU(stream Req) returns (Resp);\n"
        "    rpc SS(stream Req) returns (stream Resp);\n"
        "}\n"
    )

    async_code = ClientGenerator.from_proto(proto_file).render(is_async=True)
    assert "BaseAsyncClient" in async_code
    assert "AsyncIterable" in async_code
    assert "AsyncIterator" in async_code
    assert "self._unary_unary(" in async_code
    assert "self._unary_stream(" in async_code
    assert "self._stream_unary(" in async_code
    assert "self._stream_stream(" in async_code
    async_ns = _exec_generated(async_code)
    async_client = async_ns["ModeSvcClient"]("127.0.0.1:50051")
    assert isinstance(async_client, BaseAsyncClient)

    sync_code = ClientGenerator.from_proto(proto_file).render(is_async=False)
    assert "BaseSyncClient" in sync_code
    assert "AsyncIterable" not in sync_code
    assert "AsyncIterator" not in sync_code
    assert "yield from self._unary_stream(" in sync_code
    assert "yield from self._stream_stream(" in sync_code
    sync_ns = _exec_generated(sync_code)
    sync_client = sync_ns["ModeSvcClient"]("127.0.0.1:50051")
    assert isinstance(sync_client, BaseSyncClient)


def test_client_gen_from_file_schema_zero_protoc():
    class Item(BaseModel):
        id: Annotated[int, ProtoField(1)]
        created_at: Annotated[Timestamp, ProtoField(2)]

    class BatchReq(BaseModel):
        items: Annotated[list[Item], ProtoField(1)] = []

    srv = Service("BatchSvc", "batch.proto")

    @srv.stream_stream()
    async def echo(reqs: AsyncIterator[BatchReq]) -> AsyncIterator[BatchReq]:
        async for r in reqs:
            yield r

    schema = SchemaBuilder("batch", file_name="batch.proto").add_service(srv).build()
    with patch("subprocess.run", side_effect=AssertionError("protoc must not be called")):
        code = ClientGenerator.from_file_schema(schema).render(is_async=True)

    ns = _exec_generated(code)
    client = ns["BatchSvcClient"]()
    assert isinstance(client, BaseAsyncClient)
    req = ns["BatchReq"](items=[ns["Item"](id=1, created_at=datetime(2026, 1, 1))])
    assert req.items[0].id == 1


def test_client_gen_minimal_imports_and_valid_syntax():
    class PingReq(BaseModel):
        msg: Annotated[str, ProtoField(1)] = ""

    class PingResp(BaseModel):
        reply: Annotated[str, ProtoField(1)] = ""

    srv = Service("PingSvc", "ping.proto")

    @srv.unary_unary()
    async def ping(req: PingReq) -> PingResp:
        return PingResp(reply=req.msg)

    schema = SchemaBuilder("ping", file_name="ping.proto").add_service(srv).build()
    code = ClientGenerator.from_file_schema(schema).render(is_async=True)
    compile(code, "<gen>", "exec")

    tree = ast.parse(code)
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)

    for unused in ("IntEnum", "datetime", "Field", "AsyncIterable", "AsyncIterator", "Iterable", "Iterator"):
        assert unused not in imported_names


def test_client_gen_from_proto_missing_grpc_tools_raises_import_error(tmp_path):
    proto_file = tmp_path / "a.proto"
    proto_file.write_text('syntax = "proto3"; package a; message M { string s = 1; }\n')

    with patch.object(importlib.util, "find_spec", return_value=None):
        with pytest.raises(ImportError, match="grpcio-tools"):
            ClientGenerator.from_proto(proto_file)
