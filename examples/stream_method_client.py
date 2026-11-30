"""Standalone async client exercising all four streaming modes of examples/stream_method.py.

In production, generate the standalone client file once via CLI (no protoc needed):
    poetry run fast-grpc client generate examples.stream_method:app -o stream_client.py

This script generates the client in memory from examples.stream_method:app so you can
run it directly against `poetry run python examples/stream_method.py` with zero setup:
    poetry run python examples/stream_method_client.py
"""

import asyncio
from types import ModuleType
from typing import Any

from examples.stream_method import app as stream_app


def _load_generated_client_module() -> ModuleType:
    sources = stream_app.generate_client(is_async=True)
    source = next(iter(sources.values()))
    mod = ModuleType("stream_method_generated_client")
    exec(compile(source, "<generated:stream_method_client>", "exec"), mod.__dict__)
    return mod


async def run_client(target: str = "127.0.0.1:50051") -> None:
    mod: Any = _load_generated_client_module()
    HelloRequest = mod.HelloRequest

    async with mod.FastGRPCClient(target, timeout=5.0) as client:
        # 1. Unary-Unary
        resp = await client.UnaryUnary(HelloRequest(name="FastGRPC"))
        print("unary_unary Response:", resp.message)

        # 2. Stream-Unary (accepts plain list or AsyncIterable)
        requests = [HelloRequest(name=f"FastGRPC {i}") for i in range(3)]
        su_resp = await client.StreamUnary(requests)
        print("stream_unary Response:", su_resp.message)

        # 3. Unary-Stream
        async for message in client.UnaryStream(HelloRequest(name="FastGRPC")):
            print("unary_stream Response:", message.message)

        # 4. Stream-Stream
        async for message in client.StreamStream(requests):
            print("stream_stream Response:", message.message)


if __name__ == "__main__":
    asyncio.run(run_client())
