"""Independent verification of ticket #7「借出規則」 (spec #1, stories 31-36 and the shared constraints).

Maps to docs/test-plans/ticket-07.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the page seam); migration and race tests use a
migrated SQLite *file*, with one session per thread so that requests really overlap.

The oracle for "today plus one year" is written independently of `loans.add_one_year`.
"""

import ast
import html
import inspect
import re
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app.db import Base, make_engine
from app.models import User
from app.repositories import Repositories
from app.repositories.movements import MovementRepo
from app.services import documents, inventory, loans
from app.services.catalog import EcRow, bind_gtin, import_items, resolve_scan
from app.services.errors import (
    AlreadySubmitted,
    EmptyDocument,
    ExpiryReasonRequired,
    InvalidInput,
    ReasonRequired,
    WrongSourceWarehouse,
)

# the file-backed fixtures of the #6 verification are reused, not copied
import test_ticket06_unit as t6

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"

GTIN = "04719886972191"  # bound to A1
GTIN2 = "09876543210982"  # bound to A2
GTIN3 = "00000000000017"  # never bound: unlisted items
CJK = re.compile(r"[一-鿿]")
CO = "冠亞暫存倉"
CO2 = "天誠寄存倉"
H = "林口長庚"
TODAY = date(2026, 12, 15)
XSS = '"><img src=x onerror=alert(1)>'


# ------------------------------------------------------------------------------------ helpers


@pytest.fixture
def filedb(tmp_path):
    f = t6.make_filedb(tmp_path)
    yield f
    f.engine.dispose()


def lab(lot, gtin=GTIN, exp=None, mfg=None):
    s = f"(01){gtin}"
    if lot is not None:
        s += f"(10){lot}"
    if mfg:
        s += f"(11){mfg}"
    if exp:
        s += f"(17){exp}"
    return s


def yymmdd(d: date) -> str:
    return d.strftime("%y%m%d")


def sc(repos, lot, gtin=GTIN, exp=None, mfg=None):
    return resolve_scan(repos, lab(lot, gtin, exp, mfg))


def one_year_later(d: date) -> date:
    """Independent oracle: the same calendar day next year; 2/29 becomes 2/28."""
    if (d.month, d.day) == (2, 29):
        return date(d.year + 1, 2, 28)
    return date(d.year + 1, d.month, d.day)


def tray(repos, warehouse, tray_no):
    return {
        (b.item_code, b.lot): b.qty
        for b in inventory.tray_content(repos, warehouse, tray_no)
    }


def loose(repos, warehouse=CO):
    return {
        (b.item_code, b.lot): b.qty for b in inventory.content(repos, warehouse, None)
    }


def lot_total(repos, warehouse, item, lot):
    return inventory.lot_qty(repos, warehouse, item, lot)


def ledger(session):
    return [
        tuple(r)
        for r in session.execute(
            text(
                "select id, document_id, item_code, lot, mfg_date, exp_date, qty, from_wh, from_tray,"
                " to_wh, to_tray, reverses_id, created_by from movements order by id"
            )
        )
    ]


def moves_of(session, document_id):
    return [r for r in ledger(session) if r[1] == document_id]


def lines_state(loan):
    return [
        (
            ln.item_code,
            ln.lot,
            ln.qty,
            ln.confirmed_qty,
            ln.source,
            ln.source_tray,
            ln.removed,
            ln.reason,
            ln.expiry_reason,
        )
        for ln in loan.lines
    ]


def raw_one(session, sql, **params):
    return session.execute(text(sql), params).scalar()


@pytest.fixture
def master(repos, user):
    import_items(
        repos, [EcRow("A1", "脊椎螺釘", "6.0x50", {}), EcRow("A2", "骨板", "", {})]
    )
    bind_gtin(repos, GTIN, "A1", user)
    bind_gtin(repos, GTIN2, "A2", user)


def baseline(repos, user, tray_no, pieces, company=CO):
    """A submitted 期初; pieces are lots, or (lot, exp, gtin) tuples."""
    doc = documents.create_baseline(repos, company, tray_no, user)
    for p in pieces:
        lot, exp, gtin = (p, None, GTIN) if isinstance(p, str) else p
        documents.add_line(repos, doc, sc(repos, lot, gtin, exp))
    documents.submit_simple(repos, doc, user)
    return doc


def inbound(repos, user, pieces, supplier="冠亞倉"):
    doc = documents.create_inbound(repos, supplier, None, user)
    for p in pieces:
        lot, exp, gtin = (p, None, GTIN) if isinstance(p, str) else p
        documents.add_line(repos, doc, sc(repos, lot, gtin, exp))
    documents.submit_simple(repos, doc, user)


def put(repos, user, warehouse, item, lot, qty, tray_no=None):
    """Force a balance: qty > 0 comes from 期初, qty < 0 leaves to 已使用 (negative sums are allowed)."""
    frm, to = (
        (("期初", None), (warehouse, tray_no))
        if qty > 0
        else ((warehouse, tray_no), ("已使用", None))
    )
    inventory.post(
        repos,
        document=SimpleNamespace(id=None),
        specs=[inventory.MoveSpec(item, lot, None, None, abs(qty), frm, to)],
        user=user,
    )
    repos.commit()


def start(repos, user, tray_no="S1", frm=CO, to=H):
    return loans.start_loan(repos, frm, to, tray_no, user)


def give_back(repos, user, loan, keep):
    """Stand-in for the return of #8: of the loan's tray at the hospital, `keep` ({lot: qty}) comes back, the rest is consumed."""
    ret = documents.create_document(
        repos,
        "return",
        loan.to_wh,
        loan.from_wh,
        user,
        tray_no=loan.tray_no,
        loan_id=loan.id,
    )
    specs = []
    for b in inventory.tray_content(repos, loan.to_wh, loan.tray_no):
        back = min(keep.get(b.lot, 0), b.qty)
        for qty, dest in (
            (back, (loan.from_wh, loan.tray_no)),
            (b.qty - back, ("已使用", None)),
        ):
            if qty:
                specs.append(
                    inventory.MoveSpec(
                        b.item_code,
                        b.lot,
                        b.mfg_date,
                        b.exp_date,
                        qty,
                        (loan.to_wh, loan.tray_no),
                        dest,
                    )
                )
    inventory.post(repos, document=ret, specs=specs, user=user)
    repos.commit()


@pytest.fixture
def s1(repos, user, master):
    """S1 in 冠亞暫存倉: A1 L1 (exp 2028-06-30) x2, A1 L2 x1, A2 M1 x1."""
    baseline(
        repos,
        user,
        "S1",
        [("L1", "280630", GTIN), ("L1", "280630", GTIN), "L2", ("M1", None, GTIN2)],
    )


@pytest.fixture
def s2(repos, user, master):
    """S2 in 冠亞暫存倉: A1 L5 x2, A1 L1 (exp 2028-06-30) x1."""
    baseline(repos, user, "S2", ["L5", "L5", ("L1", "280630", GTIN)])


class FrozenDatetime(datetime):
    frozen = None

    @classmethod
    def now(cls, tz=None):
        return (
            cls.frozen.astimezone(tz)
            if tz is not None
            else cls.frozen.replace(tzinfo=None)
        )


@pytest.fixture
def freeze(monkeypatch):
    """freeze(utc_datetime): `loans.taipei_today()` now reads this instant."""

    def _freeze(utc_dt):
        FrozenDatetime.frozen = utc_dt
        monkeypatch.setattr(loans, "datetime", FrozenDatetime)

    return _freeze


# ==================================================================================== AC1 dates


TODAYS = [
    date(2026, 12, 15),
    date(2026, 1, 1),
    date(2026, 12, 31),
    date(2028, 2, 29),  # leap day
    date(2028, 2, 28),  # the day before a leap day
    date(2027, 2, 28),  # next year is a leap year
    date(2027, 3, 1),
    date(2025, 2, 28),
    date(2024, 2, 29),
    date(2096, 2, 29),
    date(2100, 2, 28),  # 2100 is not a leap year
    date(2099, 12, 31),
]


@pytest.mark.parametrize("today", TODAYS)
def test_the_warning_boundary_is_exactly_today_plus_one_year(today):
    target = one_year_later(today)
    day = timedelta(days=1)
    assert loans.add_one_year(today) == target
    assert loans.expiry_warning(target - day, today)  # one day short of a year: warns
    assert not loans.expiry_warning(target, today)  # exactly one year: does not
    assert not loans.expiry_warning(target + day, today)
    assert loans.expiry_warning(today, today)  # expires today
    assert loans.expiry_warning(
        today - day, today
    )  # already expired still warns (reason, not a block)
    assert loans.expiry_warning(date(2000, 1, 1), today)
    assert not loans.expiry_warning(None, today)


def test_add_one_year_agrees_with_the_independent_oracle_for_every_day_of_six_years():
    d = date(2024, 1, 1)
    while d <= date(2029, 12, 31):
        assert loans.add_one_year(d) == one_year_later(d), d
        d += timedelta(days=1)


def test_a_leap_day_plus_one_year_is_feb_28_never_mar_1():
    assert loans.add_one_year(date(2028, 2, 29)) == date(2029, 2, 28)
    assert loans.add_one_year(date(2024, 2, 29)) == date(2025, 2, 28)
    assert loans.add_one_year(date(2096, 2, 29)) == date(2097, 2, 28)
    assert loans.add_one_year(date(2027, 2, 28)) == date(2028, 2, 28)  # not Feb 29


@pytest.mark.parametrize(
    "today, exp, prompt",
    [
        (TODAY, "271214", True),  # one day short
        (TODAY, "271215", False),  # exactly one year
        (TODAY, "271216", False),
        (TODAY, "261215", True),  # a year ago: expired
        (
            TODAY,
            "261100",
            True,
        ),  # DD=00 means the end of the month: 2026-11-30, expired
        (TODAY, "271100", True),  # 2027-11-30 < 2027-12-15
        (TODAY, "271200", False),  # 2027-12-31
        (date(2028, 2, 29), "290227", True),
        (date(2028, 2, 29), "290228", False),  # leap day + one year = Feb 28
        (date(2028, 2, 29), "290301", False),
        (
            date(2027, 2, 28),
            "280228",
            False,
        ),  # Feb 28 + one year = Feb 28 of the leap year
        (date(2027, 2, 28), "280227", True),
        (date(2027, 2, 28), "280229", False),
    ],
)
def test_a_scan_asks_for_a_reason_exactly_when_the_expiry_is_before_today_plus_one_year(
    repos, user, s1, today, exp, prompt
):
    loan = start(repos, user)
    piece = sc(repos, "NEW", exp=exp)
    if prompt:
        with pytest.raises(ExpiryReasonRequired) as e:
            loans.add_loan_scan(repos, loan, piece, today=today)
        assert str(e.value) == "效期剩不到一年，請填原因"
        assert [ln.lot for ln in loan.lines] == ["L1", "L2", "M1"]
        line = loans.add_loan_scan(
            repos, loan, piece, expiry_reason="急件", today=today
        )
        assert line.expiry_reason == "急件"
    else:
        line = loans.add_loan_scan(repos, loan, piece, today=today)
        assert line.expiry_reason is None


def test_only_a_manufacture_date_is_never_checked_however_old(repos, user, s1):
    loan = start(repos, user)
    line = loans.add_loan_scan(
        repos, loan, sc(repos, "OLD", mfg="000101"), today=TODAY
    )  # made in the year 2000
    assert (line.mfg_date, line.exp_date, line.expiry_reason) == (
        date(2000, 1, 1),
        None,
        None,
    )
    nothing = loans.add_loan_scan(repos, loan, sc(repos, "NODATE"), today=TODAY)
    assert nothing.expiry_reason is None


def test_a_label_with_both_dates_is_checked_on_its_expiry(repos, user, s1):
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(
            repos, loan, sc(repos, "BOTH", exp="270101", mfg="250101"), today=TODAY
        )


