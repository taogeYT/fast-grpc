import time
from types import SimpleNamespace
from typing import Any, Callable

import grpc
from google.protobuf.message import Message
from google.protobuf.message_factory import GetMessageClass


class ServiceContext:
    def __init__(
        self,
        grpc_context: grpc.aio.ServicerContext[Any, Any],
        method: Any,
        method_descriptor: Any,
        *,
        timeout: float | None = None,
    ) -> None:
        self.grpc_context = grpc_context
        self.service_method = method
        self.method_descriptor = method_descriptor
        self.input_type: type[Message] = GetMessageClass(method_descriptor.input_type)
        self.output_type: type[Message] = GetMessageClass(method_descriptor.output_type)
        self.timeout = timeout
        self._start_time = time.monotonic()
        self._metadata_all: dict[str, list[str | bytes]] | None = None
        self._metadata: dict[str, str | bytes] | None = None
        self.state: SimpleNamespace = SimpleNamespace()
        self._status_code: grpc.StatusCode = grpc.StatusCode.OK
        self._status_details: str = ""

    @property
    def status_code(self) -> grpc.StatusCode:
        return self._status_code

    @property
    def status_details(self) -> str:
        return self._status_details

    @property
    def is_server_streaming(self) -> bool:
        return bool(getattr(self.service_method, "is_response_iterable", False))

    @property
    def is_client_streaming(self) -> bool:
        return bool(getattr(self.service_method, "is_request_iterable", False))

    @property
    def full_method_name(self) -> str:
        containing_service = getattr(self.method_descriptor, "containing_service", None)
        service_name = getattr(containing_service, "full_name", None)
        method_name = getattr(self.method_descriptor, "name", None)
        if isinstance(service_name, str) and isinstance(method_name, str):
            return f"/{service_name}/{method_name}"
        fallback_name = getattr(self.service_method, "name", "")
        return f"/{fallback_name}"

    def _record_status(self, code: grpc.StatusCode, details: str = "") -> None:
        self._status_code = code
        self._status_details = details

    @property
    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._start_time

    @property
    def elapsed_time(self) -> int:
        return int(self.elapsed_seconds * 1000)

    @property
    def metadata_all(self) -> dict[str, list[str | bytes]]:
        if self._metadata_all is None:
            grouped: dict[str, list[str | bytes]] = {}
            for item in self.grpc_context.invocation_metadata() or ():
                if isinstance(item, tuple):
                    key, value = item
                else:
                    key, value = item.key, item.value
                grouped.setdefault(key, []).append(value)
            self._metadata_all = grouped
        return self._metadata_all

    @property
    def metadata(self) -> dict[str, str | bytes]:
        if self._metadata is None:
            self._metadata = {k: values[-1] for k, values in self.metadata_all.items()}
        return self._metadata

    def get_metadata(self, key: str) -> list[str | bytes]:
        return list(self.metadata_all.get(key, ()))

    def time_remaining(self) -> float:
        return self.grpc_context.time_remaining()

    def invocation_metadata(self) -> Any:
        return self.grpc_context.invocation_metadata()

    def peer(self) -> str:
        return self.grpc_context.peer()

    async def abort(self, code: grpc.StatusCode, details: str) -> None:
        self._record_status(code, details)
        await self.grpc_context.abort(code, details)

    def set_code(self, code: grpc.StatusCode) -> None:
        self._status_code = code
        self.grpc_context.set_code(code)

    def set_details(self, details: str) -> None:
        self._status_details = details
        self.grpc_context.set_details(details)

    async def send_initial_metadata(self, initial_metadata: Any) -> None:
        await self.grpc_context.send_initial_metadata(initial_metadata)

    def set_trailing_metadata(self, trailing_metadata: Any) -> None:
        self.grpc_context.set_trailing_metadata(trailing_metadata)

    def cancelled(self) -> bool:
        return self.grpc_context.cancelled()

    def done(self) -> bool:
        return self.grpc_context.done()

    def add_done_callback(self, callback: Callable[..., Any]) -> None:
        self.grpc_context.add_done_callback(callback)

    def set_compression(self, compression: grpc.Compression) -> None:
        self.grpc_context.set_compression(compression)
