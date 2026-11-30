"""Minimal FastGRPC 1.0 quickstart example (pure in-memory runtime, zero protoc).

Run server:
    poetry run python examples/greeter.py

Generate a standalone async client:
    poetry run fast-grpc client generate examples.greeter:app -o greeter_client.py
"""

from pydantic import BaseModel

from fast_grpc import FastGRPC

app = FastGRPC(name="Greeter", proto="greeter.proto")


class HelloRequest(BaseModel):
    name: str


class HelloReply(BaseModel):
    message: str


@app.unary_unary(timeout=5.0)
async def say_hello(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Hello {request.name}")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=50051, health_check=True, graceful_timeout=10.0)
