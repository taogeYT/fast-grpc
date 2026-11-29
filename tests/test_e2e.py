import asyncio
import logging
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import IntEnum
from pathlib import Path
from typing import Annotated, AsyncIterator
from unittest.mock import patch
from uuid import UUID, uuid4

import grpc
import pytest
from google.protobuf import message_factory
from grpc_health.v1 import health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection_pb2, reflection_pb2_grpc
from pydantic import BaseModel, Field

from fast_grpc import (
    AccessLogMiddleware,
    FastGRPC,
    GRPCError,
    Pb2Service,
    ProtoField,
    ServerConfig,
    ServerRunner,
    Service,
    ServiceContext,
    Timestamp,
)
from fast_grpc.utils import import_proto_file, protoc_compile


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
        assert not Path(e2e_proto).exists()
        stub_dir = Path("client_stubs")
        app.compile_proto(stub_dir)
        pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)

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
        stub_dir = Path("client_stubs")
        app.compile_proto(stub_dir)
        pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)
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
        stub_dir = Path("client_stubs")
        app.compile_proto(stub_dir)
        pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)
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
        stub_dir = Path("client_stubs")
        app.compile_proto(stub_dir)
        pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)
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
        stub_dir = Path("client_stubs")
        app.compile_proto(stub_dir)
        pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)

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

    stub_dir = tmp_path / "client_stubs"
    app.compile_proto(stub_dir)
    pb2, pb2_grpc = import_proto_file(stub_dir / e2e_proto)

    # 1. Server-only TLS
    tls_cfg = ServerConfig(
        host="127.0.0.1",
        port=0,
        reflection_enable=False,
        ssl_certificate_chain=srv_crt,
        ssl_private_key=srv_key,
    )
    async with ServerRunner(app, tls_cfg) as runner:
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


async def test_e2e_zero_disk_readonly_working_directory(tmp_path: Path, monkeypatch):
    ro_dir = tmp_path / "readonly"
    ro_dir.mkdir()
    ro_dir.chmod(0o555)
    monkeypatch.chdir(ro_dir)

    app = FastGRPC(name="ReadOnlySvc", proto="readonly_svc.proto")

    @app.unary_unary()
    async def echo(req: EchoReq) -> EchoResp:
        return EchoResp(reply=f"mem:{req.msg}")

    try:
        with patch(
            "fast_grpc.utils.subprocess.run",
            side_effect=AssertionError("protoc must not run at runtime"),
        ):
            async with ServerRunner(
                app, ServerConfig(host="127.0.0.1", port=0)
            ) as runner:
                assert runner.bound_port is not None
                svc_desc = runner.bound_services[0].service_descriptor
                assert svc_desc is not None
                md = svc_desc.methods_by_name["Echo"]
                req_cls = message_factory.GetMessageClass(md.input_type)
                resp_cls = message_factory.GetMessageClass(md.output_type)

                async with grpc.aio.insecure_channel(
                    f"127.0.0.1:{runner.bound_port}"
                ) as channel:
                    call = channel.unary_unary(
                        f"/{svc_desc.full_name}/Echo",
                        request_serializer=req_cls.SerializeToString,
                        response_deserializer=resp_cls.FromString,
                    )
                    resp = await call(req_cls(msg="ro"))
                    assert resp.reply == "mem:ro"

                assert list(ro_dir.iterdir()) == []
    finally:
        ro_dir.chmod(0o755)


