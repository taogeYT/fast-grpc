import grpc
import pytest
from pydantic import BaseModel, ValidationError

from fast_grpc.exceptions import GRPCError, ResponseValidationError


def test_grpc_error_valid_and_invalid_codes():
    err = GRPCError(
        grpc.StatusCode.NOT_FOUND,
        "user 42 missing",
        trailing_metadata=[("x-reason", "missing")],
    )
    assert err.code == grpc.StatusCode.NOT_FOUND
    assert err.details == "user 42 missing"
    assert err.trailing_metadata == (("x-reason", "missing"),)
    assert "NOT_FOUND" in str(err)
    assert "user 42 missing" in str(err)

    default_err = GRPCError()
    assert default_err.code == grpc.StatusCode.INTERNAL
    assert default_err.details == ""
    assert default_err.trailing_metadata is None

    with pytest.raises(ValueError, match="OK"):
        GRPCError(grpc.StatusCode.OK, "invalid")
    with pytest.raises(ValueError, match="StatusCode"):
        GRPCError("NOT_FOUND")  # type: ignore[arg-type]


def test_response_validation_error_wraps_validation_error():
    class M(BaseModel):
        count: int

    with pytest.raises(ValidationError) as exc_info:
        M.model_validate({"count": "not-an-int"})
    wrapped = ResponseValidationError(exc_info.value)
    assert wrapped.validation_error is exc_info.value
