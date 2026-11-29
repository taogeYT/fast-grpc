import asyncio
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection_pb2, reflection_pb2_grpc
from pydantic import BaseModel

from fast_grpc import FastGRPC, ServerConfig, ServerRunner, Service, ServiceContext
from fast_grpc.utils import import_proto_file


class EchoReq(BaseModel):
    msg: str


class EchoResp(BaseModel):
    reply: str


@pytest.fixture
def e2e_proto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> str:
    monkeypatch.chdir(tmp_path)
    safe_name = "".join(
        c if c.isalnum() or c == "_" else "_" for c in request.node.name
    )
    return f"{safe_name}.proto"


async def test_e2e_all_four_rpc_modes_and_metadata(e2e_proto: str):
    app = FastGRPC(name="EchoSvc", proto=e2e_proto)

    @app.unary_unary()
    async def say_hello(request: EchoReq, ctx: ServiceContext) -> EchoResp:
        tags = ctx.get_metadata("x-tag")
        all_md = ctx.metadata_all
        trace_hex = (
            all_md["trace-bin"][0].hex()
            if isinstance(all_md["trace-bin"][0], bytes)
            else ""
        )
        return EchoResp(reply=f"{request.msg}|{','.join(tags)}|{trace_hex}")

    @app.unary_stream()
    async def stream_replies(request: EchoReq) -> AsyncIterator[EchoResp]:
        for i in range(3):
            yield EchoResp(reply=f"{request.msg}-{i}")

    @app.stream_unary()
    async def collect_requests(requests: AsyncIterator[EchoReq]) -> EchoResp:
        parts = [req.msg async for req in requests]
        return EchoResp(reply="|".join(parts))

    @app.stream_stream()
    async def chat(requests: AsyncIterator[EchoReq]) -> AsyncIterator[EchoResp]:
        async for req in requests:
            yield EchoResp(reply=f"echo:{req.msg}")

    async with ServerRunner(app, ServerConfig(host="127.0.0.1", port=0)) as runner:
        assert runner.bound_port is not None and runner.bound_port > 0
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            stub = pb2_grpc.EchoSvcStub(channel)

            # 1. Unary-Unary + duplicate & binary metadata
            resp = await stub.SayHello(
                pb2.EchoReq(msg="hi"),
                metadata=[
                    ("x-tag", "a"),
                    ("x-tag", "b"),
                    ("trace-bin", b"\x01\x02"),
                ],
            )
            assert resp.reply == "hi|a,b|0102"

            # 2. Unary-Stream
            stream_items = [
                r.reply async for r in stub.StreamReplies(pb2.EchoReq(msg="s"))
            ]
            assert stream_items == ["s-0", "s-1", "s-2"]

            # 3. Stream-Unary
            async def req_gen():
                for item in ("one", "two", "three"):
                    yield pb2.EchoReq(msg=item)

            su_resp = await stub.CollectRequests(req_gen())
            assert su_resp.reply == "one|two|three"

            # 4. Stream-Stream
            bidi_items = [r.reply async for r in stub.Chat(req_gen())]
            assert bidi_items == ["echo:one", "echo:two", "echo:three"]


async def test_e2e_unary_timeout_cancels_slow_handler(e2e_proto: str):
    app = FastGRPC(name="SlowSvc", proto=e2e_proto)

    @app.unary_unary(timeout=0.1)
    async def slow_call(request: EchoReq) -> EchoResp:
        await asyncio.sleep(2.0)
        return EchoResp(reply="late")

    async with ServerRunner(app, ServerConfig(host="127.0.0.1", port=0)) as runner:
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            stub = pb2_grpc.SlowSvcStub(channel)
            t0 = time.monotonic()
            with pytest.raises(grpc.aio.AioRpcError) as exc_info:
                await stub.SlowCall(pb2.EchoReq(msg="hi"))
            elapsed = time.monotonic() - t0

            assert exc_info.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
            assert exc_info.value.details() == "Server timeout: 0.1s"
            assert elapsed < 0.6


