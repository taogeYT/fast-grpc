# -*- coding: utf-8 -*-
import base64
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar

import grpc
from google.protobuf import descriptor_pb2, descriptor_pool
from google.protobuf.message import Message
from pydantic import BaseModel

from fast_grpc.codec import message_to_pydantic, pydantic_to_message

MetadataType = Sequence[tuple[str, str | bytes]]

TResp = TypeVar("TResp", bound=BaseModel)
_TAsyncClient = TypeVar("_TAsyncClient", bound="BaseAsyncClient")
_TSyncClient = TypeVar("_TSyncClient", bound="BaseSyncClient")

_UNSET: Any = object()


def _validate_timeout(timeout: float | None) -> None:
    if timeout is not None and (isinstance(timeout, bool) or timeout <= 0):
        raise ValueError("timeout must be positive")


def load_descriptor_pool(encoded_descriptor_set: str) -> descriptor_pool.DescriptorPool:
    """Decode a base64+zlib FileDescriptorSet into a fresh isolated DescriptorPool."""
    compressed = base64.b64decode(encoded_descriptor_set.encode("ascii"))
    raw = zlib.decompress(compressed)
    fds = descriptor_pb2.FileDescriptorSet.FromString(raw)
    pool = descriptor_pool.DescriptorPool()
    for fdp in fds.file:
        try:
            pool.FindFileByName(fdp.name)
        except KeyError:
            pool.AddSerializedFile(fdp.SerializeToString())
    return pool


@dataclass
class ClientConfig:
    """Configuration for gRPC client transport, TLS/mTLS, metadata, and interceptors."""

    target: str = "127.0.0.1:50051"
    ssl_root_certificates: str | Path | bytes | None = None
    ssl_private_key: str | Path | bytes | None = None
    ssl_certificate_chain: str | Path | bytes | None = None
    credentials: grpc.ChannelCredentials | None = None
    timeout: float | None = None
    metadata: MetadataType | None = None
    options: Sequence[tuple[str, Any]] | None = None
    interceptors: Sequence[Any] | None = None
    compression: grpc.Compression | None = None

    def __post_init__(self) -> None:
        _validate_timeout(self.timeout)
        if bool(self.ssl_private_key) != bool(self.ssl_certificate_chain):
            raise ValueError(
                "Both ssl_private_key and ssl_certificate_chain must be provided together"
            )
        if self.credentials is not None and any(
            val is not None
            for val in (
                self.ssl_root_certificates,
                self.ssl_private_key,
                self.ssl_certificate_chain,
            )
        ):
            raise ValueError(
                "Cannot combine explicit credentials with ssl_root_certificates, "
                "ssl_private_key, or ssl_certificate_chain"
            )


def _read_pem_bytes(value: str | Path | bytes | None) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    return Path(value).read_bytes()


def _resolve_credentials(config: ClientConfig) -> grpc.ChannelCredentials | None:
    if config.credentials is not None:
        return config.credentials
    if any(
        val is not None
        for val in (
            config.ssl_root_certificates,
            config.ssl_private_key,
            config.ssl_certificate_chain,
        )
    ):
        return grpc.ssl_channel_credentials(
            root_certificates=_read_pem_bytes(config.ssl_root_certificates),
            private_key=_read_pem_bytes(config.ssl_private_key),
            certificate_chain=_read_pem_bytes(config.ssl_certificate_chain),
        )
    return None


def _build_client_config(
    *,
    target: Any,
    config: ClientConfig | None,
    channel: Any,
    ssl_root_certificates: str | Path | bytes | None,
    ssl_private_key: str | Path | bytes | None,
    ssl_certificate_chain: str | Path | bytes | None,
    credentials: grpc.ChannelCredentials | None,
    timeout: float | None,
    metadata: MetadataType | None,
    options: Sequence[tuple[str, Any]] | None,
    interceptors: Sequence[Any] | None,
    compression: grpc.Compression | None,
) -> ClientConfig:
    has_shortcut = target is not _UNSET or any(
        val is not None
        for val in (
            ssl_root_certificates,
            ssl_private_key,
            ssl_certificate_chain,
            credentials,
            timeout,
            metadata,
            options,
            interceptors,
            compression,
        )
    )
    if config is not None:
        if has_shortcut:
            raise ValueError(
                "Cannot combine 'config' with individual client keyword arguments"
            )
        resolved = config
    else:
        resolved = ClientConfig(
            target="127.0.0.1:50051" if target is _UNSET else target,
            ssl_root_certificates=ssl_root_certificates,
            ssl_private_key=ssl_private_key,
            ssl_certificate_chain=ssl_certificate_chain,
            credentials=credentials,
            timeout=timeout,
            metadata=metadata,
            options=options,
            interceptors=interceptors,
            compression=compression,
        )

    if channel is not None and any(
        val is not None
        for val in (
            resolved.ssl_root_certificates,
            resolved.ssl_private_key,
            resolved.ssl_certificate_chain,
            resolved.credentials,
            resolved.options,
            resolved.interceptors,
            resolved.compression,
        )
    ):
        raise ValueError(
            "Cannot specify channel construction options (ssl_*, credentials, "
            "options, interceptors, compression) when passing an external channel"
        )
    return resolved


