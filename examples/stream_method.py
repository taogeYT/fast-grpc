"""All four gRPC streaming modes (unary-unary, stream-unary, unary-stream, stream-stream).

Run server:
    poetry run python examples/stream_method.py

Run matching standalone client (in another terminal):
    poetry run python examples/stream_method_client.py
"""

from typing import Annotated, AsyncIterator

from pydantic import BaseModel

from fast_grpc import FastGRPC, ProtoField

app = FastGRPC(name="FastGRPC", proto="fast_grpc.proto", strict_field_numbers=True)


class HelloRequest(BaseModel):
    name: Annotated[str, ProtoField(1)]


class HelloReply(BaseModel):
    message: Annotated[str, ProtoField(1)]


@app.unary_unary(timeout=5.0)
async def unary_unary(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Hello {request.name}")


@app.stream_unary(timeout=10.0)
async def stream_unary(request: AsyncIterator[HelloRequest]) -> HelloReply:
    names = [message.name async for message in request]
    return HelloReply(message="SayHello: " + " ".join(names))


@app.unary_stream(timeout=10.0)
async def unary_stream(request: HelloRequest) -> AsyncIterator[HelloReply]:
    for i in range(3):
        yield HelloReply(message=f"SayHello: {request.name} {i}")


@app.stream_stream()
async def stream_stream(
    request: AsyncIterator[HelloRequest],
) -> AsyncIterator[HelloReply]:
    async for message in request:
        yield HelloReply(message=f"SayHello: {message.name}")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=50051, health_check=True)
