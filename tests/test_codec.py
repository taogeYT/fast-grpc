from datetime import datetime, timezone
from enum import IntEnum
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from google.protobuf import descriptor_pool, message_factory
from pydantic import BaseModel

from fast_grpc.codec import dict_to_message, message_to_pydantic, pydantic_to_message
from fast_grpc.descriptor import register_file_schema
from fast_grpc.schema import SchemaBuilder
from fast_grpc.types import ProtoField, Timestamp


def _compile_cls(model_cls: type[BaseModel]):
    builder = SchemaBuilder("test_codec", file_name="test_codec.proto")
    msg_schema = builder.convert_message(model_cls)
    pool = descriptor_pool.DescriptorPool()
    fd = register_file_schema(pool, builder.build())
    return message_factory.GetMessageClass(fd.message_types_by_name[msg_schema.name])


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
        iso_dt=dt_naive,
        ts_naive=dt_naive,
        ts_aware=dt_aware,
        uid=uid,
        raw_ascii4=b"abcd",
        raw_bin=b"\x00\xff\xfe\x01",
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
        opt_inner: str | None = None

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
        restored_val = message_to_pydantic(pb, MixedOneof).flag_or_num
        assert restored_val == val
        assert type(restored_val) is type(val)

    pb_none = pydantic_to_message(MixedOneof(), cls)
    assert pb_none.WhichOneof("flag_or_num") is None
    assert pb_none.WhichOneof("body") is None
    assert message_to_pydantic(pb_none, MixedOneof) == MixedOneof()

    pb_alpha = pydantic_to_message(MixedOneof(body=Alpha(a="hi")), cls)
    assert pb_alpha.WhichOneof("body") == "body_alpha"
    assert message_to_pydantic(pb_alpha, MixedOneof).body == Alpha(a="hi")

    # Flat-field Pydantic model over same proto oneof (Pb2Service style)
    class FlatBody(BaseModel):
        body_alpha: Alpha | None = None
        body_beta: Beta | None = None

    assert message_to_pydantic(pb_alpha, FlatBody) == FlatBody(
        body_alpha=Alpha(a="hi"), body_beta=None
    )
    pb_flat = pydantic_to_message(FlatBody(body_beta=Beta(b=42)), cls)
    assert pb_flat.WhichOneof("body") == "body_beta"


def test_codec_maps_repeated_and_recursive_trees():
    class Item(BaseModel):
        title: str
        opt_tag: str | None = None

    class Node(BaseModel):
        name: str
        items: dict[str, Item] = {}
        counts: dict[str, int] = {}
        children: list["Node"] = []

    Node.model_rebuild()

    cls = _compile_cls(Node)
    tree = Node(
        name="r",
        items={"a": Item(title="t", opt_tag=None), "b": Item(title="u", opt_tag="ok")},
        counts={"x": 2},
        children=[Node(name="c")],
    )
    restored = message_to_pydantic(pydantic_to_message(tree, cls), Node)
    assert restored == tree


def test_dict_to_message_handles_bytes_datetime_and_nested():
    class Box(BaseModel):
        raw: Annotated[bytes, ProtoField(1)]
        ts: Annotated[Timestamp, ProtoField(2)]

    cls = _compile_cls(Box)
    dt = datetime(2026, 11, 29, 10, 0, 0)
    pb = dict_to_message({"raw": b"abcd", "ts": dt, "ignored_extra": 123}, cls)
    assert pb.raw == b"abcd"
    assert pb.ts.ToDatetime() == dt


def test_protobuf7_descriptor_without_label_attribute():
    from fast_grpc.codec import _is_map_field, _is_repeated_field

    class Box(BaseModel):
        tags: Annotated[list[str], ProtoField(1)] = []
        attrs: Annotated[dict[str, int], ProtoField(2)] = {}
        name: Annotated[str, ProtoField(3)] = ""

    cls = _compile_cls(Box)

    class _NoLabelDescriptor:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, item: str):
            if item == "label":
                raise AttributeError("FieldDescriptor has no attribute 'label'")
            return getattr(self._inner, item)

    tags_fd = _NoLabelDescriptor(cls.DESCRIPTOR.fields_by_name["tags"])
    attrs_fd = _NoLabelDescriptor(cls.DESCRIPTOR.fields_by_name["attrs"])
    name_fd = _NoLabelDescriptor(cls.DESCRIPTOR.fields_by_name["name"])

    assert _is_repeated_field(tags_fd) is True  # type: ignore[arg-type]
    assert _is_repeated_field(name_fd) is False  # type: ignore[arg-type]
    assert _is_map_field(attrs_fd) is True  # type: ignore[arg-type]
    assert _is_map_field(tags_fd) is False  # type: ignore[arg-type]

