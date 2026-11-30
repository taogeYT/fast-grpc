"""Modular Service with schema evolution (ProtoField, reserved, Timestamp, Optional, oneof).

Run server:
    poetry run python examples/fast_grpc_service.py

Export .proto schema:
    poetry run fast-grpc proto export examples.fast_grpc_service:app -o ./protos --strict-numbers
"""

import datetime
from enum import IntEnum
from typing import Annotated

from pydantic import BaseModel, Field

from fast_grpc import Empty, FastGRPC, Int32, ProtoField, Service, Timestamp


class HelloRequest(BaseModel):
    name: Annotated[str, ProtoField(1)]


class Data(BaseModel):
    name: Annotated[str, ProtoField(1)]
    value: Annotated[int, ProtoField(2)]
    age: Annotated[Int32, ProtoField(3)]


class Language(IntEnum):
    LANGUAGE_UNKNOWN = 0
    LANGUAGE_ZH = 1
    LANGUAGE_EN = 2


class NoteDetail(BaseModel):
    text: Annotated[str, ProtoField(1)]


class CodeDetail(BaseModel):
    code: Annotated[int, ProtoField(1)]


class HelloReply(BaseModel):
    __proto_reserved__ = (4, "legacy_tag")

    message: Annotated[str, ProtoField(1)]
    data: Annotated[Data, ProtoField(2)]
    language: Annotated[Language, ProtoField(3)]
    nickname: Annotated[str | None, ProtoField(5)] = None
    detail: (
        Annotated[NoteDetail, ProtoField(6)]
        | Annotated[CodeDetail, ProtoField(7)]
        | None
    ) = None


class OkReply(BaseModel):
    message: Annotated[str, ProtoField(1)] = "ok"
    created_at: Annotated[datetime.datetime, ProtoField(2)] = Field(
        default_factory=datetime.datetime.now
    )
    server_ts: Annotated[Timestamp, ProtoField(3)] = Field(
        default_factory=lambda: datetime.datetime.now(datetime.timezone.utc)
    )


srv = Service("FastGRPC", timeout=10.0)


@srv.unary_unary()
async def say_hello(request: HelloRequest) -> HelloReply:
    return HelloReply(
        message=f"hello {request.name}",
        data=Data(name="grpc", value=1, age=18),
        language=Language.LANGUAGE_ZH,
        detail=NoteDetail(text="welcome"),
    )


@srv.unary_unary()
async def say_again(request: Empty) -> OkReply:
    return OkReply()


app = FastGRPC(strict_field_numbers=True)
app.add_service(srv)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=50051, health_check=True)
