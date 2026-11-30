# -*- coding: utf-8 -*-
import asyncio
import base64
import zlib
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from google.protobuf import descriptor_pb2, descriptor_pool
from pydantic import BaseModel

from fast_grpc.client import (
    BaseAsyncClient,
    BaseSyncClient,
    ClientConfig,
    load_descriptor_pool,
)
from fast_grpc.descriptor import build_file_descriptor_proto
from fast_grpc.schema import FieldSchema, FileSchema, MessageSchema


class _EchoReq(BaseModel):
    msg: str = ""


class _EchoResp(BaseModel):
    msg: str = ""


def _make_echo_descriptor_set() -> tuple[bytes, descriptor_pb2.FileDescriptorSet]:
    schema = FileSchema(
        name="echo_test.proto",
        package="echo_test",
        dependencies=(),
        enums={},
        messages={
            "EchoReq": MessageSchema(
                name="EchoReq",
                fields=(FieldSchema(name="msg", number=1, kind="scalar", proto_type="string"),),
            ),
            "EchoResp": MessageSchema(
                name="EchoResp",
                fields=(FieldSchema(name="msg", number=1, kind="scalar", proto_type="string"),),
            ),
        },
        services=(),
    )
    fdp = build_file_descriptor_proto(schema)
    fds = descriptor_pb2.FileDescriptorSet()
    fds.file.append(fdp)
    return fds.SerializeToString(), fds


def test_client_config_validation():
    with pytest.raises(ValueError, match="positive"):
        ClientConfig(timeout=0)
    with pytest.raises(ValueError, match="positive"):
        ClientConfig(timeout=-1.5)

    with pytest.raises(ValueError, match="ssl_private_key"):
        ClientConfig(ssl_private_key=b"key")
    with pytest.raises(ValueError, match="ssl_certificate_chain"):
        ClientConfig(ssl_certificate_chain=b"cert")

    creds = grpc.ssl_channel_credentials()
    with pytest.raises(ValueError, match="credentials"):
        ClientConfig(credentials=creds, ssl_root_certificates=b"ca")
    with pytest.raises(ValueError, match="credentials"):
        ClientConfig(
            credentials=creds,
            ssl_private_key=b"key",
            ssl_certificate_chain=b"cert",
        )

    cfg = ClientConfig(
        target="example.com:443",
        ssl_root_certificates=b"ca",
        timeout=5.0,
        metadata=[("x-token", "abc")],
    )
    assert cfg.target == "example.com:443"
    assert cfg.timeout == 5.0


def test_client_constructor_conflicts():
    cfg = ClientConfig(target="127.0.0.1:9000")
    with pytest.raises(ValueError, match="config"):
        BaseAsyncClient("127.0.0.1:50051", config=cfg)
    with pytest.raises(ValueError, match="config"):
        BaseAsyncClient("other:50051", config=ClientConfig())
    with pytest.raises(ValueError, match="config"):
        BaseAsyncClient(config=cfg, timeout=1.0)
    with pytest.raises(ValueError, match="config"):
        BaseSyncClient(config=cfg, metadata=[("k", "v")])

    ext_channel = MagicMock()
    for kwargs in [
        {"ssl_root_certificates": b"ca"},
        {"ssl_private_key": b"k", "ssl_certificate_chain": b"c"},
        {"credentials": grpc.ssl_channel_credentials()},
        {"options": [("grpc.max_receive_message_length", 1024)]},
        {"interceptors": [MagicMock()]},
        {"compression": grpc.Compression.Gzip},
    ]:
        with pytest.raises(ValueError, match="external channel"):
            BaseAsyncClient(channel=ext_channel, **kwargs)
        with pytest.raises(ValueError, match="external channel"):
            BaseSyncClient(channel=ext_channel, **kwargs)

    # External channel + per-call timeout/metadata IS allowed
    c_async = BaseAsyncClient(channel=ext_channel, timeout=2.0, metadata=[("a", "b")])
    assert c_async._channel is ext_channel
    assert c_async._owns_channel is False


