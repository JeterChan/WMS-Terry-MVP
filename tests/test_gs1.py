from datetime import date

import pytest

from app.gs1 import GS1Data, GS1Error, parse_gs1

SAMPLE = GS1Data(
    gtin="04719886972191", lot="25M145", mfg_date=date(2026, 2, 4), exp_date=None, qty=None
)


def test_parenthesized_sample_label():
    assert parse_gs1("(01)04719886972191(11)260204(10)25M145") == SAMPLE


@pytest.mark.parametrize(
    "raw",
    [
        "0104719886972191112602041025M145",
        "]C10104719886972191112602041025M145",
        "]C10104719886972191112602041025M145\r\n",
        "(01)04719886972191 (11)260204 (10)25M145",
        "  (01) 04719886972191 (11) 260204 (10) 25M145 \n",
        "]C1(01)04719886972191(11)260204(10)25M145",
        "0104719886972191112602041025M145\x1d",
    ],
)
def test_scanner_variants_parse_to_the_same_result(raw):
    assert parse_gs1(raw) == SAMPLE


def test_lot_followed_by_expiry_with_group_separator():
    d = parse_gs1("010471988697219110ABC\x1d17271231")
    assert d.lot == "ABC" and d.exp_date == date(2027, 12, 31) and d.mfg_date is None


def test_expiry_before_lot_needs_no_separator():
    d = parse_gs1("0104719886972191172712311025M145")
    assert d.lot == "25M145" and d.exp_date == date(2027, 12, 31)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("(01)04719886972191(17)270200", date(2027, 2, 28)),
        ("(01)04719886972191(17)280200", date(2028, 2, 29)),  # leap year
        ("(01)04719886972191(17)261100", date(2026, 11, 30)),
        ("(01)04719886972191(11)260100", date(2026, 1, 31)),
        ("010471988697219117270200", date(2027, 2, 28)),
    ],
)
def test_day_00_means_last_day_of_month(raw, expected):
    d = parse_gs1(raw)
    assert (d.exp_date or d.mfg_date) == expected


def test_quantity_ai_30():
    assert parse_gs1("(01)04719886972191(30)5").qty == 5
    assert parse_gs1("0104719886972191" + "10L1\x1d30" + "12").qty == 12


def test_serial_number_ai_21_is_dropped():
    d = parse_gs1("(01)04719886972191(21)SN-99(10)25M145")
    assert d == GS1Data("04719886972191", "25M145", None, None, None)
    d = parse_gs1("010471988697219121SN99\x1d1025M145")
    assert d.lot == "25M145"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "hello",
        "(01)123",  # GTIN too short
        "(01)0471988697219X",  # GTIN not digits
        "(99)x",  # unsupported AI
        "(10)25M145",  # no GTIN
        "(01)04719886972191(99)zz",  # unsupported AI next to a good one
        "0104719886972191" + "99ABC",  # unsupported AI, unbracketed
        "(01)04719886972191(10)",  # empty lot
        "(01)04719886972191(10)A(10)B",  # repeated AI
        "(01)04719886972191(11)261301",  # month 13
        "(01)04719886972191(11)260231",  # 31 Feb
        "(01)04719886972191(17)26AB01",  # date not digits
        "(01)04719886972191(30)abc",  # quantity not a number
        "(01)04719886972191(30)0",  # quantity not positive
        "0104719886972191" + "11260",  # date truncated
        "junk(01)04719886972191",  # text before the first AI
        "(01)04719886972191" + "x" * 500,  # absurdly long scan
    ],
)
def test_invalid_input_raises(raw):
    with pytest.raises(GS1Error):
        parse_gs1(raw)


def test_error_messages_are_user_facing_chinese():
    with pytest.raises(GS1Error, match="GTIN"):
        parse_gs1("(10)25M145")
    with pytest.raises(GS1Error, match="不支援"):
        parse_gs1("(99)x")


@pytest.mark.parametrize(
    "raw",
    [
        "(01)04719886972191(10)AB\x00CD",
        "0104719886972191" + "10AB\x00CD",
        "(01)04719886972191(10)AB\tCD",
        "(01)04719886972191(10)AB\nCD",
        "(01)04719886972191(10)AB\x7fCD",
    ],
)
def test_control_characters_are_refused(raw):
    with pytest.raises(GS1Error, match="控制字元"):
        parse_gs1(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "(01)04719886972191(240)X",
        "(01)04719886972191(3103)000500",
        "(01)04719886972191(10)AB(C)D",
        "(01)04719886972191(10)L1(",
        "(01)04719886972191 (ABC)",
    ],
)
def test_bracketed_text_must_be_fully_understood(raw):
    with pytest.raises(GS1Error):
        parse_gs1(raw)


def test_a_leading_control_character_is_refused():
    with pytest.raises(GS1Error):
        parse_gs1("\x0001" + "04719886972191")


def test_line_breaks_between_bracketed_groups_are_fine():
    assert parse_gs1("(01)04719886972191\r\n(11)260204\n(10)25M145") == SAMPLE


@pytest.mark.parametrize(
    "raw",
    [
        "0104719886972191" + "10AB(C)D",
        "]C10104719886972191" + "10AB(C)D",
        "0104719886972191" + "10AB(C)D" + "\r\n",
        "0104719886972191" + "10AB(C)D\x1d17271231",
    ],
)
def test_raw_scanner_lot_may_contain_parentheses(raw):
    d = parse_gs1(raw)
    assert d.lot == "AB(C)D"
    assert d.exp_date == (date(2027, 12, 31) if "17271231" in raw else None)


def test_raw_lot_with_a_control_character_is_still_refused():
    with pytest.raises(GS1Error):
        parse_gs1("0104719886972191" + "10AB(C)\x00D")