async def test_e2e_protoc_client_wire_compatibility_with_in_memory_server(
    tmp_path: Path, monkeypatch
):
    class Status(IntEnum):
        UNKNOWN = 0
        ACTIVE = 1

    class Child(BaseModel):
        label: Annotated[str, ProtoField(1)] = ""
        opt_inner: Annotated[str | None, ProtoField(2)] = None

    class TextBranch(BaseModel):
        text: Annotated[str, ProtoField(1)]

    class NumBranch(BaseModel):
        value: Annotated[int, ProtoField(1)]

    class TreeNode(BaseModel):
        name: Annotated[str, ProtoField(1)]
        children: Annotated[list["TreeNode"], ProtoField(2)] = []

    TreeNode.model_rebuild()

    class ComplexPayload(BaseModel):
        __proto_reserved__ = (2, (20, 22), "legacy_field")
        iso_dt: Annotated[datetime, ProtoField(1)]
        ts: Annotated[Timestamp, ProtoField(3)]
        uid: Annotated[UUID, ProtoField(4)]
        raw_ascii4: Annotated[bytes, ProtoField(5)]
        raw_bin: Annotated[bytes, ProtoField(6)]
        status: Annotated[Status, ProtoField(7)]
        opt_str: Annotated[str | None, ProtoField(8)] = None
        opt_num: Annotated[int | None, ProtoField(9)] = None
        opt_child: Annotated[Child | None, ProtoField(10)] = None
        choice: Annotated[TextBranch, ProtoField(11)] | Annotated[
            NumBranch, ProtoField(12)
        ] | None = None
        tags: Annotated[list[str], ProtoField(13)] = []
        counts: Annotated[dict[str, int], ProtoField(14)] = {}
        tree: Annotated[TreeNode | None, ProtoField(15)] = None

    runtime_cwd = tmp_path / "runtime_cwd"
    runtime_cwd.mkdir()
    monkeypatch.chdir(runtime_cwd)

    app = FastGRPC(
        name="WireSvc", proto="wire_compat.proto", strict_field_numbers=True
    )

    @app.unary_unary()
    async def roundtrip(req: ComplexPayload) -> ComplexPayload:
        return req

    # Start server purely in memory; compile client stubs into separate directory
    async with ServerRunner(app, ServerConfig(host="127.0.0.1", port=0)) as runner:
        assert list(runtime_cwd.iterdir()) == []

        client_dir = tmp_path / "client_stubs"
        app.compile_proto(client_dir)
        pb2, pb2_grpc = import_proto_file(client_dir / "wire_compat.proto")

        dt = datetime(2026, 11, 29, 12, 30, 0, tzinfo=timezone.utc)
        uid = uuid4()

        # Case 1: falsy explicit optionals, empty Child(), oneof branch, bytes, Timestamp, tree
        pb_req1 = pb2.ComplexPayload(
            iso_dt=dt.isoformat(),
            uid=str(uid),
            raw_ascii4=b"abcd",
            raw_bin=b"\x00\xff\xfe\x01",
            status=pb2.STATUS_ACTIVE,
            opt_str="",
            opt_num=0,
            opt_child=pb2.Child(),
            choice_text_branch=pb2.TextBranch(text="hello"),
            tags=["a", "b"],
            counts={"k": 9},
            tree=pb2.TreeNode(
                name="root", children=[pb2.TreeNode(name="leaf")]
            ),
        )
        pb_req1.ts.FromDatetime(dt)

        # Case 2: unset optionals (None), unset oneof, unset child
        pb_req2 = pb2.ComplexPayload(
            iso_dt=dt.isoformat(),
            uid=str(uid),
            raw_ascii4=b"wxyz",
            raw_bin=b"\x01\x02",
            status=pb2.STATUS_UNKNOWN,
        )
        pb_req2.ts.FromDatetime(dt)

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            stub = pb2_grpc.WireSvcStub(channel)

            resp1 = await stub.Roundtrip(pb_req1)
            assert resp1.iso_dt == dt.isoformat()
            assert resp1.ts.ToDatetime() == dt.replace(tzinfo=None)
            assert resp1.uid == str(uid)
            assert resp1.raw_ascii4 == b"abcd"
            assert resp1.raw_bin == b"\x00\xff\xfe\x01"
            assert resp1.status == pb2.STATUS_ACTIVE
            assert resp1.HasField("opt_str") and resp1.opt_str == ""
            assert resp1.HasField("opt_num") and resp1.opt_num == 0
            assert resp1.HasField("opt_child") and resp1.opt_child.label == ""
            assert resp1.WhichOneof("choice") == "choice_text_branch"
            assert resp1.choice_text_branch.text == "hello"
            assert list(resp1.tags) == ["a", "b"]
            assert dict(resp1.counts) == {"k": 9}
            assert resp1.tree.name == "root"
            assert resp1.tree.children[0].name == "leaf"

            resp2 = await stub.Roundtrip(pb_req2)
            assert not resp2.HasField("opt_str")
            assert not resp2.HasField("opt_num")
            assert not resp2.HasField("opt_child")
            assert resp2.WhichOneof("choice") is None