def test_async_client_lazy_creation_outside_loop_reuse_and_ownership():
    # Must succeed outside any running event loop (no channel created in __init__)
    client = BaseAsyncClient(
        "127.0.0.1:50051",
        metadata=[("x-default", "1")],
        timeout=10.0,
    )
    assert client._channel is None

    raw_fds, _ = _make_echo_descriptor_set()
    encoded = base64.b64encode(zlib.compress(raw_fds)).decode("ascii")
    pool = load_descriptor_pool(encoded)
    from google.protobuf import message_factory

    req_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("echo_test.EchoReq"))
    resp_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("echo_test.EchoResp"))

    recorded_calls = []

    def make_unary_unary(method, request_serializer=None, response_deserializer=None):
        async def _call(pb_req, *, timeout=None, metadata=None):
            recorded_calls.append((method, pb_req.msg, timeout, metadata))
            return resp_cls(msg=f"echo:{pb_req.msg}")

        return _call

    fake_channel = MagicMock()
    fake_channel.unary_unary.side_effect = make_unary_unary
    fake_channel.close = AsyncMock()

    async def _run():
        with patch("fast_grpc.client.grpc.aio.insecure_channel", return_value=fake_channel) as mock_ch:
            async with client as entered:
                assert entered is client
                assert mock_ch.call_count == 1
                ch1 = client._channel
                r1 = await client._unary_unary(
                    "/echo_test.Echo/Say",
                    _EchoReq(msg="hi"),
                    req_cls,
                    resp_cls,
                    _EchoResp,
                )
                r2 = await client._unary_unary(
                    "/echo_test.Echo/Say",
                    _EchoReq(msg="bye"),
                    req_cls,
                    resp_cls,
                    _EchoResp,
                    timeout=2.5,
                    metadata=[("x-call", "2")],
                )
                assert client._channel is ch1
                assert mock_ch.call_count == 1
                assert r1.msg == "echo:hi"
                assert r2.msg == "echo:bye"

                with pytest.raises(ValueError, match="positive"):
                    await client._unary_unary(
                        "/echo_test.Echo/Say",
                        _EchoReq(msg="bad"),
                        req_cls,
                        resp_cls,
                        _EchoResp,
                        timeout=0,
                    )

            # Idempotent close
            await client.close()
            assert fake_channel.close.await_count == 1
            assert client._channel is None

    asyncio.run(_run())
    assert recorded_calls[0][2] == 10.0
    assert recorded_calls[0][3] == (("x-default", "1"),)
    assert recorded_calls[1][2] == 2.5
    assert recorded_calls[1][3] == (("x-default", "1"), ("x-call", "2"))

    # External channel must NOT be closed
    ext_channel = MagicMock()
    ext_channel.close = AsyncMock()

    async def _run_ext():
        ext_client = BaseAsyncClient(channel=ext_channel)
        async with ext_client:
            pass
        await ext_client.close()
        assert ext_channel.close.await_count == 0

    asyncio.run(_run_ext())


def test_sync_client_intercept_channel_wrapping_and_close(tmp_path):
    interceptor = MagicMock()
    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(b"fake-ca-bytes")

    raw_channel = MagicMock()
    intercepted_channel = MagicMock()

    client = BaseSyncClient(
        "127.0.0.1:50052",
        interceptors=[interceptor],
        options=[("grpc.enable_retries", 0)],
        compression=grpc.Compression.Deflate,
    )
    assert client._channel is None

    with (
        patch("fast_grpc.client.grpc.insecure_channel", return_value=raw_channel) as mock_insec,
        patch("fast_grpc.client.grpc.intercept_channel", return_value=intercepted_channel) as mock_ic,
    ):
        with client as entered:
            assert entered is client
            mock_insec.assert_called_once_with(
                "127.0.0.1:50052",
                options=[("grpc.enable_retries", 0)],
                compression=grpc.Compression.Deflate,
            )
            mock_ic.assert_called_once_with(raw_channel, interceptor)
            assert client._channel is intercepted_channel

        raw_channel.close.assert_called_once()
        # Idempotent close
        client.close()
        raw_channel.close.assert_called_once()
        assert client._channel is None

    # Also verify secure channel from Path
    tls_client = BaseSyncClient(
        "127.0.0.1:50053",
        ssl_root_certificates=ca_file,
    )
    with (
        patch("fast_grpc.client.grpc.ssl_channel_credentials", return_value=MagicMock()) as mock_creds,
        patch("fast_grpc.client.grpc.secure_channel", return_value=raw_channel) as mock_sec,
    ):
        with tls_client:
            mock_creds.assert_called_once_with(
                root_certificates=b"fake-ca-bytes",
                private_key=None,
                certificate_chain=None,
            )
            mock_sec.assert_called_once()


def test_load_descriptor_pool_roundtrip_and_isolation():
    raw_fds, fds = _make_echo_descriptor_set()
    # Add duplicate entry to verify duplicate skipping
    fds_with_dup = descriptor_pb2.FileDescriptorSet()
    fds_with_dup.file.extend([fds.file[0], fds.file[0]])
    encoded = base64.b64encode(zlib.compress(fds_with_dup.SerializeToString())).decode("ascii")

    pool_a = load_descriptor_pool(encoded)
    pool_b = load_descriptor_pool(encoded)
    assert pool_a is not pool_b
    assert pool_a is not descriptor_pool.Default()

    desc_a = pool_a.FindMessageTypeByName("echo_test.EchoReq")
    desc_b = pool_b.FindMessageTypeByName("echo_test.EchoReq")
    assert desc_a is not desc_b
    assert desc_a.full_name == "echo_test.EchoReq"
    with pytest.raises(KeyError):
        descriptor_pool.Default().FindMessageTypeByName("echo_test.EchoReq")