def test_taipei_today_is_the_wall_calendar_of_utc_plus_8(freeze):
    freeze(datetime(2026, 12, 15, 15, 59, 59, tzinfo=timezone.utc))
    assert loans.taipei_today() == date(2026, 12, 15)  # 23:59:59 in Taipei
    freeze(datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc))
    assert loans.taipei_today() == date(2026, 12, 16)  # 00:00:00 in Taipei
    freeze(datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc))
    assert loans.taipei_today() == date(2027, 1, 1)
    freeze(datetime(2028, 2, 28, 16, 30, 0, tzinfo=timezone.utc))
    assert loans.taipei_today() == date(2028, 2, 29)


def test_taipei_today_matches_a_real_zone_database():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        zone = zoneinfo.ZoneInfo("Asia/Taipei")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database")
    before = datetime.now(zone).date()
    got = loans.taipei_today()
    after = datetime.now(zone).date()
    assert before <= got <= after


def test_the_default_today_of_a_scan_is_taiwan_time_not_utc(repos, user, s1, freeze):
    """16:30 UTC on 12/15 is already 12/16 in Taiwan: exp 2027-12-15 is one day short of a year there."""
    freeze(datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc))
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(
            repos, loan, sc(repos, "T1", exp="271215")
        )  # no `today`: the default is read
    assert (
        loans.add_loan_scan(repos, loan, sc(repos, "T2", exp="271216")).expiry_reason
        is None
    )
    freeze(
        datetime(2026, 12, 15, 15, 59, tzinfo=timezone.utc)
    )  # 23:59 on 12/15 in Taiwan
    assert (
        loans.add_loan_scan(repos, loan, sc(repos, "T3", exp="271215")).expiry_reason
        is None
    )
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, sc(repos, "T4", exp="271214"))


# ==================================================================================== AC1 reasons


@pytest.mark.parametrize("blank", [None, "", " ", "   ", "　", "　 　", " ", " "])
def test_a_blank_expiry_reason_never_lets_the_piece_in(repos, user, s1, blank):
    loan = start(repos, user)
    before = lines_state(loan)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(
            repos, loan, sc(repos, "R1", exp="270101"), expiry_reason=blank, today=TODAY
        )
    assert lines_state(loan) == before


@pytest.mark.parametrize(
    "bad", ["a\x00b", "a\tb", "a\nb", "a\rb", "a\x7fb", "a\x85b", "x" * 501, "字" * 501]
)
def test_a_control_character_or_501_characters_is_an_invalid_expiry_reason(
    repos, user, s1, bad
):
    loan = start(repos, user)
    before = lines_state(loan)
    with pytest.raises(InvalidInput):
        loans.add_loan_scan(
            repos, loan, sc(repos, "R1", exp="270101"), expiry_reason=bad, today=TODAY
        )
    assert lines_state(loan) == before


@pytest.mark.parametrize(
    "given, kept",
    [
        ("急件", "急件"),
        ("  急件  ", "急件"),
        ("　急件　", "急件"),
        ("x" * 500, "x" * 500),
        ("字" * 500, "字" * 500),
        ("a b  c", "a b  c"),
        (XSS, XSS),  # stored as typed; escaped when shown
        ("🙂 ok", "🙂 ok"),
    ],
)
def test_a_good_expiry_reason_is_stored_trimmed_on_that_line_in_its_own_column(
    repos, user, s1, given, kept
):
    loan = start(repos, user)
    line = loans.add_loan_scan(
        repos, loan, sc(repos, "R1", exp="270101"), expiry_reason=given, today=TODAY
    )
    assert line.expiry_reason == kept
    stored = raw_one(
        repos.session,
        "select expiry_reason from document_lines where id = :i",
        i=line.id,
    )
    assert stored == kept
    assert line.reason is None  # the unlisted-item reason column is separate


def test_the_expiry_reason_stays_on_its_own_line_only(repos, user, s1):
    loan = start(repos, user)
    a = loans.add_loan_scan(
        repos, loan, sc(repos, "R1", exp="270101"), expiry_reason="甲", today=TODAY
    )
    b = loans.add_loan_scan(
        repos, loan, sc(repos, "R2", exp="270102"), expiry_reason="乙", today=TODAY
    )
    c = loans.add_loan_scan(repos, loan, sc(repos, "R3", exp="300101"), today=TODAY)
    assert (a.expiry_reason, b.expiry_reason, c.expiry_reason) == ("甲", "乙", None)
    assert [ln.expiry_reason for ln in loan.lines if ln.source == "prefill"] == [
        None,
        None,
        None,
    ]
    loans.submit_loan(repos, loan, user)
    reasons = {
        ln.lot: ln.expiry_reason
        for ln in documents.get_document(repos, loan.id, "loan").lines
    }
    assert reasons == {
        "L1": None,
        "L2": None,
        "M1": None,
        "R1": "甲",
        "R2": "乙",
        "R3": None,
    }


def test_a_reason_given_for_a_piece_that_needs_none_is_dropped(repos, user, s1):
    loan = start(repos, user)
    line = loans.add_loan_scan(
        repos, loan, sc(repos, "R1", exp="300101"), expiry_reason="沒必要", today=TODAY
    )
    assert line.expiry_reason is None
    only_mfg = loans.add_loan_scan(
        repos, loan, sc(repos, "R2", mfg="200101"), expiry_reason="沒必要", today=TODAY
    )
    assert only_mfg.expiry_reason is None


def test_every_scan_of_a_near_expiry_piece_needs_its_own_reason(repos, user, s1):
    loan = start(repos, user)
    loans.add_loan_scan(
        repos, loan, sc(repos, "R1", exp="270101"), expiry_reason="急件", today=TODAY
    )
    with pytest.raises(
        ExpiryReasonRequired
    ):  # the same lot again: the reason is not remembered
        loans.add_loan_scan(repos, loan, sc(repos, "R1", exp="270101"), today=TODAY)
    assert [ln.lot for ln in loan.lines].count("R1") == 1


def test_a_near_expiry_rescan_of_a_prefilled_piece_needs_a_reason_and_keeps_the_prefill_count(
    repos, user, master
):
    baseline(repos, user, "S9", [("N1", "270101", GTIN), ("N1", "270101", GTIN)])
    loan = start(repos, user, "S9")
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, sc(repos, "N1", exp="270101"), today=TODAY)
    assert (loan.lines[0].confirmed_qty, len(loan.lines)) == (0, 1)
    line = loans.add_loan_scan(
        repos, loan, sc(repos, "N1", exp="270101"), expiry_reason="急件", today=TODAY
    )
    assert (line.id, line.confirmed_qty, line.expiry_reason, len(loan.lines)) == (
        loan.lines[0].id,
        1,
        "急件",
        1,
    )


def test_prefilled_near_expiry_lines_that_are_not_rescanned_ship_without_a_reason_observation(
    repos, user, master
):
    """Observation: the rule is on scanning (story 34); what the tray already holds is shipped as it is."""
    baseline(repos, user, "S9", [("N1", "270101", GTIN)])
    loan = start(repos, user, "S9")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S9") == {("A1", "N1"): 1}
    assert loan.lines[0].expiry_reason is None


def test_the_expiry_check_comes_before_the_unlisted_item_reason_and_before_the_source_check(
    repos, user, s1
):
    inbound(
        repos, user, [("LX", None, GTIN)], supplier="天誠倉"
    )  # LX is held only by the other company warehouse
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, sc(repos, "LX", exp="270101"), today=TODAY)
    with pytest.raises(WrongSourceWarehouse):  # with the reason the next rule speaks
        loans.add_loan_scan(
            repos,
            loan,
            sc(repos, "LX", exp="270101"),
            expiry_reason="急件",
            today=TODAY,
        )
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(
            repos, loan, sc(repos, "U1", GTIN3, "270101"), reason="新品", today=TODAY
        )
    with pytest.raises(ReasonRequired):
        loans.add_loan_scan(
            repos,
            loan,
            sc(repos, "U1", GTIN3, "270101"),
            expiry_reason="急件",
            today=TODAY,
        )
    assert (
        raw_one(repos.session, "select count(*) from items where code like 'UNREG-%'")
        == 0
    )
    line = loans.add_loan_scan(
        repos,
        loan,
        sc(repos, "U1", GTIN3, "270101"),
        reason="新品",
        expiry_reason="急件",
        today=TODAY,
    )
    assert (line.reason, line.expiry_reason) == ("新品", "急件")


def test_a_refused_expiry_scan_changes_nothing_in_the_database(repos, user, s1):
    loan = start(repos, user)
    snapshot = (
        ledger(repos.session),
        lines_state(loan),
        raw_one(repos.session, "select count(*) from document_lines"),
    )
    for _ in range(3):
        with pytest.raises(ExpiryReasonRequired):
            loans.add_loan_scan(repos, loan, sc(repos, "R1", exp="270101"), today=TODAY)
    assert (
        ledger(repos.session),
        lines_state(loan),
        raw_one(repos.session, "select count(*) from document_lines"),
    ) == snapshot


# ==================================================================================== AC3 wrong source


@pytest.mark.parametrize(
    "src, other, refused",
    [
        (0, 0, False),  # found nowhere: allowed
        (1, 0, False),
        (0, 1, True),
        (0, 7, True),
        (-1, 1, True),
        (-5, 2, True),
        (1, 1, False),  # the source still has it
        (5, -1, False),
        (0, -1, False),  # the other one is negative: not "> 0"
        (-1, -1, False),
        (-1, 0, False),
    ],
)
def test_the_refusal_is_exactly_source_at_most_zero_and_other_above_zero(
    repos, user, s1, src, other, refused
):
    if src:
        put(repos, user, CO, "A1", "LX", src)
    if other:
        put(repos, user, CO2, "A1", "LX", other)
    loan = start(repos, user)
    before = (ledger(repos.session), lines_state(loan))
    if refused:
        with pytest.raises(WrongSourceWarehouse) as e:
            loans.add_loan_scan(repos, loan, sc(repos, "LX"), today=TODAY)
        assert str(e.value) == f"此材料不在 {CO}，目前在 {CO2}"
        assert (e.value.source, e.value.elsewhere) == (CO, CO2)
        assert CJK.search(str(e.value))
        assert (ledger(repos.session), lines_state(loan)) == before
    else:
        line = loans.add_loan_scan(repos, loan, sc(repos, "LX"), today=TODAY)
        assert (line.lot, line.source) == ("LX", "scan")


def test_the_check_is_symmetric_for_a_loan_from_the_other_company_warehouse(
    repos, user, master
):
    baseline(repos, user, "T1", ["L1"], company=CO2)
    put(repos, user, CO, "A1", "LY", 3)
    loan = start(repos, user, "T1", frm=CO2)
    with pytest.raises(WrongSourceWarehouse) as e:
        loans.add_loan_scan(repos, loan, sc(repos, "LY"))
    assert str(e.value) == f"此材料不在 {CO2}，目前在 {CO}"


def test_a_lot_held_in_a_tray_of_the_other_warehouse_counts_as_held_there(
    repos, user, s1
):
    baseline(repos, user, "T1", ["LZ"], company=CO2)
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, start(repos, user), sc(repos, "LZ"))


def test_a_lot_at_a_hospital_or_used_up_is_not_in_a_company_warehouse(repos, user, s1):
    put(
        repos, user, H, "A1", "LH", 4
    )  # a hospital holds it, nobody in the company does
    put(repos, user, "已使用", "A1", "LU", 4)
    loan = start(repos, user, "S1", to="台北長庚")
    assert loans.add_loan_scan(repos, loan, sc(repos, "LH")).source == "scan"
    assert loans.add_loan_scan(repos, loan, sc(repos, "LU")).source == "scan"