async def test_e2e_multi_app_same_proto_isolation_and_mixed_reflection(tmp_path: Path):
    # Part A: Two FastGRPC apps using identical proto="same.proto" run concurrently
    class ReqA(BaseModel):
        a: Annotated[str, ProtoField(1)]

    class ReqB(BaseModel):
        b: Annotated[int, ProtoField(1)]

    app_a = FastGRPC(name="SvcA", proto="same.proto")
    app_b = FastGRPC(name="SvcB", proto="same.proto")

    @app_a.unary_unary()
    async def call_a(req: ReqA) -> ReqA:
        return ReqA(a=f"A:{req.a}")

    @app_b.unary_unary()
    async def call_b(req: ReqB) -> ReqB:
        return ReqB(b=req.b + 1)

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)
    async with ServerRunner(app_a, cfg) as ra, ServerRunner(app_b, cfg) as rb:
        desc_a = ra.bound_services[0].service_descriptor
        desc_b = rb.bound_services[0].service_descriptor
        assert desc_a is not None and desc_b is not None
        req_a_cls = message_factory.GetMessageClass(desc_a.methods_by_name["CallA"].input_type)
        req_b_cls = message_factory.GetMessageClass(desc_b.methods_by_name["CallB"].input_type)

        async with (
            grpc.aio.insecure_channel(f"127.0.0.1:{ra.bound_port}") as ch_a,
            grpc.aio.insecure_channel(f"127.0.0.1:{rb.bound_port}") as ch_b,
        ):
            res_a = await ch_a.unary_unary(
                f"/{desc_a.full_name}/CallA",
                request_serializer=req_a_cls.SerializeToString,
                response_deserializer=req_a_cls.FromString,
            )(req_a_cls(a="hi"))
            res_b = await ch_b.unary_unary(
                f"/{desc_b.full_name}/CallB",
                request_serializer=req_b_cls.SerializeToString,
                response_deserializer=req_b_cls.FromString,
            )(req_b_cls(b=41))
            assert res_a.a == "A:hi"
            assert res_b.b == 42

    # Part B: Mixed server (in-memory Service with Timestamp WKT + Pb2Service + Health + Reflection)
    pb2_dir = tmp_path / "pb2_prebuilt"
    pb2_dir.mkdir()
    ext_proto = pb2_dir / "ext_prebuilt.proto"
    ext_proto.write_text(
        'syntax = "proto3";\n'
        "package extpkg;\n"
        "message ExtMsg { string val = 1; }\n"
        "service ExtSvc { rpc Ping(ExtMsg) returns (ExtMsg); }\n"
    )
    protoc_compile(ext_proto, python_out=pb2_dir, grpc_python_out=pb2_dir)
    ext_pb2, ext_pb2_grpc = import_proto_file(ext_proto)

    class ExtModel(BaseModel):
        val: str

    pb2_srv = Pb2Service("ExtSvc", ext_pb2, ext_pb2_grpc)

    @pb2_srv.unary_unary()
    async def ping(req: ExtModel) -> ExtModel:
        return ExtModel(val=f"ext:{req.val}")

    class TimedReq(BaseModel):
        when: Annotated[Timestamp, ProtoField(1)]

    mixed_app = FastGRPC(name="InMemTimedSvc", proto="inmem_timed.proto")

    @mixed_app.unary_unary()
    async def echo_time(req: TimedReq) -> TimedReq:
        return req

    mixed_app.add_service(pb2_srv)

    mixed_cfg = ServerConfig(
        host="127.0.0.1", port=0, health_check=True, reflection_enable=True
    )
    async with ServerRunner(mixed_app, mixed_cfg) as runner:
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as channel:
            refl_stub = reflection_pb2_grpc.ServerReflectionStub(channel)

            async def _query(req: reflection_pb2.ServerReflectionRequest):
                responses = [
                    resp async for resp in refl_stub.ServerReflectionInfo(iter([req]))
                ]
                assert len(responses) == 1
                return responses[0]

            list_resp = await _query(
                reflection_pb2.ServerReflectionRequest(list_services="")
            )
            listed = [s.name for s in list_resp.list_services_response.service]
            assert "inmem_timed.InMemTimedSvc" in listed
            assert "extpkg.ExtSvc" in listed
            assert "grpc.health.v1.Health" in listed

            for sym in (
                "inmem_timed.InMemTimedSvc",
                "google.protobuf.Timestamp",
                "extpkg.ExtSvc",
                "grpc.health.v1.Health",
            ):
                sym_resp = await _query(
                    reflection_pb2.ServerReflectionRequest(file_containing_symbol=sym)
                )
                assert sym_resp.HasField("file_descriptor_response"), (
                    f"Reflection lookup failed for {sym}: {sym_resp}"
                )
                assert len(sym_resp.file_descriptor_response.file_descriptor_proto) >= 1


