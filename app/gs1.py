"""GS1-128 scan parsing: a pure function from scanner text to lot data.

Accepts what scanner guns and people actually produce: an optional symbology
prefix (``]C1``), trailing newline, bracketed ``(01)...(10)...`` text with
optional spaces, or the raw element string with or without ``\\x1d`` group
separators after variable-length fields.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date

MAX_SCAN_LENGTH = 200  # a real label is well under 100 characters
GROUP_SEPARATOR = "\x1d"

# Supported application identifiers. Fixed lengths are given; None = variable.
_FIXED = {"01": 14, "11": 6, "17": 6}
_VARIABLE = {"10", "21", "30"}
_SUPPORTED = set(_FIXED) | _VARIABLE
_MAX_QTY_DIGITS = 8

_SYMBOLOGY_PREFIX = re.compile(r"^\][A-Za-z][0-9A-Za-z]")
# Control characters never belong in a lot number (PostgreSQL also refuses NUL in text).
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_AI_OPEN = re.compile(r"\s*\((\d+)\)")


class GS1Error(ValueError):
    """The scanned text is not a barcode we can read (message is shown to the user)."""


@dataclass(frozen=True)
class GS1Data:
    gtin: str
    lot: str | None
    mfg_date: date | None
    exp_date: date | None
    qty: int | None


def _fields_from_brackets(text: str) -> dict[str, str]:
    """Read `(AI)value` groups; the whole text must be consumed by supported groups."""
    fields: dict[str, str] = {}
    pos = 0
    while pos < len(text):
        opening = _AI_OPEN.match(text, pos)
        if opening is None:
            raise GS1Error("無法辨識條碼格式")
        pos = opening.end()
        end = text.find("(", pos)
        end = len(text) if end == -1 else end
        _store(fields, opening.group(1), text[pos:end].strip().strip(GROUP_SEPARATOR).strip())
        pos = end
    return fields


def _fields_from_elements(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    pos = 0
    while pos < len(text):
        if text[pos] == GROUP_SEPARATOR:  # some scanners also send one after fixed fields
            pos += 1
            continue
        ai = text[pos : pos + 2]
        if not ai.isdigit():
            raise GS1Error("無法辨識條碼格式")
        pos += 2
        if ai not in _SUPPORTED:
            raise GS1Error(f"不支援的條碼欄位 AI ({ai})")
        if ai in _FIXED:
            value = text[pos : pos + _FIXED[ai]]
            if len(value) < _FIXED[ai]:
                raise GS1Error(f"條碼欄位 ({ai}) 長度不足")
            pos += _FIXED[ai]
        else:
            end = text.find(GROUP_SEPARATOR, pos)
            end = len(text) if end == -1 else end
            value, pos = text[pos:end], end
        _store(fields, ai, value.strip())
    return fields


def _store(fields: dict[str, str], ai: str, value: str) -> None:
    if ai not in _SUPPORTED:
        raise GS1Error(f"不支援的條碼欄位 AI ({ai})")
    if ai in fields:
        raise GS1Error(f"條碼欄位 ({ai}) 重複")
    if not value:
        raise GS1Error(f"條碼欄位 ({ai}) 是空的")
    if _CONTROL.search(value):
        raise GS1Error("條碼含有控制字元")
    fields[ai] = value


def _parse_date(ai: str, value: str) -> date:
    if not (value.isascii() and value.isdigit() and len(value) == 6):
        raise GS1Error(f"條碼日期 ({ai}) 格式錯誤")
    year, month, day = 2000 + int(value[:2]), int(value[2:4]), int(value[4:6])
    if not 1 <= month <= 12:
        raise GS1Error(f"條碼日期 ({ai}) 格式錯誤")
    if day == 0:  # GS1: DD = 00 means the last day of the month
        day = calendar.monthrange(year, month)[1]
    try:
        return date(year, month, day)
    except ValueError:
        raise GS1Error(f"條碼日期 ({ai}) 格式錯誤") from None


def _parse_qty(value: str) -> int:
    if not (value.isascii() and value.isdigit() and len(value) <= _MAX_QTY_DIGITS and int(value) > 0):
        raise GS1Error("條碼數量 (30) 必須是正整數")
    return int(value)


def parse_gs1(raw: str) -> GS1Data:
    text = raw.strip()
    if len(text) > MAX_SCAN_LENGTH:
        raise GS1Error("掃描內容過長")
    text = _SYMBOLOGY_PREFIX.sub("", text, count=1).strip()
    if not text:
        raise GS1Error("沒有掃描內容")
    fields = _fields_from_brackets(text) if text.startswith("(") else _fields_from_elements(text)

    gtin = fields.get("01")
    if gtin is None:
        raise GS1Error("條碼缺少 GTIN (01)")
    if not (gtin.isascii() and gtin.isdigit() and len(gtin) == 14):
        raise GS1Error("GTIN (01) 必須是 14 位數字")
    return GS1Data(
        gtin=gtin,
        lot=fields.get("10"),
        mfg_date=_parse_date("11", fields["11"]) if "11" in fields else None,
        exp_date=_parse_date("17", fields["17"]) if "17" in fields else None,
        qty=_parse_qty(fields["30"]) if "30" in fields else None,
    )
