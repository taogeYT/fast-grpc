# -*- coding: utf-8 -*-
import re
from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, Field

_PROTO_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_FIELD_NUMBER = 536_870_911
_RESERVED_RANGE_START = 19_000
_RESERVED_RANGE_END = 19_999


class Empty(BaseModel):
    pass


class ProtoTag:
    __slots__ = ("name", "package")

    def __init__(self, name: str, package: str = ""):
        self.name = name
        self.package = package


class ProtoField:
    """Metadata annotation assigning an explicit protobuf field number (and optional name)."""

    __slots__ = ("number", "name")

    number: int
    name: str | None

    def __init__(self, number: int, *, name: str | None = None) -> None:
        if not isinstance(number, int) or isinstance(number, bool):
            raise ValueError(
                f"Protobuf field number must be an int, got {number!r}"
            )
        if not (1 <= number <= _MAX_FIELD_NUMBER):
            raise ValueError(
                f"Protobuf field number must be between 1 and {_MAX_FIELD_NUMBER}, got {number}"
            )
        if _RESERVED_RANGE_START <= number <= _RESERVED_RANGE_END:
            raise ValueError(
                f"Protobuf field number {number} falls in the reserved range "
                f"{_RESERVED_RANGE_START}..{_RESERVED_RANGE_END}"
            )
        if name is not None and not _PROTO_IDENT_RE.fullmatch(name):
            raise ValueError(
                f"Invalid protobuf field name {name!r}: must match ^[A-Za-z_][A-Za-z0-9_]*$"
            )
        self.number = number
        self.name = name

    def __repr__(self) -> str:
        if self.name is not None:
            return f"ProtoField({self.number}, name={self.name!r})"
        return f"ProtoField({self.number})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProtoField):
            return NotImplemented
        return self.number == other.number and self.name == other.name

    def __hash__(self) -> int:
        return hash((self.number, self.name))


# Python -> Protobuf
PYTHON_TO_PROTOBUF_TYPES = {
    bytes: ProtoTag("bytes"),
    int: ProtoTag("int32"),
    float: ProtoTag("float"),
    bool: ProtoTag("bool"),
    str: ProtoTag("string"),
    datetime: ProtoTag("string"),
    UUID: ProtoTag("string"),
}


Uint32 = Annotated[int, Field(ge=0, lt=2**32), ProtoTag(name="uint32")]
Uint64 = Annotated[int, Field(ge=0, lt=2**64), ProtoTag(name="uint64")]
Int32 = Annotated[int, Field(ge=-(2**31), lt=2**31), ProtoTag(name="int32")]
Int64 = Annotated[int, Field(ge=-(2**63), lt=2**63), ProtoTag(name="int64")]
Sint32 = Annotated[int, Field(ge=-(2**31), lt=2**31), ProtoTag(name="sint32")]
Sint64 = Annotated[int, Field(ge=-(2**63), lt=2**63), ProtoTag(name="sint64")]
Float = Annotated[float, ProtoTag(name="float")]
Double = Annotated[float, ProtoTag(name="double")]
Timestamp = Annotated[
    datetime,
    ProtoTag(name="google.protobuf.Timestamp", package="google/protobuf/timestamp.proto"),
]
