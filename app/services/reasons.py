"""Free-text reasons typed by the warehouse clerk: one guard for every kind of reason."""

from app.services.errors import InvalidInput
from app.textutil import has_control_chars

MAX_REASON_LENGTH = 500


def clean_reason(reason: str | None) -> str | None:
    """The trimmed reason, or None when blank; control characters and over-long text are refused."""
    reason = (reason or "").strip()
    if has_control_chars(reason):
        raise InvalidInput("原因不可包含控制字元")
    if len(reason) > MAX_REASON_LENGTH:
        raise InvalidInput(f"原因不可超過 {MAX_REASON_LENGTH} 字")
    return reason or None