async def test_e2e_unified_auth_middleware_protects_all_four_rpc_modes(tmp_path: Path):
    app = FastGRPC(name="AuthEcho", proto="stage3_auth.proto", access_log=False)

    @app.middleware()
    async def auth_mw(call_next, request, context: ServiceContext):
        if context.metadata.get("authorization") != "Bearer secret":
            raise GRPCError(
                grpc.StatusCode.UNAUTHENTICATED, "missing or invalid token"
            )
        context.state.user = "alice"
        return await call_next(request, context)

    @app.unary_unary()
    async def uu(req: EchoReq, ctx: ServiceContext) -> EchoResp:
        return EchoResp(reply=f"{ctx.state.user}:{req.msg}")

    @app.unary_stream()
    async def us(req: EchoReq, ctx: ServiceContext) -> AsyncIterator[EchoResp]:
        for i in range(2):
            yield EchoResp(reply=f"{ctx.state.user}:{req.msg}:{i}")

    @app.stream_unary()
    async def su(reqs: AsyncIterator[EchoReq], ctx: ServiceContext) -> EchoResp:
        msgs = [r.msg async for r in reqs]
        return EchoResp(reply=f"{ctx.state.user}:{','.join(msgs)}")

    @app.stream_stream()
    async def ss(
        reqs: AsyncIterator[EchoReq], ctx: ServiceContext
    ) -> AsyncIterator[EchoResp]:
        async for r in reqs:
            yield EchoResp(reply=f"{ctx.state.user}:{r.msg}")

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)
    async with ServerRunner(app, cfg) as runner:
        sd = runner.bound_services[0].service_descriptor
        assert sd is not None
        req_cls = message_factory.GetMessageClass(sd.methods_by_name["Uu"].input_type)
        resp_cls = message_factory.GetMessageClass(sd.methods_by_name["Uu"].output_type)
        svc_path = f"/{sd.full_name}"

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as ch:
            call_uu = ch.unary_unary(
                f"{svc_path}/Uu",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )
            call_us = ch.unary_stream(
                f"{svc_path}/Us",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )
            call_su = ch.stream_unary(
                f"{svc_path}/Su",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )
            call_ss = ch.stream_stream(
                f"{svc_path}/Ss",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )

            # Unauthenticated calls fail with UNAUTHENTICATED across ALL 4 modes
            with pytest.raises(grpc.aio.AioRpcError) as e1:
                await call_uu(req_cls(msg="hi"))
            assert e1.value.code() == grpc.StatusCode.UNAUTHENTICATED

            with pytest.raises(grpc.aio.AioRpcError) as e2:
                _ = [r async for r in call_us(req_cls(msg="hi"))]
            assert e2.value.code() == grpc.StatusCode.UNAUTHENTICATED

            with pytest.raises(grpc.aio.AioRpcError) as e3:
                await call_su(iter([req_cls(msg="hi")]))
            assert e3.value.code() == grpc.StatusCode.UNAUTHENTICATED

            with pytest.raises(grpc.aio.AioRpcError) as e4:
                _ = [r async for r in call_ss(iter([req_cls(msg="hi")]))]
            assert e4.value.code() == grpc.StatusCode.UNAUTHENTICATED

            # Authenticated calls succeed and read context.state.user across ALL 4 modes
            auth_md = [("authorization", "Bearer secret")]
            r_uu = await call_uu(req_cls(msg="hi"), metadata=auth_md)
            assert r_uu.reply == "alice:hi"

            r_us = [r.reply async for r in call_us(req_cls(msg="hi"), metadata=auth_md)]
            assert r_us == ["alice:hi:0", "alice:hi:1"]

            r_su = await call_su(
                iter([req_cls(msg="a"), req_cls(msg="b")]), metadata=auth_md
            )
            assert r_su.reply == "alice:a,b"

            r_ss = [
                r.reply
                async for r in call_ss(
                    iter([req_cls(msg="x"), req_cls(msg="y")]), metadata=auth_md
                )
            ]
            assert r_ss == ["alice:x", "alice:y"]