def test_the_check_is_per_item_not_by_the_lot_name_alone(repos, user, s1):
    put(repos, user, CO2, "A2", "LX", 3)  # the other warehouse holds LX of item A2
    loan = start(repos, user)
    assert (
        loans.add_loan_scan(repos, loan, sc(repos, "LX")).source == "scan"
    )  # this is item A1
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(
            repos, loan, sc(repos, "LX", GTIN2)
        )  # item A2 is the one over there


def test_lot_names_are_compared_exactly(repos, user, s1):
    put(repos, user, CO2, "A1", "LX", 3)
    loan = start(repos, user)
    assert (
        loans.add_loan_scan(repos, loan, sc(repos, "lx")).source == "scan"
    )  # another lot
    assert loans.add_loan_scan(repos, loan, sc(repos, "LX2")).source == "scan"
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, loan, sc(repos, "LX"))


def test_dates_do_not_make_a_lot_another_lot_for_the_source_check(repos, user, s1):
    inbound(repos, user, [("LX", "300101", GTIN)], supplier="天誠倉")
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(
            repos, start(repos, user), sc(repos, "LX", exp="310630"), today=TODAY
        )


def test_a_lot_without_a_lot_number_cannot_be_judged_and_is_let_through(
    repos, user, s1
):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, sc(repos, None), today=TODAY)
    assert (line.lot, line.source) == (None, "scan")
    loans.submit_loan(repos, loan, user)  # and it ships


def test_a_refused_scan_leaves_the_loan_usable_and_a_later_scan_of_the_same_lot_is_allowed_once_the_source_has_it(
    repos, user, s1
):
    inbound(repos, user, ["LX"], supplier="天誠倉")
    loan = start(repos, user)
    for _ in range(2):
        with pytest.raises(WrongSourceWarehouse):
            loans.add_loan_scan(repos, loan, sc(repos, "LX"))
    inbound(repos, user, ["LX"])  # the source warehouse receives it
    assert loans.add_loan_scan(repos, loan, sc(repos, "LX")).source == "scan"
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S1")[("A1", "LX")] == 1
    assert (
        lot_total(repos, CO2, "A1", "LX") == 1
    )  # the other warehouse's piece never moved


def test_a_refused_unlisted_piece_leaves_no_placeholder_item_behind(repos, user, s1):
    # the other warehouse holds a piece of an unlisted item (its placeholder item already exists)
    repos.items.get_or_create_unregistered(GTIN3)
    repos.commit()
    put(repos, user, CO2, f"UNREG-{GTIN3}", "UL", 2)
    loan = start(repos, user)
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, loan, sc(repos, "UL", GTIN3), reason="新品")
    assert [ln.lot for ln in loan.lines] == ["L1", "L2", "M1"]
    assert lot_total(repos, CO, f"UNREG-{GTIN3}", "UL") == 0


def test_a_refused_unlisted_piece_of_an_unknown_gtin_does_not_create_the_placeholder(repos, user, s1):
    other = "00000000000024"
    put(repos, user, CO2, "A1", "UL2", 1)
    loan = start(repos, user)
    # a lot of an unlisted GTIN cannot be held elsewhere (its placeholder would exist), so the source rule
    # is only reachable for existing placeholders; here the expiry rule refuses before anything is created
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, sc(repos, "UL2", other, "270101"), reason="新品", today=TODAY)
    assert raw_one(repos.session, "select count(*) from items where code = :c", c=f"UNREG-{other}") == 0


def test_a_prefilled_rescan_is_never_refused_by_the_source_check(repos, user, s1):
    put(repos, user, CO2, "A1", "L2", 5)  # the other warehouse also holds L2
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, sc(repos, "L2"))
    assert (line.source, line.confirmed_qty) == ("prefill", 1)


def test_the_source_check_sees_a_piece_shipped_by_an_earlier_loan_as_gone(
    repos, user, s1
):
    """The loose 'L7' piece goes out on loan 1; loan 2 scanning it again finds the source empty and the other full."""
    inbound(repos, user, ["L7"])
    first = start(repos, user)
    loans.add_loan_scan(repos, first, sc(repos, "L7"))
    loans.submit_loan(repos, first, user)
    put(repos, user, CO2, "A1", "L7", 1)
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(repos, start(repos, user, "S2"), sc(repos, "L7"))


def test_wrong_source_on_a_borrowing_scan_too(repos, user, s1, s2):
    inbound(repos, user, ["LX"], supplier="天誠倉")
    with pytest.raises(WrongSourceWarehouse):
        loans.add_loan_scan(
            repos, start(repos, user), sc(repos, "LX"), source_tray="S2"
        )


# ==================================================================================== AC4 移出此件


@pytest.mark.parametrize("why", loans.REMOVE_REASONS)
def test_each_of_the_four_reasons_moves_the_piece_to_loose_stock_and_is_kept_on_the_line(
    repos, user, s1, why
):
    loan = start(repos, user)
    l2 = next(ln for ln in loan.lines if ln.lot == "L2")
    loans.remove_line(repos, l2, why)
    assert (l2.removed, l2.reason) == (True, why)
    assert (
        raw_one(
            repos.session, "select reason from document_lines where id = :i", i=l2.id
        )
        == why
    )
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S1") == {("A1", "L1"): 2, ("A2", "M1"): 1}
    assert tray(repos, CO, "S1") == {}
    assert loose(repos) == {("A1", "L2"): 1}


def test_the_reasons_are_exactly_the_four_in_the_specified_order():
    assert loans.REMOVE_REASONS == ("效期換貨", "破損", "挪到其他出貨盤", "其他")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        " ",
        "damaged",
        "破損 ",
        " 破損",
        "破损",
        "效期",
        "其它",
        "other",
        "x" * 600,
        "破損\x00",
        "破損\n其他",
    ],
)
def test_any_other_remove_reason_is_refused_and_nothing_changes(repos, user, s1, bad):
    loan = start(repos, user)
    before = (lines_state(loan), ledger(repos.session))
    with pytest.raises(InvalidInput) as e:
        loans.remove_line(repos, loan.lines[0], bad)
    assert CJK.search(str(e.value))
    assert (lines_state(loan), ledger(repos.session)) == before


def test_a_removed_line_leaves_the_tray_in_one_movement_and_never_touches_the_hospital(
    repos, user, s1
):
    loan = start(repos, user)
    loans.remove_line(repos, next(ln for ln in loan.lines if ln.lot == "L1"), "破損")
    before = len(ledger(repos.session))
    assert before == 4  # the baseline only: removing writes nothing yet
    loans.submit_loan(repos, loan, user)
    rows = moves_of(repos.session, loan.id)
    removed = [r for r in rows if r[3] == "L1"]
    assert [(r[6], r[7], r[8], r[9], r[10]) for r in removed] == [
        (2, CO, "S1", CO, None)
    ]
    assert {r[3] for r in rows if r[9] == H} == {"L2", "M1"}
    assert all(
        r[11] is None and r[12] == user.id and r[1] == loan.id for r in rows
    )  # no reversal, operator kept


def test_removing_a_line_does_not_touch_the_quantities_or_confirmation_of_the_others(
    repos, user, s1
):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L1", exp="280630"), today=TODAY)
    l1 = next(ln for ln in loan.lines if ln.lot == "L1")
    loans.remove_line(repos, next(ln for ln in loan.lines if ln.lot == "L2"), "其他")
    assert (l1.qty, l1.confirmed_qty, l1.removed) == (2, 1, False)
    m1 = next(ln for ln in loan.lines if ln.lot == "M1")
    assert (m1.qty, m1.confirmed_qty, m1.removed) == (1, 0, False)


def test_a_line_confirmed_then_removed_ships_nothing_and_a_removed_line_cannot_be_confirmed_any_more(
    repos, user, s1
):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L1", exp="280630"), today=TODAY)
    l1 = next(ln for ln in loan.lines if ln.lot == "L1")
    loans.remove_line(repos, l1, "效期換貨")
    assert l1.confirmed_qty == 1  # the mark is kept, the line is out
    again = loans.add_loan_scan(repos, loan, sc(repos, "L1", exp="280630"), today=TODAY)
    assert (again.source, again.id != l1.id, l1.confirmed_qty) == ("scan", True, 1)


def test_remove_then_rescan_then_submit_ships_the_rescanned_piece_from_loose_stock(
    repos, user, s1
):
    loan = start(repos, user)
    l1 = next(ln for ln in loan.lines if ln.lot == "L1")
    loans.remove_line(repos, l1, "破損")
    loans.add_loan_scan(repos, loan, sc(repos, "L1", exp="280630"), today=TODAY)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S1")[("A1", "L1")] == 1
    assert (
        loose(repos)[("A1", "L1")] == 1
    )  # two came out of the tray, one went back in from loose
    assert (
        lot_total(repos, CO, "A1", "L1") == 1 and lot_total(repos, H, "A1", "L1") == 1
    )


def test_remove_every_line_but_add_one_scan_ships_just_that_one(repos, user, s1):
    loan = start(repos, user)
    for line in list(loan.lines):
        loans.remove_line(repos, line, "挪到其他出貨盤")
    with pytest.raises(EmptyDocument) as e:
        loans.submit_loan(repos, loan, user)
    assert CJK.search(str(e.value)) and loan.status == "draft"
    inbound(repos, user, ["LNEW"])
    loans.add_loan_scan(repos, loan, sc(repos, "LNEW"))
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S1") == {("A1", "LNEW"): 1}
    assert tray(repos, CO, "S1") == {}
    assert loose(repos) == {("A1", "L1"): 2, ("A1", "L2"): 1, ("A2", "M1"): 1}


def test_a_removal_cannot_be_repeated_and_the_removed_line_cannot_be_edited_or_deleted(
    repos, user, s1
):
    loan = start(repos, user)
    line = loan.lines[0]
    loans.remove_line(repos, line, "破損")
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, line, "其他")
    assert line.reason == "破損"  # the first reason stands
    with pytest.raises(InvalidInput):
        documents.set_qty(repos, line, 1)
    with pytest.raises(InvalidInput):
        documents.delete_line(repos, line)


def test_removal_is_for_prefilled_lines_of_a_draft_loan_only(repos, user, s1):
    loan = start(repos, user)
    added = loans.add_loan_scan(repos, loan, sc(repos, "NEWLOT"))
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, added, "破損")
    assert added.removed is False
    base = documents.create_baseline(repos, CO, "S7", user)
    line = documents.add_line(repos, base, sc(repos, "L1"))
    with pytest.raises(InvalidInput):
        loans.remove_line(repos, line, "破損")
    prefilled = loan.lines[0]
    loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        loans.remove_line(repos, prefilled, "破損")
    assert prefilled.removed is False


def test_removing_a_line_of_two_pieces_takes_both_pieces_out_observation(
    repos, user, s1
):
    """Observation: 「移出此件」 works per line (item+lot), not per piece; to keep one of two, scan the keeper again."""
    loan = start(repos, user)
    loans.remove_line(repos, next(ln for ln in loan.lines if ln.lot == "L1"), "破損")
    loans.add_loan_scan(repos, loan, sc(repos, "L1", exp="280630"), today=TODAY)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, H, "S1")[("A1", "L1")] == 1


def test_a_removed_piece_can_ride_on_a_later_loan_as_loose_stock(repos, user, s1):
    first = start(repos, user)
    loans.remove_line(repos, next(ln for ln in first.lines if ln.lot == "L2"), "破損")
    loans.submit_loan(repos, first, user)
    second = start(repos, user, "S5", to="台北長庚")
    line = loans.add_loan_scan(
        repos, second, sc(repos, "L2")
    )  # the source warehouse holds it again, loose
    loans.submit_loan(repos, second, user)
    assert tray(repos, "台北長庚", "S5") == {("A1", "L2"): 1}
    assert line.source == "scan" and loose(repos) == {}


# ==================================================================================== AC5 borrowing