def _adapt_async_requests(
    requests: AsyncIterable[BaseModel] | Iterable[BaseModel],
    req_cls: type[Message],
) -> AsyncIterator[Message] | Iterator[Message]:
    if isinstance(requests, AsyncIterable):

        async def _async_gen() -> AsyncIterator[Message]:
            async for item in requests:
                yield pydantic_to_message(item, req_cls)

        return _async_gen()

    def _sync_gen() -> Iterator[Message]:
        for item in requests:
            yield pydantic_to_message(item, req_cls)

    return _sync_gen()


class _BaseClientMixin:
    """Shared configuration and per-call option resolution for sync and async clients."""

    _config: ClientConfig
    _owns_channel: bool

    def _init_config(
        self,
        *,
        target: Any,
        config: ClientConfig | None,
        channel: Any,
        ssl_root_certificates: str | Path | bytes | None,
        ssl_private_key: str | Path | bytes | None,
        ssl_certificate_chain: str | Path | bytes | None,
        credentials: grpc.ChannelCredentials | None,
        timeout: float | None,
        metadata: MetadataType | None,
        options: Sequence[tuple[str, Any]] | None,
        interceptors: Sequence[Any] | None,
        compression: grpc.Compression | None,
    ) -> None:
        self._config = _build_client_config(
            target=target,
            config=config,
            channel=channel,
            ssl_root_certificates=ssl_root_certificates,
            ssl_private_key=ssl_private_key,
            ssl_certificate_chain=ssl_certificate_chain,
            credentials=credentials,
            timeout=timeout,
            metadata=metadata,
            options=options,
            interceptors=interceptors,
            compression=compression,
        )
        self._owns_channel = channel is None

    def _resolve_timeout(self, timeout: float | None) -> float | None:
        if timeout is not None:
            _validate_timeout(timeout)
            return timeout
        return self._config.timeout

    def _resolve_metadata(
        self, metadata: MetadataType | None
    ) -> tuple[tuple[str, str | bytes], ...] | None:
        merged = tuple(self._config.metadata or ()) + tuple(metadata or ())
        return merged or None


