"""稳定的错误码与 CLI 退出码。"""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 2
EXIT_SERVICE = 3
EXIT_REJECTED = 4
EXIT_NOT_FOUND = 5
EXIT_STREAM = 6
EXIT_ENGINE = 7
EXIT_UNKNOWN = 8
EXIT_NOT_FINAL = 10

_EXIT_BY_CODE = {
    "internal_error": EXIT_INTERNAL,
    "invalid_argument": EXIT_USAGE,
    "service_unavailable": EXIT_SERVICE,
    "storage_failure": EXIT_SERVICE,
    "request_conflict": EXIT_REJECTED,
    "session_busy": EXIT_REJECTED,
    "stale_controller": EXIT_REJECTED,
    "not_controller": EXIT_REJECTED,
    "wrong_target": EXIT_REJECTED,
    "binding_mismatch": EXIT_REJECTED,
    "permission_denied": EXIT_REJECTED,
    "isolation_unverified": EXIT_REJECTED,
    "not_found": EXIT_NOT_FOUND,
    "event_gap": EXIT_STREAM,
    "cursor_ahead": EXIT_STREAM,
    "slow_consumer": EXIT_STREAM,
    "engine_unavailable": EXIT_ENGINE,
    "engine_protocol_error": EXIT_ENGINE,
    "auth_required": EXIT_ENGINE,
    "resume_failed": EXIT_ENGINE,
    "delivery_unknown": EXIT_UNKNOWN,
}


class XBError(Exception):
    """带稳定错误码、可跨越 CLI 与服务边界的错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        stage: str | None = None,
        retryable: bool = False,
        next_step: str | None = None,
        ids: dict[str, Any] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.stage = stage
        self.retryable = retryable
        self.next_step = next_step
        self.ids = ids or {}
        self.details = details or {}

    @property
    def exit_code(self) -> int:
        return _EXIT_BY_CODE.get(self.code, EXIT_INTERNAL)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "stage": self.stage,
            "retryable": self.retryable,
            "next": self.next_step,
            "ids": self.ids,
            "details": self.details,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "XBError":
        return cls(
            d.get("code") or "internal_error",
            d.get("message") or "",
            stage=d.get("stage"),
            retryable=bool(d.get("retryable")),
            next_step=d.get("next"),
            ids=d.get("ids") or {},
            details=d.get("details") or {},
        )