def test_a_borrowed_piece_leaves_the_named_tray_and_not_loose_stock(
    repos, user, s1, s2
):
    inbound(repos, user, ["L5", "L5"])  # loose stock also has L5
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    assert (line.source, line.source_tray, line.qty) == ("scan", "S2", 1)
    assert tray(repos, CO, "S2") == {
        ("A1", "L5"): 2,
        ("A1", "L1"): 1,
    }  # nothing moves before submit
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO, "S2") == {("A1", "L5"): 1, ("A1", "L1"): 1}
    assert tray(repos, H, "S1")[("A1", "L5")] == 1
    assert loose(repos) == {("A1", "L5"): 2}  # untouched
    (move,) = [r for r in moves_of(repos.session, loan.id) if r[3] == "L5"]
    assert (move[7], move[8], move[9], move[10], move[6]) == (CO, "S2", H, "S1", 1)


def test_several_pieces_from_several_trays_in_one_loan(repos, user, s1, s2):
    baseline(repos, user, "S3", ["L6", "L6"])
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.add_loan_scan(repos, loan, sc(repos, "L6"), source_tray="S3")
    loans.add_loan_scan(
        repos, loan, sc(repos, "L6")
    )  # loose: S3 is not named; the source goes negative
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO, "S2") == {("A1", "L1"): 1}
    assert tray(repos, CO, "S3") == {("A1", "L6"): 1}
    assert (
        tray(repos, H, "S1")[("A1", "L5")] == 2
        and tray(repos, H, "S1")[("A1", "L6")] == 2
    )
    assert loose(repos) == {("A1", "L6"): -1}


def test_borrowing_does_not_confirm_a_prefilled_line_of_the_same_lot(
    repos, user, s1, s2
):
    loan = start(repos, user)
    line = loans.add_loan_scan(
        repos, loan, sc(repos, "L1", exp="280630"), source_tray="S2", today=TODAY
    )
    assert (line.source, line.source_tray) == ("scan", "S2")
    assert (
        next(
            ln for ln in loan.lines if ln.source == "prefill" and ln.lot == "L1"
        ).confirmed_qty
        == 0
    )
    loans.submit_loan(repos, loan, user)
    assert (
        tray(repos, H, "S1")[("A1", "L1")] == 3
    )  # the two prefilled plus the borrowed one
    assert tray(repos, CO, "S2") == {("A1", "L5"): 2}


@pytest.mark.parametrize("own", ["S1", " S1 ", "Ｓ１", "​S1"])
def test_borrowing_from_the_loans_own_tray_is_refused_in_any_spelling(
    repos, user, s1, own
):
    loan = start(repos, user)
    before = (lines_state(loan), ledger(repos.session))
    with pytest.raises(InvalidInput) as e:
        loans.add_loan_scan(
            repos, loan, sc(repos, "L1", exp="280630"), source_tray=own, today=TODAY
        )
    assert str(e.value) == "來源出貨盤不能是這張借出單的出貨盤"
    assert (lines_state(loan), ledger(repos.session)) == before


def test_another_spelling_of_a_different_tray_is_a_different_tray(repos, user, s1):
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, sc(repos, "L2"), source_tray="s1")
    assert (
        line.source_tray == "s1"
    )  # trays are case-sensitive names; this one is simply another tray


@pytest.mark.parametrize("blank", [None, "", " ", "　", "\t"])
def test_a_blank_source_tray_means_loose_stock(repos, user, s1, blank):
    inbound(repos, user, ["LOOSE"])
    loan = start(repos, user)
    line = loans.add_loan_scan(repos, loan, sc(repos, "LOOSE"), source_tray=blank)
    assert line.source_tray is None
    loans.submit_loan(repos, loan, user)
    assert loose(repos) == {}


@pytest.mark.parametrize("bad", ["a\x00b", "a\nb", "a b", "S" * 51])
def test_a_malformed_source_tray_is_refused(repos, user, s1, bad):
    loan = start(repos, user)
    with pytest.raises(InvalidInput):
        loans.add_loan_scan(repos, loan, sc(repos, "L2"), source_tray=bad)
    assert [ln.lot for ln in loan.lines] == ["L1", "L2", "M1"]


def test_a_fifty_character_source_tray_is_accepted(repos, user, s1):
    loan = start(repos, user)
    assert (
        loans.add_loan_scan(
            repos, loan, sc(repos, "L2"), source_tray="S" * 50
        ).source_tray
        == "S" * 50
    )


def test_borrowing_from_a_tray_in_the_other_warehouse_is_judged_by_the_source_warehouse_observation(
    repos, user, s1
):
    """Observation: the named tray is only a tag on the source warehouse; it need not exist there.

    T9 is a tray of 天誠寄存倉. Naming it from a loan out of 冠亞暫存倉 takes the piece from the loose stock of
    冠亞暫存倉 (as far as that holds it) and shows a negative T9 there; 天誠寄存倉's T9 is left alone. Negative sums
    are allowed (story 51) and are meant to surface in the reconciliation.
    """
    baseline(repos, user, "T9", ["LT"], company=CO2)
    inbound(repos, user, ["LT"])  # the source warehouse holds one too, loose
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "LT"), source_tray="T9")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO2, "T9") == {("A1", "LT"): 1}
    assert tray(repos, CO, "T9") == {("A1", "LT"): -1}
    assert tray(repos, H, "S1")[("A1", "LT")] == 1


def test_borrowing_from_a_tray_that_is_out_at_a_hospital_observation(
    repos, user, s1, s2
):
    """Observation: a tray that is out on loan can be named; it shows negative in the company warehouse."""
    out = start(repos, user, "S2", to="台北長庚")
    loans.submit_loan(repos, out, user)
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, "台北長庚", "S2") == {
        ("A1", "L5"): 2,
        ("A1", "L1"): 1,
    }  # the hospital still has it all
    assert tray(repos, CO, "S2") == {("A1", "L5"): -1}


def test_borrowing_from_a_tray_that_does_not_exist_shows_a_negative_tray_observation(
    repos, user, s1
):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L2"), source_tray="NOPE")
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO, "NOPE") == {("A1", "L2"): -1}
    assert {(t.warehouse, t.tray_no) for t in inventory.trays(repos)} >= {
        (CO, "NOPE"),
        (H, "S1"),
    }


def test_the_borrowed_line_can_change_quantity_and_be_deleted_and_the_source_follows(
    repos, user, s1, s2
):
    loan = start(repos, user)
    keep = loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    drop = loans.add_loan_scan(
        repos, loan, sc(repos, "L1", exp="280630"), source_tray="S2", today=TODAY
    )
    documents.set_qty(repos, keep, 2)
    documents.delete_line(repos, drop)
    loans.submit_loan(repos, loan, user)
    assert tray(repos, CO, "S2") == {("A1", "L1"): 1}
    assert tray(repos, H, "S1")[("A1", "L5")] == 2


def test_a_borrowed_piece_with_a_near_expiry_needs_the_reason_too_and_keeps_both(
    repos, user, s1, s2
):
    loan = start(repos, user)
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(
            repos, loan, sc(repos, "L5", exp="270101"), source_tray="S2", today=TODAY
        )
    line = loans.add_loan_scan(
        repos,
        loan,
        sc(repos, "L5", exp="270101"),
        source_tray="S2",
        expiry_reason="急件",
        today=TODAY,
    )
    assert (line.source_tray, line.expiry_reason) == ("S2", "急件")


def test_borrowing_leaves_the_other_tray_listing_consistent(repos, user, s1, s2):
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, loan, user)
    rows = {(t.warehouse, t.tray_no): (t.qty, t.lots) for t in inventory.trays(repos)}
    assert rows == {(CO, "S2"): (1, 1), (H, "S1"): (6, 4)}


# ==================================================================================== AC6 shortfall


def short(repos, tray_no="S2", warehouse=CO):
    return [
        (b.item_code, b.lot, b.qty) for b in loans.shortfall(repos, warehouse, tray_no)
    ]


def test_shortfall_after_borrowing_lists_exactly_what_was_taken_per_lot(
    repos, user, s1, s2
):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 2, "L1": 1})
    assert short(repos) == []
    borrower = start(repos, user)
    loans.add_loan_scan(repos, borrower, sc(repos, "L5"), source_tray="S2")
    loans.add_loan_scan(
        repos, borrower, sc(repos, "L1", exp="280630"), source_tray="S2", today=TODAY
    )
    loans.add_loan_scan(repos, borrower, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, borrower, user)
    assert short(repos) == [("A1", "L1", 1), ("A1", "L5", 2)]


def test_shortfall_after_a_partial_return_counts_the_consumed_pieces(
    repos, user, s1, s2
):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 1, "L1": 1})  # one L5 was used
    assert short(repos) == [("A1", "L5", 1)]
    borrower = start(repos, user)
    loans.add_loan_scan(repos, borrower, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, borrower, user)
    assert short(repos) == [("A1", "L5", 2)]  # used plus borrowed


def test_a_borrow_restocked_by_a_baseline_clears_the_shortfall(repos, user, s1, s2):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 1, "L1": 1})
    assert short(repos) == [("A1", "L5", 1)]
    baseline(repos, user, "S2", ["L5"])  # one L5 is put back into S2
    assert short(repos) == []


def test_shortfall_ignores_loose_stock_of_the_missing_lot(repos, user, s1, s2):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 1, "L1": 1})
    inbound(repos, user, ["L5", "L5", "L5"])  # loose stock is not the tray
    assert short(repos) == [("A1", "L5", 1)]


def test_shortfall_sums_the_date_variants_of_a_lot_on_both_sides(repos, user, master):
    baseline(
        repos,
        user,
        "S6",
        [("L1", "280630", GTIN), ("L1", "290630", GTIN), ("L1", "290630", GTIN)],
    )
    first = start(repos, user, "S6")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L1": 1})  # applied per date variant: 1 of the first, 1 of the other two
    assert short(repos, "S6") == [("A1", "L1", 1)]


def test_shortfall_is_per_item_and_sorted(repos, user, master):
    baseline(repos, user, "S6", [("LB", None, GTIN2), "LA", ("LA", None, GTIN2)])
    first = start(repos, user, "S6")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {})
    assert short(repos, "S6") == [("A1", "LA", 1), ("A2", "LA", 1), ("A2", "LB", 1)]


def test_shortfall_with_a_lot_without_a_lot_number_does_not_crash(repos, user, master):
    baseline(repos, user, "S6", [(None, None, GTIN)])
    first = start(repos, user, "S6")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {})
    assert short(repos, "S6") == [("A1", None, 1)]


def test_shortfall_of_a_tray_that_shipped_from_the_other_warehouse_is_asked_per_warehouse(
    repos, user, master
):
    baseline(repos, user, "S6", ["LA"], company=CO2)
    out = start(repos, user, "S6", frm=CO2)
    loans.submit_loan(repos, out, user)
    give_back(repos, user, out, {})
    assert short(repos, "S6", warehouse=CO2) == [("A1", "LA", 1)]
    assert short(repos, "S6", warehouse=CO) == []


@pytest.mark.parametrize("bad", ["", " ", "a\x00b", "S" * 99, "NEVER"])
def test_shortfall_of_an_unusable_or_unknown_tray_number_is_empty_not_an_error(
    repos, user, s1, bad
):
    assert loans.shortfall(repos, CO, bad) == []
    assert loans.last_shipped_loan(repos, CO, bad) is None


def test_shortfall_of_a_removed_line_is_not_reported_observation(repos, user, s1):
    """Observation: what 「移出此件」 took out of the shipment is not in 'the last shipment', so it is not a shortfall."""
    first = start(repos, user)
    loans.remove_line(repos, next(ln for ln in first.lines if ln.lot == "L2"), "破損")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L1": 2, "M1": 1})
    assert short(repos, "S1") == []
    assert [ln.lot for ln in start(repos, user).lines] == [
        "L1",
        "M1",
    ]  # and the next prefill does not have it either