async def test_e2e_service_scoped_middleware_and_exception_handlers(tmp_path: Path):
    class DomainError(Exception):
        pass

    public_svc = Service("PublicSvc", "stage3_scoped.proto")

    @public_svc.unary_unary()
    async def hello(req: EchoReq) -> EchoResp:
        return EchoResp(reply=f"pub:{req.msg}")

    admin_svc = Service("AdminSvc", "stage3_scoped.proto")

    @admin_svc.middleware()
    async def admin_guard(call_next, request, context: ServiceContext):
        if context.metadata.get("x-admin") != "1":
            raise GRPCError(grpc.StatusCode.PERMISSION_DENIED, "admin required")
        return await call_next(request, context)

    @admin_svc.exception_handler(DomainError)
    async def handle_domain_error(exc: DomainError, context: ServiceContext):
        return GRPCError(
            grpc.StatusCode.FAILED_PRECONDITION,
            f"admin:{exc}",
            trailing_metadata=[("x-err-code", "E_DOMAIN")],
        )

    @admin_svc.unary_unary()
    async def action(req: EchoReq) -> EchoResp:
        if req.msg == "lock":
            raise DomainError("locked")
        return EchoResp(reply=f"admin:{req.msg}")

    app = FastGRPC(name="Main", proto="stage3_scoped.proto", access_log=False)
    app.add_service(public_svc)
    app.add_service(admin_svc)

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)
    async with ServerRunner(app, cfg) as runner:
        by_name = {
            bs.service.name: bs.service_descriptor
            for bs in runner.bound_services
            if bs.service_descriptor is not None
        }
        pub_sd = by_name["PublicSvc"]
        adm_sd = by_name["AdminSvc"]
        req_cls = message_factory.GetMessageClass(
            pub_sd.methods_by_name["Hello"].input_type
        )
        resp_cls = message_factory.GetMessageClass(
            pub_sd.methods_by_name["Hello"].output_type
        )

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as ch:
            pub_call = ch.unary_unary(
                f"/{pub_sd.full_name}/Hello",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )
            adm_call = ch.unary_unary(
                f"/{adm_sd.full_name}/Action",
                request_serializer=req_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )

            # PublicSvc succeeds with no headers
            pub_resp = await pub_call(req_cls(msg="world"))
            assert pub_resp.reply == "pub:world"

            # AdminSvc rejects missing x-admin header
            with pytest.raises(grpc.aio.AioRpcError) as err_denied:
                await adm_call(req_cls(msg="ok"))
            assert err_denied.value.code() == grpc.StatusCode.PERMISSION_DENIED

            # AdminSvc with x-admin=1 succeeds normally
            ok_resp = await adm_call(req_cls(msg="ok"), metadata=[("x-admin", "1")])
            assert ok_resp.reply == "admin:ok"

            # AdminSvc maps DomainError to FAILED_PRECONDITION + trailing metadata
            with pytest.raises(grpc.aio.AioRpcError) as err_domain:
                await adm_call(req_cls(msg="lock"), metadata=[("x-admin", "1")])
            assert err_domain.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            assert err_domain.value.details() == "admin:locked"
            assert ("x-err-code", "E_DOMAIN") in list(
                err_domain.value.trailing_metadata()
            )


