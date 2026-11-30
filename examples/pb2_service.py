"""Proto-first Pb2Service example using precompiled *_pb2.py / *_pb2_grpc.py modules.

Because FastGRPC 1.0 runs purely in memory without writing *_pb2.py at startup,
first compile the .proto stubs (requires `pip install "python-fast-grpc[tools]"`):

    poetry run fast-grpc proto compile examples.greeter:app -o .

Then start the Pb2Service server:
    poetry run python examples/pb2_service.py
"""

import greeter_pb2
import greeter_pb2_grpc
from pydantic import BaseModel

from fast_grpc import FastGRPC, Pb2Service

app = FastGRPC()
srv = Pb2Service(
    "Greeter",
    pb2_module=greeter_pb2,
    pb2_grpc_module=greeter_pb2_grpc,
    timeout=5.0,
)


class HelloRequest(BaseModel):
    name: str


class HelloReply(BaseModel):
    message: str


@srv.unary_unary()
async def say_hello(request: HelloRequest) -> HelloReply:
    return HelloReply(message=f"Hello {request.name} with Pb2Service")


app.add_service(srv)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=50051, health_check=True, graceful_timeout=10.0)