def test_a_returned_tray_that_lost_a_piece_to_a_borrower_opens_with_the_shortfall_beside_its_prefill(
    repos, user, s1, s2
):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 2, "L1": 1})
    borrower = start(repos, user)
    loans.add_loan_scan(repos, borrower, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, borrower, user)
    again = start(repos, user, "S2", to="基隆長庚")
    assert [(ln.lot, ln.qty) for ln in again.lines] == [("L1", 1), ("L5", 1)]
    assert short(repos) == [("A1", "L5", 1)]


# ==================================================================================== lock_draft


def test_every_new_draft_write_goes_through_the_document_lock(
    repos, user, s1, monkeypatch
):
    calls = []
    real = repos.documents.lock_draft

    def counting(doc):
        calls.append(doc.id)
        return real(doc)

    monkeypatch.setattr(repos.documents, "lock_draft", counting)
    loan = start(repos, user)
    steps = {
        "confirm": lambda: loans.add_loan_scan(repos, loan, sc(repos, "L2")),
        "add": lambda: loans.add_loan_scan(repos, loan, sc(repos, "NEWLOT")),
        "borrow": lambda: loans.add_loan_scan(
            repos, loan, sc(repos, "L2"), source_tray="S9"
        ),
        "expiry": lambda: loans.add_loan_scan(
            repos,
            loan,
            sc(repos, "EXP", exp="270101"),
            expiry_reason="急件",
            today=TODAY,
        ),
        "remove": lambda: loans.remove_line(
            repos, next(ln for ln in loan.lines if ln.lot == "M1"), "其他"
        ),
        "submit": lambda: loans.submit_loan(repos, loan, user),
    }
    for name, step in steps.items():
        calls.clear()
        step()
        assert calls, f"{name} wrote to the draft without taking the document lock"


def test_the_source_text_takes_the_lock_before_the_writes():
    src = inspect.getsource(loans)
    assert "documents.lock_line(" in inspect.getsource(loans.remove_line)
    assert "documents.lock_draft(" in inspect.getsource(loans.add_loan_scan)
    assert "documents.lock_draft(" in inspect.getsource(loans.submit_loan)
    assert "lock_draft(" in inspect.getsource(documents.add_line)
    assert "update(" not in src and "delete(" not in src


# ==================================================================================== constraints


def test_movements_stay_append_only_through_every_loan_rule(repos, user, s1, s2):
    loan = start(repos, user)
    opened = ledger(repos.session)
    loans.remove_line(repos, next(ln for ln in loan.lines if ln.lot == "L2"), "破損")
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    with pytest.raises(ExpiryReasonRequired):
        loans.add_loan_scan(repos, loan, sc(repos, "EXP", exp="270101"), today=TODAY)
    drafted = ledger(repos.session)
    loans.submit_loan(repos, loan, user)
    submitted = ledger(repos.session)
    with pytest.raises(AlreadySubmitted):
        loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        loans.remove_line(repos, loan.lines[0], "其他")
    assert ledger(repos.session) == submitted
    assert opened == drafted  # drafting writes nothing to the ledger
    assert submitted[: len(drafted)] == drafted  # submitting only appends
    # one movement per line: L1 x2 (tray), L2 x1 (removed, back to loose), M1 x1, and the borrowed L5
    assert len(submitted) - len(drafted) == 4
    assert all(r[11] is None for r in submitted)  # no reversal rows


def test_the_movement_repository_still_only_adds_and_reads():
    public = {
        n
        for n, f in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many", "by_document", "get", "sums", "trays",
        "warehouse_item_totals",  # read-only query added by ticket #11
        "by_lot", "reversals_of", "add_reversal",  # lot trace queries and the append of a reversal, ticket #12
    }  # by_document: read-only query added by ticket #8
    src = (APP / "repositories" / "movements.py").read_text()
    for forbidden in ("update(", "delete(", "insert(", ".merge("):
        assert forbidden not in src


def test_the_tray_is_a_tag_not_a_location_after_every_rule(repos, user, s1, s2):
    loan = start(repos, user)
    loans.remove_line(repos, next(ln for ln in loan.lines if ln.lot == "L2"), "破損")
    loans.add_loan_scan(repos, loan, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, loan, user)
    assert raw_one(repos.session, "select count(*) from warehouses") == 9
    codes = {r[0] for r in repos.session.execute(text("select code from warehouses"))}
    for row in ledger(repos.session):
        assert (
            row[7] in codes and row[9] in codes
        )  # from_wh / to_wh are always real warehouses


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add(node.module or "")
    return found


@pytest.mark.parametrize("name", ["loans", "documents", "inventory", "reasons"])
def test_the_service_modules_do_not_import_sqlalchemy_or_repository_internals(name):
    for module in _imports(APP / "services" / f"{name}.py"):
        assert not module.startswith("sqlalchemy"), (name, module)
        assert not module.startswith("app.repositories."), (name, module)


@pytest.mark.parametrize("name", ["loans", "documents", "reasons"])
def test_service_functions_never_reach_the_session_or_a_repository_directly_except_through_repos(
    name,
):
    tree = ast.parse((APP / "services" / f"{name}.py").read_text())
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "repos"
        ):
            assert node.attr != "session", f"{name}: repos.session"


def test_loan_service_functions_take_repos_first():
    for fn in (
        loans.start_loan,
        loans.add_loan_scan,
        loans.remove_line,
        loans.submit_loan,
        loans.shortfall,
        loans.last_shipped_loan,
        loans.open_loans,
        loans.draft_loans,
    ):
        assert list(inspect.signature(fn).parameters)[0] == "repos", fn.__name__


@pytest.mark.parametrize("name", ["loan_routes", "document_flow", "tray_routes"])
def test_the_page_layer_calls_services_and_never_a_repository_or_the_session(name):
    src = (APP / "web" / f"{name}.py").read_text()
    assert not re.search(
        r"repos\.(documents|movements|items|gtins|warehouses|users|session)\b", src
    ), name
    for module in _imports(APP / "web" / f"{name}.py"):
        assert not module.startswith("app.repositories.") and not module.startswith(
            "sqlalchemy.sql"
        ), (name, module)


# ==================================================================================== HTTP


@pytest.fixture
def web(app, user_with_password):
    c = TestClient(
        app, headers={"Origin": "http://testserver"}, raise_server_exceptions=False
    )
    assert (
        c.post(
            "/login",
            data={"username": "alice", "password": "pw"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    return c


def open_page(c, tray_no="S1", frm=CO, to=H):
    r = c.post(
        "/loans",
        data={"from_wh": frm, "to_wh": to, "tray_no": tray_no},
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    return r.headers["location"]


def doc_of(repos, path):
    repos.session.expire_all()
    return documents.get_document(repos, int(path.rsplit("/", 1)[1]), "loan")


def post_scan(c, path, raw, **extra):
    return c.post(f"{path}/scan", data={"raw": raw, **extra}, follow_redirects=False)


def rows_of(page):
    rows = re.findall(r"<tr>(.*?)</tr>", page, re.S)
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r)).strip() for r in rows]


def form_fields(page, action_suffix, contains=""):
    """What a browser would submit from the form whose action ends with `action_suffix` (hidden and text inputs)."""
    forms = re.findall(r'<form[^>]*action="([^"]*%s)"[^>]*>(.*?)</form>' % re.escape(action_suffix), page, re.S)
    forms = [f for f in forms if contains in f[1]]
    assert forms, f"no form for {action_suffix} {contains}"
    action, body = forms[0]
    fields = {}
    for inp in re.finditer(r"<input([^>]*)>", body):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', inp.group(1)))
        if "name" in attrs:
            fields[attrs["name"]] = html.unescape(attrs.get("value", ""))
    return html.unescape(action), fields


def test_the_http_expiry_prompt_holds_the_scan_then_stores_the_reason(web, repos, s1):
    path = open_page(web)
    r = post_scan(web, path, lab("NEW", exp="200101"))
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    assert (
        'name="expiry_reason"' in r.text
        and "required" in r.text.split('name="expiry_reason"')[1].split(">")[0]
    )
    action, fields = form_fields(r.text, "/scan")
    assert action == f"{path}/scan" and fields["raw"] == lab("NEW", exp="200101")
    assert [ln.lot for ln in doc_of(repos, path).lines] == ["L1", "L2", "M1"]
    fields["expiry_reason"] = "醫師指定"
    assert web.post(action, data=fields, follow_redirects=False).status_code == 303
    page = web.get(path).text
    assert any("NEW" in row and "效期原因：醫師指定" in row for row in rows_of(page))


def test_the_http_default_today_is_taiwan_time(web, repos, s1, freeze):
    path = open_page(web)
    freeze(datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc))  # 12/16 00:30 in Taiwan
    assert post_scan(web, path, lab("T1", exp="271215")).status_code == 400
    assert post_scan(web, path, lab("T2", exp="271216")).status_code == 303
    freeze(datetime(2026, 12, 15, 15, 59, tzinfo=timezone.utc))  # 12/15 23:59 in Taiwan
    assert post_scan(web, path, lab("T3", exp="271215")).status_code == 303


def test_the_http_expiry_reason_is_escaped_on_every_page_that_shows_it(web, repos, s1):
    path = open_page(web)
    assert (
        post_scan(
            web,
            path,
            lab("NEW", exp="200101"),
            expiry_reason=XSS + "<script>alert(2)</script>",
        ).status_code
        == 303
    )
    for url in (path,):
        page = web.get(url).text
        assert (
            "<img src=x" not in page
            and "<script>alert" not in page
            and "&lt;img src=x" in page
        )
    web.post(f"{path}/submit", follow_redirects=False)
    page = web.get(path).text
    assert "<img src=x" not in page and "&lt;img" in page


def test_the_http_expiry_prompt_escapes_the_echoed_scan(web, repos, s1):
    path = open_page(web)
    raw = f'(01){GTIN}(10)<b>x"(17)200101'
    r = post_scan(web, path, raw, source_tray=XSS)
    assert r.status_code == 400 and "<b>x" not in r.text and "<img src=x" not in r.text


def test_the_http_wrong_source_is_a_409_with_the_exact_sentence_and_changes_nothing(
    web, repos, s1
):
    inbound(repos, repos.session.get(User, 1), ["LX"], supplier="天誠倉")
    path = open_page(web)
    before = (lines_state(doc_of(repos, path)), ledger(repos.session))
    r = post_scan(web, path, lab("LX"))
    assert r.status_code == 409
    assert f'<p class="error">此材料不在 {CO}，目前在 {CO2}</p>' in r.text
    assert 'name="raw"' in r.text  # the scan box is there again
    assert (lines_state(doc_of(repos, path)), ledger(repos.session)) == before
    assert (
        post_scan(web, path, lab("NOWHERE")).status_code == 303
    )  # found nowhere: let through


def test_the_http_remove_control_offers_exactly_the_four_reasons_on_prefilled_lines_only(
    web, repos, s1
):
    path = open_page(web)
    post_scan(web, path, lab("ADDED"))
    page = web.get(path).text
    forms = re.findall(
        r'<form method="post" action="[^"]*/remove">(.*?)</form>', page, re.S
    )
    assert len(forms) == 3  # L1, L2, M1
    for form in forms:
        options = re.findall(r'<option value="([^"]*)">([^"]*)</option>', form)
        assert options == [
            (r, r) for r in ("效期換貨", "破損", "挪到其他出貨盤", "其他")
        ]
        assert "移出此件" in form
    added_row = next(
        r for r in re.findall(r"<tr>(.*?)</tr>", page, re.S) if "ADDED" in r
    )
    assert "/remove" not in added_row and "移出此件" not in added_row