async def test_e2e_streaming_timeout_runs_generator_finally(e2e_proto: str):
    app = FastGRPC(name="StreamTimeoutSvc", proto=e2e_proto)
    cleaned_up = asyncio.Event()

    @app.unary_stream(timeout=0.15)
    async def hung_stream(request: EchoReq) -> AsyncIterator[EchoResp]:
        try:
            yield EchoResp(reply="item-0")
            await asyncio.sleep(2.0)
            yield EchoResp(reply="item-1")
        finally:
            cleaned_up.set()

    async with ServerRunner(app, ServerConfig(host="127.0.0.1", port=0)) as runner:
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            stub = pb2_grpc.StreamTimeoutSvcStub(channel)
            received: list[str] = []
            with pytest.raises(grpc.aio.AioRpcError) as exc_info:
                async for resp in stub.HungStream(pb2.EchoReq(msg="go")):
                    received.append(resp.reply)

            assert received == ["item-0"]
            assert exc_info.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
            assert exc_info.value.details() == "Server timeout: 0.15s"
            await asyncio.wait_for(cleaned_up.wait(), timeout=0.5)
            assert cleaned_up.is_set()


async def test_e2e_stream_unary_timeout_and_service_level_timeout_and_client_deadline(
    e2e_proto: str,
):
    app = FastGRPC(name="TimeoutMatrixSvc", proto=e2e_proto)

    @app.stream_unary(timeout=0.1)
    async def slow_stream_unary(requests: AsyncIterator[EchoReq]) -> EchoResp:
        async for _ in requests:
            pass
        await asyncio.sleep(2.0)
        return EchoResp(reply="late")

    @app.unary_unary(timeout=5.0)
    async def fast_server_call(request: EchoReq) -> EchoResp:
        await asyncio.sleep(2.0)
        return EchoResp(reply="late")

    svc_with_timeout = Service(name="ServiceTimeoutSvc", proto=e2e_proto, timeout=0.1)

    @svc_with_timeout.unary_unary()
    async def slow_by_service(request: EchoReq) -> EchoResp:
        await asyncio.sleep(2.0)
        return EchoResp(reply="late")

    app.add_service(svc_with_timeout)

    async with ServerRunner(app, ServerConfig(host="127.0.0.1", port=0)) as runner:
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            main_stub = pb2_grpc.TimeoutMatrixSvcStub(channel)
            svc_stub = pb2_grpc.ServiceTimeoutSvcStub(channel)

            async def one_req():
                yield pb2.EchoReq(msg="x")

            with pytest.raises(grpc.aio.AioRpcError) as exc1:
                await main_stub.SlowStreamUnary(one_req())
            assert exc1.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED

            with pytest.raises(grpc.aio.AioRpcError) as exc2:
                await svc_stub.SlowByService(pb2.EchoReq(msg="x"))
            assert exc2.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED

            with pytest.raises(grpc.aio.AioRpcError) as exc3:
                await main_stub.FastServerCall(pb2.EchoReq(msg="x"), timeout=0.1)
            assert exc3.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED


async def test_e2e_health_check_and_graceful_drain(e2e_proto: str):
    app = FastGRPC(name="HealthSvc", proto=e2e_proto)

    @app.unary_unary()
    async def ping(request: EchoReq) -> EchoResp:
        return EchoResp(reply="pong")

    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        health_check=True,
        graceful_timeout=1.0,
        graceful_drain_delay=0.15,
    )
    runner = ServerRunner(app, cfg)
    await runner.start()
    try:
        assert runner.health is not None
        svc_full_name = runner.bound_services[0].pb_full_name
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            h_stub = health_pb2_grpc.HealthStub(channel)

            overall = await h_stub.Check(health_pb2.HealthCheckRequest(service=""))
            assert overall.status == health_pb2.HealthCheckResponse.SERVING

            svc_resp = await h_stub.Check(
                health_pb2.HealthCheckRequest(service=svc_full_name)
            )
            assert svc_resp.status == health_pb2.HealthCheckResponse.SERVING

            await runner.health.set_not_serving("")
            updated = await h_stub.Check(health_pb2.HealthCheckRequest(service=""))
            assert updated.status == health_pb2.HealthCheckResponse.NOT_SERVING

            await runner.health.set_serving("")
            restored = await h_stub.Check(health_pb2.HealthCheckRequest(service=""))
            assert restored.status == health_pb2.HealthCheckResponse.SERVING

            stop_task = asyncio.create_task(runner.stop())
            await asyncio.sleep(0.03)
            draining = await h_stub.Check(health_pb2.HealthCheckRequest(service=""))
            assert draining.status == health_pb2.HealthCheckResponse.NOT_SERVING
            await stop_task
    finally:
        await runner.stop()


