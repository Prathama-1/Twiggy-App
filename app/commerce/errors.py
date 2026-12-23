"""Domain errors with stable machine-readable codes, shared by the REST API and the MCP tools."""

from typing import Any


class TwiggyError(Exception):
    http_status = 400

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, **({"details": self.details} if self.details else {})}}


class NotFound(TwiggyError):
    http_status = 404


class GuardrailViolation(TwiggyError):
    """Raised when an action would break the user's diet, allergens or a spending limit."""

    http_status = 422


class ConfirmationError(TwiggyError):
    """Raised when place_order is attempted without a valid confirmation."""

    http_status = 409