def test_the_http_remove_flow_and_what_the_pages_show_afterwards(web, repos, s1):
    path = open_page(web)
    line = next(ln for ln in doc_of(repos, path).lines if ln.lot == "L2")
    r = web.post(
        f"{path}/lines/{line.id}/remove",
        data={"reason": "挪到其他出貨盤"},
        follow_redirects=False,
    )
    assert (r.status_code, r.headers["location"]) == (303, path)
    page = web.get(path).text
    assert any("L2" in row and "已移出：挪到其他出貨盤" in row for row in rows_of(page))
    row_html = next(r for r in re.findall(r"<tr>(.*?)</tr>", page, re.S) if "L2" in r)
    assert "移出此件" not in row_html
    web.post(f"{path}/submit", follow_redirects=False)
    done = web.get(path).text
    assert any("L2" in row and "已移出：挪到其他出貨盤" in row for row in rows_of(done))
    assert "L2" not in web.get(f"/warehouses/{H}/trays/S1").text
    assert (
        "L2" in web.get(f"/warehouses/{CO}").text
    )  # loose stock of the company warehouse


@pytest.mark.parametrize("bad", ["", " ", "別的", "破損 ", "x" * 1000])
def test_the_http_remove_with_a_bad_reason_is_a_400_in_chinese_and_nothing_changes(
    web, repos, s1, bad
):
    path = open_page(web)
    line = doc_of(repos, path).lines[0]
    r = web.post(
        f"{path}/lines/{line.id}/remove", data={"reason": bad}, follow_redirects=False
    )
    assert r.status_code == 400 and CJK.search(
        re.search(r'<p class="error">(.*?)</p>', r.text, re.S).group(1)
    )
    assert doc_of(repos, path).lines[0].removed is False
    assert (
        web.post(
            f"{path}/lines/{line.id}/remove", data={}, follow_redirects=False
        ).status_code
        == 400
    )


def test_the_http_remove_route_is_closed_to_visitors_foreign_origins_and_bad_ids(
    web, repos, s1, client
):
    path = open_page(web)
    line = doc_of(repos, path).lines[0]
    url = f"{path}/lines/{line.id}/remove"
    anon = client.post(url, data={"reason": "破損"}, follow_redirects=False)
    assert (anon.status_code, anon.headers["location"]) == (303, "/login")
    for headers in (
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver.evil.example"},
        {"Origin": "https://testserver"},
        {"Origin": "http://evil.example", "Referer": "http://testserver/loans"},
    ):
        assert (
            web.post(
                url, data={"reason": "破損"}, headers=headers, follow_redirects=False
            ).status_code
            == 403
        ), headers
    no_origin = TestClient(web.app, raise_server_exceptions=False)
    no_origin.cookies.update(web.cookies)
    assert (
        no_origin.post(url, data={"reason": "破損"}, follow_redirects=False).status_code
        == 403
    )
    assert doc_of(repos, path).lines[0].removed is False
    for bad in ("0", "-1", "abc", "1.5", "99999999999999999999", "2147483648"):
        r = web.post(
            f"{path}/lines/{bad}/remove",
            data={"reason": "破損"},
            follow_redirects=False,
        )
        assert r.status_code in (404, 422), (bad, r.status_code)
        r = web.post(
            f"/loans/{bad}/lines/{line.id}/remove",
            data={"reason": "破損"},
            follow_redirects=False,
        )
        assert r.status_code in (404, 422), (bad, r.status_code)
    unknown = web.post(
        f"{path}/lines/4242/remove", data={"reason": "破損"}, follow_redirects=False
    )
    assert unknown.status_code in (400, 404)  # observation: the other line routes answer 404, this one 400
    assert doc_of(repos, path).lines[0].removed is False


def test_the_http_remove_route_reaches_only_lines_of_that_loan_and_only_loans(
    web, repos, user, s1
):
    baseline(repos, user, "S8", ["LQ"])
    first, second = open_page(web), open_page(web, "S8")
    foreign = doc_of(repos, second).lines[0]
    assert web.post(
        f"{first}/lines/{foreign.id}/remove",
        data={"reason": "破損"},
        follow_redirects=False,
    ).status_code in (400, 404)
    assert doc_of(repos, second).lines[0].removed is False
    other = documents.create_baseline(repos, CO, "S7", user)
    line = documents.add_line(repos, other, sc(repos, "L1"))
    assert (
        web.post(
            f"/loans/{other.id}/lines/{line.id}/remove",
            data={"reason": "破損"},
            follow_redirects=False,
        ).status_code
        == 404
    )
    assert web.post(
        f"/inbound/{other.id}/lines/{line.id}/remove",
        data={"reason": "破損"},
        follow_redirects=False,
    ).status_code in (404, 405)


def test_the_http_submitted_loan_refuses_a_removal_with_409(web, repos, s1):
    path = open_page(web)
    line = doc_of(repos, path).lines[0]
    web.post(f"{path}/submit", follow_redirects=False)
    r = web.post(
        f"{path}/lines/{line.id}/remove",
        data={"reason": "破損"},
        follow_redirects=False,
    )
    assert r.status_code == 409 and "單據已送出" in r.text
    assert doc_of(repos, path).lines[0].removed is False


def test_the_http_borrowing_flow_keeps_the_source_tray_after_a_refusal_and_decreases_it_on_submit(
    web, repos, s1, s2
):
    path = open_page(web)
    r = post_scan(web, path, lab("L5"), source_tray="S1")  # the loan's own tray
    assert r.status_code == 400 and "來源出貨盤不能是這張借出單的出貨盤" in r.text
    assert 'name="source_tray" value="S1"' in r.text  # kept for the next try
    r = post_scan(web, path, "garbage", source_tray="S2")
    assert r.status_code == 400 and 'name="source_tray" value="S2"' in r.text
    assert post_scan(web, path, lab("L5"), source_tray="S2").status_code == 303
    page = web.get(path).text
    assert any(
        "L5" in row and "補入（取自出貨盤 S2" in row for row in rows_of(page)
    )
    assert (
        'name="source_tray" value=""' in page
    )  # a fresh page starts with the field empty (observation)
    web.post(f"{path}/submit", follow_redirects=False)
    assert tray(repos, CO, "S2") == {("A1", "L5"): 1, ("A1", "L1"): 1}
    assert "L5" in web.get(f"/warehouses/{H}/trays/S1").text


def test_the_http_source_tray_link_goes_to_that_tray(web, repos, s1, s2):
    path = open_page(web)
    post_scan(web, path, lab("L5"), source_tray="S2")
    link = re.search(r'取自出貨盤 <a href="([^"]*)">S2</a>', web.get(path).text).group(
        1
    )
    assert web.get(link).status_code == 200 and "L5" in web.get(link).text


def test_the_http_unlisted_piece_borrowed_from_a_tray_keeps_the_source_tray_through_the_panel(
    web, repos, user, s1
):
    """A GTIN that is not in the master asks for a reason in a panel; the source tray typed beside the scan box must survive that panel."""
    other = documents.create_baseline(repos, CO, "S2", user)
    documents.add_line(repos, other, sc(repos, "UL", GTIN3), reason="新品尚未建檔")
    documents.submit_simple(repos, other, user)
    unreg = f"UNREG-{GTIN3}"
    assert tray(repos, CO, "S2") == {(unreg, "UL"): 1}
    path = open_page(web)
    r = post_scan(web, path, lab("UL", GTIN3), source_tray="S2")
    assert r.status_code == 200 and "新的條碼：請綁定品項" in r.text
    action, fields = form_fields(r.text, "/unregistered")
    fields["reason"] = "新品尚未建檔"
    assert web.post(action, data=fields, follow_redirects=False).status_code == 303
    added = doc_of(repos, path).lines[-1]
    assert (added.item_code, added.lot) == (unreg, "UL")
    assert added.source_tray == "S2", (
        "the source tray typed beside the scan box was lost in the unlisted-item panel"
    )
    web.post(f"{path}/submit", follow_redirects=False)
    assert tray(repos, CO, "S2") == {}  # the piece left tray S2


def test_the_http_every_panel_form_carries_the_source_tray_forward(web, repos, s1):
    path = open_page(web)
    r = post_scan(web, path, lab("B1", GTIN3), source_tray="S2")
    assert "新的條碼：請綁定品項" in r.text
    for suffix in ("/unregistered", "/bind"):
        _, fields = form_fields(r.text, suffix)
        assert fields.get("source_tray") == "S2", (
            f"the {suffix} form of the panel drops the source tray"
        )


def test_the_http_shortfall_block_names_the_lots_and_pieces_and_only_on_a_draft(
    web, repos, user, s1, s2
):
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 1, "L1": 1})
    borrower = open_page(web)
    post_scan(web, borrower, lab("L5"), source_tray="S2")
    web.post(f"{borrower}/submit", follow_redirects=False)
    path = open_page(web, "S2", to="基隆長庚")
    page = web.get(path).text
    assert "此盤比上次出貨少了" in page and first.number in page
    block = page.split("此盤比上次出貨少了")[1].split("</table>")[0]
    cells = [c for row in rows_of(block + "</table>") for c in [row]]
    assert any(
        row.startswith("A1 脊椎螺釘 L5") and row.endswith("2") for row in cells
    )  # one used, one borrowed
    assert not any("L1" in row for row in cells[1:])
    web.post(f"{path}/submit", follow_redirects=False)
    assert "此盤比上次出貨少了" not in web.get(path).text
    assert "此盤比上次出貨少了" not in web.get(borrower).text


def test_the_http_shortfall_block_is_absent_for_a_tray_that_never_shipped_or_misses_nothing(
    web, repos, user, s1, s2
):
    assert "此盤比上次出貨少了" not in web.get(open_page(web, "S1")).text
    first = start(repos, user, "S2")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {"L5": 2, "L1": 1})
    assert "此盤比上次出貨少了" not in web.get(open_page(web, "S2", to="台北長庚")).text


def test_the_http_shortfall_block_escapes_what_it_shows(web, repos, user, master):
    baseline(repos, user, "S6", [XSS[:19].replace("=", "x")])
    first = start(repos, user, "S6")
    loans.submit_loan(repos, first, user)
    give_back(repos, user, first, {})
    page = web.get(open_page(web, "S6", to="台北長庚")).text
    assert "此盤比上次出貨少了" in page and "<img" not in page


