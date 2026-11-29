from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import grpc
from pydantic import ValidationError

if TYPE_CHECKING:
    from fast_grpc.context import ServiceContext


class GRPCError(Exception):
    """First-class gRPC application error mapped to a gRPC status code and details."""

    code: grpc.StatusCode
    details: str
    trailing_metadata: tuple[tuple[str, str | bytes], ...] | None

    def __init__(
        self,
        code: grpc.StatusCode = grpc.StatusCode.INTERNAL,
        details: str = "",
        *,
        trailing_metadata: Sequence[tuple[str, str | bytes]] | None = None,
    ) -> None:
        if not isinstance(code, grpc.StatusCode):
            raise ValueError(f"Expected grpc.StatusCode, got {code!r}")
        if code == grpc.StatusCode.OK:
            raise ValueError("GRPCError status code cannot be OK")
        self.code = code
        self.details = details
        self.trailing_metadata = (
            tuple(trailing_metadata) if trailing_metadata is not None else None
        )
        message = f"{code.name}: {details}" if details else code.name
        super().__init__(message)


class ResponseValidationError(Exception):
    """Raised when a server endpoint's return value fails response_model validation."""

    validation_error: ValidationError

    def __init__(self, validation_error: ValidationError) -> None:
        self.validation_error = validation_error
        super().__init__(str(validation_error))


ExceptionHandler = Callable[[Any, "ServiceContext"], Awaitable[GRPCError | None]]