class BaseAsyncClient(_BaseClientMixin):
    """Reusable async gRPC client base with lazy single-channel HTTP/2 reuse."""

    def __init__(
        self,
        target: str = _UNSET,
        *,
        config: ClientConfig | None = None,
        channel: grpc.aio.Channel | None = None,
        ssl_root_certificates: str | Path | bytes | None = None,
        ssl_private_key: str | Path | bytes | None = None,
        ssl_certificate_chain: str | Path | bytes | None = None,
        credentials: grpc.ChannelCredentials | None = None,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[Any] | None = None,
        compression: grpc.Compression | None = None,
    ) -> None:
        self._init_config(
            target=target,
            config=config,
            channel=channel,
            ssl_root_certificates=ssl_root_certificates,
            ssl_private_key=ssl_private_key,
            ssl_certificate_chain=ssl_certificate_chain,
            credentials=credentials,
            timeout=timeout,
            metadata=metadata,
            options=options,
            interceptors=interceptors,
            compression=compression,
        )
        self._channel: grpc.aio.Channel | None = channel

    def _ensure_channel(self) -> grpc.aio.Channel:
        if self._channel is not None:
            return self._channel
        creds = _resolve_credentials(self._config)
        if creds is not None:
            self._channel = grpc.aio.secure_channel(
                self._config.target,
                creds,
                options=self._config.options,
                compression=self._config.compression,
                interceptors=self._config.interceptors,
            )
        else:
            self._channel = grpc.aio.insecure_channel(
                self._config.target,
                options=self._config.options,
                compression=self._config.compression,
                interceptors=self._config.interceptors,
            )
        return self._channel

    async def close(self) -> None:
        """Close the owned gRPC channel idempotently."""
        if self._owns_channel and self._channel is not None:
            await self._channel.close()
            self._channel = None

    async def __aenter__(self: _TAsyncClient) -> _TAsyncClient:
        self._ensure_channel()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _unary_unary(
        self,
        method: str,
        request: BaseModel,
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> TResp:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.unary_unary(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        pb_resp = await call(
            pydantic_to_message(request, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        return message_to_pydantic(pb_resp, resp_model)

    async def _unary_stream(
        self,
        method: str,
        request: BaseModel,
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> AsyncIterator[TResp]:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.unary_stream(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        stream = call(
            pydantic_to_message(request, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        async for pb_resp in stream:
            yield message_to_pydantic(pb_resp, resp_model)

    async def _stream_unary(
        self,
        method: str,
        requests: AsyncIterable[BaseModel] | Iterable[BaseModel],
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> TResp:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.stream_unary(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        pb_resp = await call(
            _adapt_async_requests(requests, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        return message_to_pydantic(pb_resp, resp_model)

    async def _stream_stream(
        self,
        method: str,
        requests: AsyncIterable[BaseModel] | Iterable[BaseModel],
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> AsyncIterator[TResp]:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.stream_stream(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        stream = call(
            _adapt_async_requests(requests, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        async for pb_resp in stream:
            yield message_to_pydantic(pb_resp, resp_model)


class BaseSyncClient(_BaseClientMixin):
    """Reusable sync gRPC client base with lazy single-channel HTTP/2 reuse."""

    def __init__(
        self,
        target: str = _UNSET,
        *,
        config: ClientConfig | None = None,
        channel: grpc.Channel | None = None,
        ssl_root_certificates: str | Path | bytes | None = None,
        ssl_private_key: str | Path | bytes | None = None,
        ssl_certificate_chain: str | Path | bytes | None = None,
        credentials: grpc.ChannelCredentials | None = None,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[Any] | None = None,
        compression: grpc.Compression | None = None,
    ) -> None:
        self._init_config(
            target=target,
            config=config,
            channel=channel,
            ssl_root_certificates=ssl_root_certificates,
            ssl_private_key=ssl_private_key,
            ssl_certificate_chain=ssl_certificate_chain,
            credentials=credentials,
            timeout=timeout,
            metadata=metadata,
            options=options,
            interceptors=interceptors,
            compression=compression,
        )
        self._channel: grpc.Channel | None = channel
        self._raw_channel: grpc.Channel | None = None

    def _ensure_channel(self) -> grpc.Channel:
        if self._channel is not None:
            return self._channel
        creds = _resolve_credentials(self._config)
        if creds is not None:
            raw = grpc.secure_channel(
                self._config.target,
                creds,
                options=self._config.options,
                compression=self._config.compression,
            )
        else:
            raw = grpc.insecure_channel(
                self._config.target,
                options=self._config.options,
                compression=self._config.compression,
            )
        self._raw_channel = raw
        if self._config.interceptors:
            self._channel = grpc.intercept_channel(raw, *self._config.interceptors)
        else:
            self._channel = raw
        return self._channel

    def close(self) -> None:
        """Close the owned underlying gRPC channel idempotently."""
        if self._owns_channel:
            target_ch = (
                self._raw_channel if self._raw_channel is not None else self._channel
            )
            if target_ch is not None:
                target_ch.close()
            self._raw_channel = None
            self._channel = None

    def __enter__(self: _TSyncClient) -> _TSyncClient:
        self._ensure_channel()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def _unary_unary(
        self,
        method: str,
        request: BaseModel,
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> TResp:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.unary_unary(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        pb_resp = call(
            pydantic_to_message(request, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        return message_to_pydantic(pb_resp, resp_model)

    def _unary_stream(
        self,
        method: str,
        request: BaseModel,
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> Iterator[TResp]:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.unary_stream(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        stream = call(
            pydantic_to_message(request, req_cls),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        for pb_resp in stream:
            yield message_to_pydantic(pb_resp, resp_model)

    def _stream_unary(
        self,
        method: str,
        requests: Iterable[BaseModel],
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> TResp:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.stream_unary(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        pb_resp = call(
            (pydantic_to_message(item, req_cls) for item in requests),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        return message_to_pydantic(pb_resp, resp_model)

    def _stream_stream(
        self,
        method: str,
        requests: Iterable[BaseModel],
        req_cls: type[Message],
        resp_cls: type[Message],
        resp_model: type[TResp],
        *,
        timeout: float | None = None,
        metadata: MetadataType | None = None,
    ) -> Iterator[TResp]:
        resolved_timeout = self._resolve_timeout(timeout)
        resolved_metadata = self._resolve_metadata(metadata)
        channel = self._ensure_channel()
        call = channel.stream_stream(
            method,
            request_serializer=req_cls.SerializeToString,
            response_deserializer=resp_cls.FromString,
        )
        stream = call(
            (pydantic_to_message(item, req_cls) for item in requests),
            timeout=resolved_timeout,
            metadata=resolved_metadata,
        )
        for pb_resp in stream:
            yield message_to_pydantic(pb_resp, resp_model)