def test_the_http_kitchen_sink_loan_expiry_removal_borrowing_and_a_refused_source(
    web, repos, user, s1, s2
):
    inbound(repos, user, ["LFAR"], supplier="天誠倉")
    path = open_page(web)
    assert (
        post_scan(web, path, lab("L1", exp="280630")).status_code == 303
    )  # confirm one L1
    assert (
        post_scan(web, path, lab("L5", exp="200101"), source_tray="S2").status_code
        == 400
    )  # needs a reason
    assert (
        post_scan(
            web, path, lab("L5", exp="200101"), source_tray="S2", expiry_reason="急件"
        ).status_code
        == 303
    )
    assert (
        post_scan(web, path, lab("LFAR")).status_code == 409
    )  # held by the other company warehouse
    line = next(ln for ln in doc_of(repos, path).lines if ln.lot == "M1")
    assert (
        web.post(
            f"{path}/lines/{line.id}/remove",
            data={"reason": "效期換貨"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert web.post(f"{path}/submit", follow_redirects=False).status_code == 303
    assert tray(repos, H, "S1") == {("A1", "L1"): 2, ("A1", "L2"): 1, ("A1", "L5"): 1}
    assert lot_total(repos, CO, "A1", "L5") == 1  # S2 had two; the label scanned has a date S2's record lacks
    assert loose(repos) == {("A2", "M1"): 1}
    assert tray(repos, CO, "S1") == {}
    assert lot_total(repos, CO2, "A1", "LFAR") == 1


def test_every_new_refusal_message_is_chinese(web, repos, user, s1, s2):
    inbound(repos, user, ["LX"], supplier="天誠倉")
    path = open_page(web)
    line = doc_of(repos, path).lines[0]
    tried = [
        post_scan(web, path, lab("N", exp="200101")),
        post_scan(web, path, lab("LX")),
        post_scan(web, path, lab("L5"), source_tray="S1"),
        post_scan(web, path, lab("L5"), source_tray="a\x00b"),
        web.post(
            f"{path}/lines/{line.id}/remove",
            data={"reason": "x"},
            follow_redirects=False,
        ),
    ]
    for r in tried:
        assert r.status_code in (400, 409)
        msg = re.search(r'<p class="error">(.*?)</p>', r.text, re.S).group(1)
        assert CJK.search(msg), msg


def test_inbound_and_baseline_pages_have_no_loan_fields_and_refuse_them(web, repos, s1):
    inbound_path = web.post(
        "/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False
    ).headers["location"]
    page = web.get(inbound_path).text
    assert (
        "source_tray" not in page
        and "/remove" not in page
        and "此盤比上次出貨少了" not in page
    )
    for field in ({"source_tray": "S2"}, {"expiry_reason": "x"}):
        r = web.post(
            f"{inbound_path}/scan",
            data={"raw": lab("L1"), **field},
            follow_redirects=False,
        )
        assert r.status_code == 400
    assert web.post(
        f"{inbound_path}/lines/1/remove",
        data={"reason": "破損"},
        follow_redirects=False,
    ).status_code in (404, 405)


# ==================================================================================== migration 0002


def alembic_cfg(url):
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def line_columns(engine):
    return {c["name"]: c for c in sa_inspect(engine).get_columns("document_lines")}


def insert_old_loan_line(engine, with_reason=False):
    """One document and one line the way schema 0001 stores them."""
    cols = ", expiry_reason" if with_reason else ""
    vals = ", 'because'" if with_reason else ""
    with engine.begin() as c:
        c.exec_driver_sql(
            "insert into users (username, display_name, password_hash, session_version) values ('u','U','x',0)"
        )
        c.exec_driver_sql(
            "insert into items (code, name, spec, registered) values ('A1','螺釘','',1)"
        )
        c.exec_driver_sql(
            "insert into documents (kind, number, status, from_wh, to_wh, tray_no, pairing_overridden,"
            " needs_physical_check, created_by, created_at) values"
            " ('loan','OUT-0001','draft','冠亞暫存倉','林口長庚','S1',0,0,1,'2026-12-15 00:00:00')"
        )
        c.exec_driver_sql(
            "insert into document_lines (document_id, item_code, lot, qty, confirmed_qty, source, removed, reason,"
            f" created_at{cols}) values (1,'A1','L1',2,0,'prefill',0,'old reason','2026-12-15 00:00:00'{vals})"
        )


def test_migration_0002_follows_0001_and_ticket_8_adds_0003_and_ticket_12_adds_0004_as_the_single_head():
    script = ScriptDirectory.from_config(alembic_cfg("sqlite://"))
    assert script.get_heads() == ["0004"]
    assert script.get_revision("0004").down_revision == "0003"
    assert script.get_revision("0003").down_revision == "0002"
    assert script.get_revision("0002").down_revision == "0001"


def test_upgrade_adds_a_nullable_text_column_and_keeps_every_existing_row(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "0001")
    engine = make_engine(url)
    assert "expiry_reason" not in line_columns(engine)
    insert_old_loan_line(engine)
    command.upgrade(cfg, "head")
    cols = line_columns(engine)
    assert cols["expiry_reason"]["nullable"] is True
    assert "TEXT" in str(cols["expiry_reason"]["type"]).upper()
    with engine.connect() as c:
        row = c.exec_driver_sql(
            "select lot, qty, reason, expiry_reason from document_lines"
        ).one()
    assert tuple(row) == ("L1", 2, "old reason", None)
    assert set(cols) >= {
        "reason",
        "removed",
        "source_tray",
        "confirmed_qty",
        "used_qty",
    }  # nothing else was lost
    engine.dispose()


def test_downgrade_drops_only_the_column_and_upgrade_again_works(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    cfg = alembic_cfg(url)
    command.upgrade(cfg, "head")
    engine = make_engine(url)
    insert_old_loan_line(engine, with_reason=True)
    command.downgrade(cfg, "0001")
    assert "expiry_reason" not in line_columns(engine)
    with engine.connect() as c:
        row = c.exec_driver_sql(
            "select lot, qty, reason, source, removed from document_lines"
        ).one()
        assert tuple(row) == ("L1", 2, "old reason", "prefill", 0)
        assert c.exec_driver_sql("select count(*) from warehouses").scalar() == 9
    command.upgrade(cfg, "head")
    assert "expiry_reason" in line_columns(engine)
    with engine.connect() as c:
        assert (
            c.exec_driver_sql("select expiry_reason from document_lines").scalar()
            is None
        )  # the old value is gone for good
    engine.dispose()


def test_a_fresh_upgrade_matches_the_models_for_every_table(tmp_path):
    url = f"sqlite:///{tmp_path}/m.db"
    command.upgrade(alembic_cfg(url), "head")
    engine = make_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], diff
    engine.dispose()


def test_the_migrated_schema_runs_the_whole_loan_rule_flow(tmp_path, filedb):
    """The file database of the race tests is built by `alembic upgrade head`: use it end to end, with the new column."""
    from sqlalchemy import select

    from app.models import DocumentLine

    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        baseline(repos, user, "S1", ["L1", "L1"])
        loan = start(repos, user)
        line = loans.add_loan_scan(
            repos, loan, sc(repos, "N", exp="270101"), expiry_reason="急件", today=TODAY
        )
        loans.remove_line(repos, loan.lines[0], "破損")
        loans.submit_loan(repos, loan, user)
        stored = s.scalars(select(DocumentLine).where(DocumentLine.id == line.id)).one()
        assert stored.expiry_reason == "急件"


# ==================================================================================== concurrency (file-backed SQLite)


def spawn_clients(filedb, n):
    return [filedb.client() for _ in range(n)]


def run_posts(filedb, jobs):
    """jobs: (path, data) pairs sent at the same moment, one client each; returns the status codes."""
    clients = spawn_clients(filedb, len(jobs))
    barrier = threading.Barrier(len(jobs), timeout=60)

    def go(c, path, data):
        def job():
            barrier.wait()
            return c.post(path, data=data, follow_redirects=False).status_code

        return job

    return t6.run_in_threads([go(c, path, data) for c, (path, data) in zip(clients, jobs)])


def seed_trays(filedb):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        baseline(repos, user, "S1", ["L1", "L1", "L2", "L2", "L3", "L3"])
        baseline(repos, user, "S2", ["L5", "L5", "L5"])
        inbound(repos, user, ["LFAR"], supplier="天誠倉")
        return loans.start_loan(repos, CO, H, "S1", user).id


def load_loan(filedb, loan_id):
    with filedb.maker() as s:
        loan = documents.get_document(Repositories(s), loan_id, "loan")
        return loan.status, lines_state(loan), moves_of(s, loan_id)


def assert_clean(codes):
    bad = [c for c in codes if isinstance(c, Exception) or c not in (303, 400, 409)]
    assert not bad, codes


def assert_lines_equal_movements(lines, moves):
    shipped = sorted((ln[0], ln[1], ln[2]) for ln in lines)
    moved = sorted((m[2], m[3], m[6]) for m in moves)
    assert shipped == moved, (lines, moves)
    for (line,) in [(ln,) for ln in lines]:
        item, lot, qty, _c, source, source_tray, removed = line[:7]
        match = [m for m in moves if (m[2], m[3], m[6]) == (item, lot, qty)]
        assert match, line
        if removed:
            assert any(m[8] == "S1" and m[9] == CO and m[10] is None for m in match), (
                line,
                match,
            )
        else:
            frm_tray = "S1" if source == "prefill" else source_tray
            assert any(
                m[8] == frm_tray and m[9] == H and m[10] == "S1" for m in match
            ), (line, match)


@pytest.mark.parametrize("attempt", range(6))
def test_a_removal_racing_a_submit_either_ships_without_the_line_or_is_refused(
    filedb, attempt
):
    loan_id = seed_trays(filedb)
    with filedb.maker() as s:
        line_id = next(
            ln.id
            for ln in documents.get_document(Repositories(s), loan_id, "loan").lines
            if ln.lot == "L2"
        )
    codes = run_posts(
        filedb,
        [
            (f"/loans/{loan_id}/lines/{line_id}/remove", {"reason": "破損"}),
            (f"/loans/{loan_id}/submit", {}),
        ],
    )
    assert_clean(codes)
    status, lines, moves = load_loan(filedb, loan_id)
    assert status == "submitted" and codes[1] == 303
    removed = next(ln for ln in lines if ln[1] == "L2")[6]
    assert removed == (
        codes[0] == 303
    )  # a removal answered 303 is part of the shipment, a refused one is not
    assert codes[0] in (303, 409)
    assert_lines_equal_movements(lines, moves)
    with filedb.maker() as s:
        repos = Repositories(s)
        hospital = {b.lot: b.qty for b in inventory.tray_content(repos, H, "S1")}
        assert ("L2" in hospital) == (not removed)
        assert (
            sum(b.qty for b in inventory.content(repos, CO))
            == (2 if removed else 0) + 3
        )  # L2 loose + S2's 3 pieces


@pytest.mark.parametrize("attempt", range(4))
def test_removals_scans_borrowing_and_submits_all_at_once_never_500_and_lines_equal_movements(
    filedb, attempt
):
    loan_id = seed_trays(filedb)
    with filedb.maker() as s:
        ids = {
            ln.lot: ln.id
            for ln in documents.get_document(Repositories(s), loan_id, "loan").lines
        }
    base = f"/loans/{loan_id}"
    jobs = [
        (f"{base}/lines/{ids['L1']}/remove", {"reason": "破損"}),
        (f"{base}/lines/{ids['L2']}/remove", {"reason": "其他"}),
        (f"{base}/lines/{ids['L3']}/remove", {"reason": "效期換貨"}),
        (f"{base}/scan", {"raw": lab("L5"), "source_tray": "S2"}),
        (f"{base}/scan", {"raw": lab("L5"), "source_tray": "S2"}),
        (f"{base}/scan", {"raw": lab("L5"), "source_tray": "S2"}),
        (f"{base}/scan", {"raw": lab("NX", exp="200101"), "expiry_reason": "急件"}),
        (
            f"{base}/scan",
            {"raw": lab("NX2", exp="200101")},
        ),  # no reason: always a 400, or 409 once submitted
        (f"{base}/scan", {"raw": lab("LFAR")}),  # held elsewhere: always a 409
        (
            f"{base}/scan",
            {"raw": lab("L1"), "source_tray": "S1"},
        ),  # own tray: 400, or 409 once submitted
        (f"{base}/submit", {}),
        (f"{base}/submit", {}),
    ]
    codes = run_posts(filedb, jobs)
    assert_clean(codes)
    assert codes[10:].count(303) == 1 and sorted(codes[10:]) == [303, 409]
    assert codes[7] in (400, 409) and codes[8] == 409 and codes[9] in (400, 409)
    status, lines, moves = load_loan(filedb, loan_id)
    assert status == "submitted"
    assert_lines_equal_movements(lines, moves)
    borrowed = [ln for ln in lines if ln[5] == "S2"]
    assert len(borrowed) == codes[3:6].count(303)
    assert [ln[1] for ln in lines if ln[1] == "NX"] == ["NX"] * codes[6:7].count(303)
    assert sum(1 for ln in lines if ln[6]) == codes[0:3].count(303)
    assert all(ln[8] == "急件" for ln in lines if ln[1] == "NX")
    with filedb.maker() as s:
        repos = Repositories(s)
        assert sum(b.qty for b in inventory.tray_content(repos, CO, "S2")) == 3 - len(
            borrowed
        )
        for lot in (
            "L1",
            "L2",
            "L3",
        ):  # a lot in the loan is in exactly one place: the hospital tray or loose stock
            removed = any(ln[1] == lot and ln[6] for ln in lines)
            assert lot_total(repos, H, "A1", lot) == (0 if removed else 2)
            assert lot_total(repos, CO, "A1", lot) == (2 if removed else 0)


@pytest.mark.parametrize("attempt", range(3))
def test_two_loans_borrowing_from_one_tray_at_once_take_each_piece_exactly_once(
    filedb, attempt
):
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        baseline(repos, user, "S2", ["L5", "L5", "L5", "L5"])
        baseline(repos, user, "S1", ["L1"])
        baseline(repos, user, "S3", ["L1"])
        a = loans.start_loan(repos, CO, H, "S1", user).id
        b = loans.start_loan(repos, CO, "台北長庚", "S3", user).id
    jobs = []
    for loan_id in (a, b):
        jobs += [
            (f"/loans/{loan_id}/scan", {"raw": lab("L5"), "source_tray": "S2"})
        ] * 2
    jobs += [(f"/loans/{a}/submit", {}), (f"/loans/{b}/submit", {})]
    codes = run_posts(filedb, jobs)
    assert_clean(codes)
    sa_, la, ma = load_loan(filedb, a)
    sb, lb, mb = load_loan(filedb, b)
    assert (sa_, sb) == ("submitted", "submitted") and codes[4:] == [303, 303]
    for lines, moves in ((la, ma), (lb, mb)):
        assert sorted((ln[0], ln[1], ln[2]) for ln in lines) == sorted(
            (m[2], m[3], m[6]) for m in moves
        )
    taken = sum(ln[2] for ln in la + lb if ln[5] == "S2")
    assert taken == codes[:4].count(303)
    with filedb.maker() as s:
        assert (
            sum(b.qty for b in inventory.tray_content(Repositories(s), CO, "S2"))
            == 4 - taken
        )


# ==================================================================================== observations


def test_a_draft_of_the_source_tray_opened_before_a_borrow_still_ships_the_borrowed_piece_observation(
    repos, user, s1, s2
):
    """Observation: the prefill is a snapshot (see #6), so borrowing from S2 does not touch an S2 draft opened earlier.

    Both loans ship the piece; the company warehouse then shows S2 at -1 for it, which the reconciliation reveals.
    """
    s2_draft = start(repos, user, "S2", to="台北長庚")
    borrower = start(repos, user)
    loans.add_loan_scan(repos, borrower, sc(repos, "L5"), source_tray="S2")
    loans.submit_loan(repos, borrower, user)
    loans.submit_loan(repos, s2_draft, user)  # still lists both L5 pieces
    assert tray(repos, "台北長庚", "S2")[("A1", "L5")] == 2
    assert tray(repos, H, "S1")[("A1", "L5")] == 1
    assert tray(repos, CO, "S2") == {("A1", "L5"): -1}


def test_a_borrowed_label_whose_dates_differ_from_the_trays_record_does_not_net_out_observation(repos, user, s1):
    """Observation: balances are kept per item, lot and dates. A piece scanned with another date set than the tray's own
    record leaves a +1 and a -1 row in the source tray (the lot total is right). Real labels carry the same dates."""
    baseline(repos, user, "S2", [("LD", "300101", GTIN)])
    loan = start(repos, user)
    loans.add_loan_scan(repos, loan, sc(repos, "LD"), source_tray="S2")  # no expiry on this label
    loans.submit_loan(repos, loan, user)
    rows = {(b.lot, str(b.exp_date)): b.qty for b in inventory.tray_content(repos, CO, "S2")}
    assert rows == {("LD", "2030-01-01"): 1, ("LD", "None"): -1}
    assert lot_total(repos, CO, "A1", "LD") == 0


def test_the_http_borrowed_line_with_an_html_source_tray_is_escaped_everywhere_and_its_link_works(web, repos, user, s1):
    baseline(repos, user, XSS, ["LB"])
    path = open_page(web)
    assert post_scan(web, path, lab("LB"), source_tray=XSS).status_code == 303
    page = web.get(path).text
    assert "<img src=x" not in page and "&lt;img" in page
    link = re.search(r'取自出貨盤 <a href="([^"]*)"', page).group(1)
    assert web.get(html.unescape(link)).status_code == 200
    web.post(f"{path}/submit", follow_redirects=False)
    done = web.get(path).text
    assert "<img src=x" not in done
    assert "<img src=x" not in web.get("/trays").text


# ==================================================================================== source tray through the panel (re-verification of 2235887)


@pytest.fixture
def unbound_a2(repos, user):
    """A1 bound; A2 in the master but GTIN2 NOT bound; S1 holds an A1 piece; S2 holds one A2 piece (so a bind can borrow it)."""
    import_items(repos, [EcRow("A1", "脊椎螺釘", "", {}), EcRow("A2", "骨板", "", {})])
    bind_gtin(repos, GTIN, "A1", user)
    baseline(repos, user, "S1", ["L1"])
    put(repos, user, CO, "A2", "LQ", 1, tray_no="S2")


def test_the_panel_search_round_trip_keeps_the_source_tray(web, repos, unbound_a2):
    path = open_page(web)
    r = post_scan(web, path, lab("LQ", GTIN2), source_tray="S2")
    assert r.status_code == 200 and "新的條碼：請綁定品項" in r.text
    # the search form is a GET: submit exactly what the browser would send
    action, fields = form_fields(r.text, path)
    assert fields.get("source_tray") == "S2" and fields["pending"] == lab("LQ", GTIN2)
    fields["q"] = "骨板"
    searched = web.get(action, params=fields)
    assert searched.status_code == 200 and "綁定並加入" in searched.text
    for suffix in ("/bind", "/unregistered"):
        _, f = form_fields(searched.text, suffix)
        assert f["source_tray"] == "S2", suffix
    action, f = form_fields(searched.text, "/bind", 'value="A2"')
    assert web.post(action, data=f, follow_redirects=False).status_code == 303
    added = doc_of(repos, path).lines[-1]
    assert (added.item_code, added.lot, added.source_tray) == ("A2", "LQ", "S2")
    web.post(f"{path}/submit", follow_redirects=False)
    assert tray(repos, CO, "S2") == {}
    assert tray(repos, H, "S1")[("A2", "LQ")] == 1


def test_bind_then_expiry_prompt_chain_keeps_the_source_tray(web, repos, unbound_a2):
    path = open_page(web)
    raw = lab("LQ", GTIN2, "200101")
    r = post_scan(web, path, raw, source_tray="S2")
    assert "新的條碼：請綁定品項" in r.text  # the unbound GTIN comes first
    action, f = form_fields(r.text, "/bind", 'value="A2"')
    assert f["source_tray"] == "S2"
    r = web.post(action, data=f, follow_redirects=False)  # bound now; the expiry rule speaks
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    action, f = form_fields(r.text, "/scan")
    assert f["source_tray"] == "S2" and f["raw"] == raw
    f["expiry_reason"] = "急件"
    assert web.post(action, data=f, follow_redirects=False).status_code == 303
    added = doc_of(repos, path).lines[-1]
    assert (added.item_code, added.source_tray, added.expiry_reason) == ("A2", "S2", "急件")
    web.post(f"{path}/submit", follow_redirects=False)
    assert lot_total(repos, CO, "A2", "LQ") == 0  # the piece came from S2, not from loose stock
    assert loose(repos) == {}


def test_unlisted_then_expiry_chain_keeps_the_source_tray(web, repos, user, s1):
    other = documents.create_baseline(repos, CO, "S2", user)
    documents.add_line(repos, other, sc(repos, "UL", GTIN3, "200101"), reason="新品尚未建檔")
    documents.submit_simple(repos, other, user)
    path = open_page(web)
    raw = lab("UL", GTIN3, "200101")
    r = post_scan(web, path, raw, source_tray="S2")
    action, f = form_fields(r.text, "/unregistered")
    f["reason"] = "新品尚未建檔"
    r = web.post(action, data=f, follow_redirects=False)
    assert r.status_code == 400 and "效期剩不到一年，請填原因" in r.text
    action, f = form_fields(r.text, "/unregistered")
    assert f["source_tray"] == "S2" and f["reason"] == "新品尚未建檔"
    f["expiry_reason"] = "急件"
    assert web.post(action, data=f, follow_redirects=False).status_code == 303
    added = doc_of(repos, path).lines[-1]
    assert (added.source_tray, added.reason, added.expiry_reason) == ("S2", "新品尚未建檔", "急件")


def test_an_own_tray_source_through_the_panel_is_refused_and_keeps_the_panel_state(web, repos, unbound_a2):
    path = open_page(web)
    r = post_scan(web, path, lab("LQ", GTIN2), source_tray="S1")
    _, f = form_fields(r.text, "/unregistered")
    f["reason"] = "x"
    r = web.post(f"{path}/unregistered", data=f, follow_redirects=False)
    assert r.status_code == 400 and "來源出貨盤不能是這張借出單的出貨盤" in r.text
    assert len(doc_of(repos, path).lines) == 1


def test_a_hostile_source_tray_in_the_panel_url_is_escaped_and_inert(web, repos, unbound_a2):
    path = open_page(web)
    r = web.get(path, params={"pending": lab("LQ", GTIN2), "source_tray": XSS})
    assert r.status_code == 200 and "<img src=x" not in r.text and "&lt;img" in r.text or "&#34;&gt;&lt;img" in r.text
    _, f = form_fields(r.text, "/unregistered")
    assert f["source_tray"] == XSS  # the browser would send it back unchanged: accepted as a tray name, not executed
    r = web.get(path, params={"pending": lab("LQ", GTIN2), "source_tray": "a\x00b"})
    assert r.status_code in (200, 400, 422)
    f["reason"] = "x"
    r = web.post(f"{path}/unregistered", data={**f, "source_tray": "a\x00b"}, follow_redirects=False)
    assert r.status_code == 400 and len(doc_of(repos, path).lines) == 1


@pytest.mark.parametrize("kind", ["inbound", "baseline"])
def test_inbound_and_baseline_panels_ignore_an_empty_source_tray_and_refuse_a_filled_one(web, repos, user, master, kind):
    import_items(repos, [EcRow("A3", "第三品項", "", {})])
    if kind == "inbound":
        path = web.post("/inbound", data={"from_wh": "冠亞倉", "to_wh": ""}, follow_redirects=False).headers["location"]
    else:
        path = web.post("/baseline", data={"to_wh": CO, "tray_no": "T1"}, follow_redirects=False).headers["location"]
    fresh = lab("N1", "00000000000024")
    page = web.post(f"{path}/scan", data={"raw": fresh}, follow_redirects=False).text
    assert "新的條碼：請綁定品項" in page
    _, f = form_fields(page, "/unregistered")
    assert f["source_tray"] == ""  # the empty hidden field is what the panel sends
    f["reason"] = "新品"
    assert web.post(f"{path}/unregistered", data=f, follow_redirects=False).status_code == 303
    page = web.post(f"{path}/scan", data={"raw": lab("N2", "00000000000031")}, follow_redirects=False).text
    action, f = form_fields(page, "/bind", 'value="A3"')
    assert f["source_tray"] == "" and web.post(action, data=f, follow_redirects=False).status_code == 303
    page = web.post(f"{path}/scan", data={"raw": lab("N3", "00000000000048")}, follow_redirects=False).text
    _, f = form_fields(page, "/unregistered")
    f.update(reason="新品", source_tray="S2")
    before = len(documents.get_document(repos, int(path.rsplit("/", 1)[1]), kind).lines)
    r = web.post(f"{path}/unregistered", data=f, follow_redirects=False)
    assert r.status_code == 400 and CJK.search(re.search(r'<p class="error">(.*?)</p>', r.text, re.S).group(1))
    repos.session.expire_all()
    assert len(documents.get_document(repos, int(path.rsplit("/", 1)[1]), kind).lines) == before
    # a filled value on the GET (search) of these pages only echoes into the hidden field; posting it back is refused
    got = web.get(path, params={"pending": lab("N3", "00000000000048"), "source_tray": "S2"})
    assert got.status_code == 200
    _, f = form_fields(got.text, "/unregistered")
    f["reason"] = "新品"
    assert web.post(f"{path}/unregistered", data=f, follow_redirects=False).status_code == 400
