"""Small text guards shared by the parser and the services."""

import re

# C0 and C1 control characters. PostgreSQL refuses NUL in text columns and the others
# only ever come from damaged scans or pasted junk.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def has_control_chars(text: str) -> bool:
    return _CONTROL.search(text) is not None


def strip_control_chars(text: str) -> str:
    return _CONTROL.sub("", text)