async def test_e2e_reflection_lists_services_and_health(e2e_proto: str):
    app = FastGRPC(name="ReflectSvc", proto=e2e_proto)

    @app.unary_unary()
    async def ping(request: EchoReq) -> EchoResp:
        return EchoResp(reply="pong")

    cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        reflection_enable=True,
        health_check=True,
    )
    async with ServerRunner(app, cfg) as runner:
        svc_full_name = runner.bound_services[0].pb_full_name
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            refl_stub = reflection_pb2_grpc.ServerReflectionStub(channel)
            req_iter = iter([reflection_pb2.ServerReflectionRequest(list_services="")])
            listed: list[str] = []
            async for resp in refl_stub.ServerReflectionInfo(req_iter):
                listed.extend(s.name for s in resp.list_services_response.service)
            assert svc_full_name in listed
            assert "grpc.health.v1.Health" in listed


async def test_e2e_lifespan_and_multi_server_reuse(e2e_proto: str):
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(a: FastGRPC):
        events.append("enter")
        a.state.value = "ready"
        try:
            yield
        finally:
            a.state.value = "closed"
            events.append("exit")

    app = FastGRPC(name="ReuseSvc", proto=e2e_proto, lifespan=lifespan)

    @app.unary_unary()
    async def read_state(request: EchoReq) -> EchoResp:
        return EchoResp(reply=f"{request.msg}:{app.state.value}")

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)
    async with ServerRunner(app, cfg) as r1, ServerRunner(app, cfg) as r2:
        assert r1.bound_port != r2.bound_port
        assert app.state.value == "ready"
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))

        for port in (r1.bound_port, r2.bound_port):
            async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as ch:
                stub = pb2_grpc.ReuseSvcStub(ch)
                resp = await stub.ReadState(pb2.EchoReq(msg="ok"))
                assert resp.reply == "ok:ready"

    assert app.state.value == "closed"
    assert events == ["enter", "enter", "exit", "exit"]


async def test_e2e_port_collision_raises_runtime_error(e2e_proto: str):
    app = FastGRPC(name="CollisionSvc", proto=e2e_proto)

    @app.unary_unary()
    async def ping(request: EchoReq) -> EchoResp:
        return EchoResp(reply="pong")

    cfg1 = ServerConfig(
        host="127.0.0.1",
        port=0,
        reflection_enable=False,
        options=[("grpc.so_reuseport", 0)],
    )
    async with ServerRunner(app, cfg1) as r1:
        assert r1.bound_port is not None
        cfg2 = ServerConfig(
            host="127.0.0.1",
            port=r1.bound_port,
            reflection_enable=False,
            options=[("grpc.so_reuseport", 0)],
        )
        r2 = ServerRunner(app, cfg2)
        with pytest.raises(RuntimeError, match="Failed to bind"):
            await r2.start()