def test_async_and_sync_streaming_helpers():
    from google.protobuf import message_factory

    raw_fds, _ = _make_echo_descriptor_set()
    encoded = base64.b64encode(zlib.compress(raw_fds)).decode("ascii")
    pool = load_descriptor_pool(encoded)
    req_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("echo_test.EchoReq"))
    resp_cls = message_factory.GetMessageClass(pool.FindMessageTypeByName("echo_test.EchoResp"))

    # Async streaming
    async_ch = MagicMock()

    def _aio_unary_stream(method, request_serializer=None, response_deserializer=None):
        def _call(pb_req, *, timeout=None, metadata=None):
            async def _gen():
                for suffix in ("a", "b"):
                    yield resp_cls(msg=f"{pb_req.msg}:{suffix}")

            return _gen()

        return _call

    def _aio_stream_unary(method, request_serializer=None, response_deserializer=None):
        async def _call(req_iter, *, timeout=None, metadata=None):
            parts = []
            if hasattr(req_iter, "__aiter__"):
                async for item in req_iter:
                    parts.append(item.msg)
            else:
                for item in req_iter:
                    parts.append(item.msg)
            return resp_cls(msg=",".join(parts))

        return _call

    def _aio_stream_stream(method, request_serializer=None, response_deserializer=None):
        def _call(req_iter, *, timeout=None, metadata=None):
            async def _gen():
                if hasattr(req_iter, "__aiter__"):
                    async for item in req_iter:
                        yield resp_cls(msg=f"s:{item.msg}")
                else:
                    for item in req_iter:
                        yield resp_cls(msg=f"s:{item.msg}")

            return _gen()

        return _call

    async_ch.unary_stream.side_effect = _aio_unary_stream
    async_ch.stream_unary.side_effect = _aio_stream_unary
    async_ch.stream_stream.side_effect = _aio_stream_stream

    async def _run_async():
        c = BaseAsyncClient(channel=async_ch)
        us = [
            r.msg
            async for r in c._unary_stream(
                "/echo_test.Echo/US", _EchoReq(msg="x"), req_cls, resp_cls, _EchoResp
            )
        ]
        assert us == ["x:a", "x:b"]

        async def _agen():
            yield _EchoReq(msg="1")
            yield _EchoReq(msg="2")

        su_list = await c._stream_unary(
            "/echo_test.Echo/SU", [_EchoReq(msg="p"), _EchoReq(msg="q")], req_cls, resp_cls, _EchoResp
        )
        su_agen = await c._stream_unary(
            "/echo_test.Echo/SU", _agen(), req_cls, resp_cls, _EchoResp
        )
        assert su_list.msg == "p,q"
        assert su_agen.msg == "1,2"

        ss = [
            r.msg
            async for r in c._stream_stream(
                "/echo_test.Echo/SS", _agen(), req_cls, resp_cls, _EchoResp
            )
        ]
        assert ss == ["s:1", "s:2"]

    asyncio.run(_run_async())

    # Sync streaming
    sync_ch = MagicMock()
    sync_ch.unary_unary.side_effect = lambda *a, **kw: (
        lambda pb_req, **ckw: resp_cls(msg=f"u:{pb_req.msg}")
    )
    sync_ch.unary_stream.side_effect = lambda *a, **kw: (
        lambda pb_req, **ckw: iter([resp_cls(msg=f"{pb_req.msg}:1"), resp_cls(msg=f"{pb_req.msg}:2")])
    )
    sync_ch.stream_unary.side_effect = lambda *a, **kw: (
        lambda req_iter, **ckw: resp_cls(msg=",".join(r.msg for r in req_iter))
    )
    sync_ch.stream_stream.side_effect = lambda *a, **kw: (
        lambda req_iter, **ckw: (resp_cls(msg=f"ss:{r.msg}") for r in req_iter)
    )

    sc = BaseSyncClient(channel=sync_ch)
    assert sc._unary_unary("/m", _EchoReq(msg="hi"), req_cls, resp_cls, _EchoResp).msg == "u:hi"
    assert [r.msg for r in sc._unary_stream("/m", _EchoReq(msg="z"), req_cls, resp_cls, _EchoResp)] == ["z:1", "z:2"]
    assert sc._stream_unary("/m", [_EchoReq(msg="a"), _EchoReq(msg="b")], req_cls, resp_cls, _EchoResp).msg == "a,b"
    assert [r.msg for r in sc._stream_stream("/m", [_EchoReq(msg="c")], req_cls, resp_cls, _EchoResp)] == ["ss:c"]