async def test_e2e_builtin_error_mappings_and_debug_mode(tmp_path: Path):
    class AgeReq(BaseModel):
        age: Annotated[int, Field(ge=0), ProtoField(1)]

    def _build_app(debug: bool) -> FastGRPC:
        app = FastGRPC(
            name="ErrSvc",
            proto=f"stage3_err_{debug}.proto",
            debug=debug,
            access_log=False,
        )

        @app.unary_unary()
        async def check_age(req: AgeReq) -> EchoResp:
            return EchoResp(reply=str(req.age))

        @app.stream_unary()
        async def check_ages(reqs: AsyncIterator[AgeReq]) -> EchoResp:
            ages = [str(r.age) async for r in reqs]
            return EchoResp(reply=",".join(ages))

        @app.unary_unary()
        async def bad_resp(req: EchoReq) -> EchoResp:
            return {"reply": None}  # type: ignore[return-value]

        @app.unary_unary()
        async def crash(req: EchoReq) -> EchoResp:
            raise RuntimeError("db_pass=topsecret")

        @app.unary_stream()
        async def partial_stream(req: EchoReq) -> AsyncIterator[EchoResp]:
            yield EchoResp(reply="item1")
            raise GRPCError(grpc.StatusCode.RESOURCE_EXHAUSTED, "quota")

        return app

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)

    # debug=False
    async with ServerRunner(_build_app(False), cfg) as runner:
        sd = runner.bound_services[0].service_descriptor
        assert sd is not None
        age_cls = message_factory.GetMessageClass(
            sd.methods_by_name["CheckAge"].input_type
        )
        echo_cls = message_factory.GetMessageClass(
            sd.methods_by_name["Crash"].input_type
        )
        resp_cls = message_factory.GetMessageClass(
            sd.methods_by_name["Crash"].output_type
        )

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as ch:
            # 1. Request ValidationError -> INVALID_ARGUMENT on both unary and stream_unary
            with pytest.raises(grpc.aio.AioRpcError) as e_age:
                await ch.unary_unary(
                    f"/{sd.full_name}/CheckAge",
                    request_serializer=age_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(age_cls(age=-1))
            assert e_age.value.code() == grpc.StatusCode.INVALID_ARGUMENT

            with pytest.raises(grpc.aio.AioRpcError) as e_ages:
                await ch.stream_unary(
                    f"/{sd.full_name}/CheckAges",
                    request_serializer=age_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(iter([age_cls(age=-1)]))
            assert e_ages.value.code() == grpc.StatusCode.INVALID_ARGUMENT

            # 2. ResponseValidationError -> INTERNAL masked
            with pytest.raises(grpc.aio.AioRpcError) as e_bad_resp:
                await ch.unary_unary(
                    f"/{sd.full_name}/BadResp",
                    request_serializer=echo_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(echo_cls(msg="x"))
            assert e_bad_resp.value.code() == grpc.StatusCode.INTERNAL
            assert e_bad_resp.value.details() == "Internal server error"

            # 3. Unhandled RuntimeError -> INTERNAL masked when debug=False
            with pytest.raises(grpc.aio.AioRpcError) as e_crash:
                await ch.unary_unary(
                    f"/{sd.full_name}/Crash",
                    request_serializer=echo_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(echo_cls(msg="x"))
            assert e_crash.value.code() == grpc.StatusCode.INTERNAL
            assert e_crash.value.details() == "Internal server error"

            # 4. Mid-stream GRPCError yields item 1 then aborts with RESOURCE_EXHAUSTED
            stream_call = ch.unary_stream(
                f"/{sd.full_name}/PartialStream",
                request_serializer=echo_cls.SerializeToString,
                response_deserializer=resp_cls.FromString,
            )(echo_cls(msg="x"))
            seen: list[str] = []
            with pytest.raises(grpc.aio.AioRpcError) as e_stream:
                async for item in stream_call:
                    seen.append(item.reply)
            assert seen == ["item1"]
            assert e_stream.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
            assert e_stream.value.details() == "quota"

    # debug=True exposes str(exc)
    async with ServerRunner(_build_app(True), cfg) as runner_dbg:
        sd_dbg = runner_dbg.bound_services[0].service_descriptor
        assert sd_dbg is not None
        echo_cls = message_factory.GetMessageClass(
            sd_dbg.methods_by_name["Crash"].input_type
        )
        resp_cls = message_factory.GetMessageClass(
            sd_dbg.methods_by_name["Crash"].output_type
        )
        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner_dbg.bound_port}"
        ) as ch:
            with pytest.raises(grpc.aio.AioRpcError) as e_dbg:
                await ch.unary_unary(
                    f"/{sd_dbg.full_name}/Crash",
                    request_serializer=echo_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(echo_cls(msg="x"))
            assert e_dbg.value.code() == grpc.StatusCode.INTERNAL
            assert e_dbg.value.details() == "db_pass=topsecret"


async def test_e2e_native_server_interceptor_and_access_log_redaction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    class EchoSecret(BaseModel):
        password: Annotated[str, ProtoField(1)]
        msg: Annotated[str, ProtoField(2)]

    order: list[str] = []

    class RecordingInterceptor(grpc.aio.ServerInterceptor):
        async def intercept_service(self, continuation, handler_call_details):
            order.append("interceptor")
            return await continuation(handler_call_details)

    def _build_app(access_log: bool | AccessLogMiddleware) -> FastGRPC:
        app = FastGRPC(
            name="LogSecretSvc",
            proto="stage3_access.proto",
            access_log=access_log,
        )
        app.add_interceptor(RecordingInterceptor())

        @app.middleware()
        async def app_mw(call_next, request, context: ServiceContext):
            order.append("app_mw")
            return await call_next(request, context)

        @app.unary_unary()
        async def echo_secret(req: EchoSecret) -> EchoResp:
            order.append("endpoint")
            return EchoResp(reply=req.msg)

        @app.unary_stream()
        async def stream_secret(req: EchoSecret) -> AsyncIterator[EchoResp]:
            for i in range(3):
                yield EchoResp(reply=f"{req.msg}-{i}")

        return app

    cfg = ServerConfig(host="127.0.0.1", port=0, reflection_enable=False)

    # Part A: default access_log=True (metadata-only)
    app_default = _build_app(True)
    async with ServerRunner(app_default, cfg) as runner:
        sd = runner.bound_services[0].service_descriptor
        assert sd is not None
        req_cls = message_factory.GetMessageClass(
            sd.methods_by_name["EchoSecret"].input_type
        )
        resp_cls = message_factory.GetMessageClass(
            sd.methods_by_name["EchoSecret"].output_type
        )

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner.bound_port}"
        ) as ch:
            with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
                r = await ch.unary_unary(
                    f"/{sd.full_name}/EchoSecret",
                    request_serializer=req_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(req_cls(password="supersecret123", msg="hi"))
                assert r.reply == "hi"
                assert order == ["interceptor", "app_mw", "endpoint"]

                items = [
                    x.reply
                    async for x in ch.unary_stream(
                        f"/{sd.full_name}/StreamSecret",
                        request_serializer=req_cls.SerializeToString,
                        response_deserializer=resp_cls.FromString,
                    )(req_cls(password="supersecret123", msg="hi"))
                ]
                assert items == ["hi-0", "hi-1", "hi-2"]

    assert len(caplog.records) == 2
    assert "status=OK" in caplog.records[0].message
    assert caplog.records[0].grpc_status == "OK"  # type: ignore[attr-defined]
    assert caplog.records[1].grpc_items_sent == 3  # type: ignore[attr-defined]
    assert "supersecret123" not in caplog.text

    caplog.clear()
    order.clear()

    # Part B: access_log=AccessLogMiddleware(log_payload=True) redacts secret fields
    app_payload = _build_app(AccessLogMiddleware(log_payload=True))
    async with ServerRunner(app_payload, cfg) as runner_p:
        sd_p = runner_p.bound_services[0].service_descriptor
        assert sd_p is not None
        req_cls = message_factory.GetMessageClass(
            sd_p.methods_by_name["EchoSecret"].input_type
        )
        resp_cls = message_factory.GetMessageClass(
            sd_p.methods_by_name["EchoSecret"].output_type
        )

        async with grpc.aio.insecure_channel(
            f"127.0.0.1:{runner_p.bound_port}"
        ) as ch:
            with caplog.at_level(logging.INFO, logger="fast_grpc.access"):
                r2 = await ch.unary_unary(
                    f"/{sd_p.full_name}/EchoSecret",
                    request_serializer=req_cls.SerializeToString,
                    response_deserializer=resp_cls.FromString,
                )(req_cls(password="supersecret123", msg="hi"))
                assert r2.reply == "hi"

    assert len(caplog.records) == 1
    assert "***REDACTED***" in caplog.text
    assert "hi" in caplog.text
    assert "supersecret123" not in caplog.text