async def test_e2e_tls_and_mtls_handshake(e2e_proto: str, tmp_path: Path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl binary not available")

    ca_key = tmp_path / "ca.key"
    ca_crt = tmp_path / "ca.crt"
    srv_key = tmp_path / "server.key"
    srv_csr = tmp_path / "server.csr"
    srv_crt = tmp_path / "server.crt"
    srv_ext = tmp_path / "server.ext"
    cli_key = tmp_path / "client.key"
    cli_csr = tmp_path / "client.csr"
    cli_crt = tmp_path / "client.crt"

    srv_ext.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n")

    def run_ssl(*args: str) -> None:
        subprocess.run(["openssl", *args], check=True, capture_output=True)

    run_ssl("genrsa", "-out", str(ca_key), "2048")
    run_ssl(
        "req",
        "-x509",
        "-new",
        "-nodes",
        "-key",
        str(ca_key),
        "-days",
        "1",
        "-subj",
        "/CN=TestCA",
        "-out",
        str(ca_crt),
    )
    run_ssl("genrsa", "-out", str(srv_key), "2048")
    run_ssl(
        "req",
        "-new",
        "-key",
        str(srv_key),
        "-subj",
        "/CN=localhost",
        "-out",
        str(srv_csr),
    )
    run_ssl(
        "x509",
        "-req",
        "-in",
        str(srv_csr),
        "-CA",
        str(ca_crt),
        "-CAkey",
        str(ca_key),
        "-CAcreateserial",
        "-out",
        str(srv_crt),
        "-days",
        "1",
        "-extfile",
        str(srv_ext),
    )
    run_ssl("genrsa", "-out", str(cli_key), "2048")
    run_ssl(
        "req",
        "-new",
        "-key",
        str(cli_key),
        "-subj",
        "/CN=test-client",
        "-out",
        str(cli_csr),
    )
    run_ssl(
        "x509",
        "-req",
        "-in",
        str(cli_csr),
        "-CA",
        str(ca_crt),
        "-CAkey",
        str(ca_key),
        "-CAcreateserial",
        "-out",
        str(cli_crt),
        "-days",
        "1",
    )

    app = FastGRPC(name="TlsSvc", proto=e2e_proto)

    @app.unary_unary()
    async def ping(request: EchoReq) -> EchoResp:
        return EchoResp(reply=f"tls:{request.msg}")

    # 1. Server-only TLS
    tls_cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        reflection_enable=False,
        ssl_certificate_chain=srv_crt,
        ssl_private_key=srv_key,
    )
    async with ServerRunner(app, tls_cfg) as runner:
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))
        creds = grpc.ssl_channel_credentials(root_certificates=ca_crt.read_bytes())
        async with grpc.aio.secure_channel(
            f"127.0.0.1:{runner.bound_port}", creds
        ) as ch:
            stub = pb2_grpc.TlsSvcStub(ch)
            resp = await stub.Ping(pb2.EchoReq(msg="ok"))
            assert resp.reply == "tls:ok"

    # 2. Mutual TLS (mTLS)
    mtls_cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        reflection_enable=False,
        ssl_certificate_chain=srv_crt,
        ssl_private_key=srv_key,
        ca_certificate=ca_crt,
    )
    async with ServerRunner(app, mtls_cfg) as runner:
        pb2, pb2_grpc = import_proto_file(Path(e2e_proto))

        # Unauthenticated client rejected
        no_client_cert_creds = grpc.ssl_channel_credentials(
            root_certificates=ca_crt.read_bytes()
        )
        async with grpc.aio.secure_channel(
            f"127.0.0.1:{runner.bound_port}", no_client_cert_creds
        ) as bad_ch:
            bad_stub = pb2_grpc.TlsSvcStub(bad_ch)
            with pytest.raises(grpc.aio.AioRpcError):
                await bad_stub.Ping(pb2.EchoReq(msg="fail"))

        # Authenticated client succeeds
        mtls_creds = grpc.ssl_channel_credentials(
            root_certificates=ca_crt.read_bytes(),
            private_key=cli_key.read_bytes(),
            certificate_chain=cli_crt.read_bytes(),
        )
        async with grpc.aio.secure_channel(
            f"127.0.0.1:{runner.bound_port}", mtls_creds
        ) as good_ch:
            good_stub = pb2_grpc.TlsSvcStub(good_ch)
            resp = await good_stub.Ping(pb2.EchoReq(msg="mtls"))
            assert resp.reply == "tls:mtls"
