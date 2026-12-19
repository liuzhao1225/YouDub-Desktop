"""Structured media operation errors consumed by the worker protocol."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """Common application error with an HTTP status and JSON envelope."""

    def __init__(self, status_code: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        error: dict[str, Any] = {"code": code, "message": message}
        if details is not None:
            error["details"] = details
        self.content = {"error": error}

    def to_payload(self) -> dict[str, Any]:
        return self.content


class ApiError(AppError):
    def __init__(
        self, status_code: int, code: str, message: str, *,
        field: str | None = None, stage: str | None = None,
        action: str = "adjust_settings",
    ) -> None:
        super().__init__(status_code, code, message)
        self.content["error"].update(field=field, stage=stage, action=action)


class OperationCancelledError(Exception):
    """Raised when the host cancels an in-flight media operation."""

    def __init__(self, code: str = "CANCELLED", message: str = "The host cancelled this invocation.") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
