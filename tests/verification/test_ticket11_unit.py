# ruff: noqa: F811
"""Independent verification of ticket #11「對帳」 (spec #1, stories 48, 49, 51; shared 1/2/7).

Maps to docs/test-plans/ticket-11.md. Service-level tests run on in-memory SQLite via the shared
`repos` fixture; HTTP tests go through TestClient (the smoke seam); race tests use a migrated
SQLite file with one session per request (same pattern as tests/test_document_races.py).
Every report is built in memory: no xlsx or photo is ever written into the repository.
"""

import ast
import csv
import html
import inspect
import io
import random
import re
import threading
import time
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pytest
from openpyxl import Workbook
from sqlalchemy import event, select, text

from app.models import Movement, User
from app.repositories import MovementRepo, Repositories
from app.services import (
    documents,
    inventory,
    loans,
    reconcile as reconcile_service,
    returns,
)
from app.services.catalog import (
    MAX_COLUMNS,
    MAX_DATA_ROWS,
    MAX_UPLOAD_BYTES,
    TRACKED_WAREHOUSES,
    EcRow,
    bind_gtin,
    import_items,
    parse_ec_report,
    resolve_scan,
)
from app.services.errors import ReportFormatError
from app.services.reconcile import Diff, reconcile, reconcile_report
from app.web import items_routes, reconcile_routes, report_upload

from test_document_races import filedb, run_in_threads  # noqa: F401  (filedb is a fixture)
from test_svc_loans import COMPANY, put_in_tray, stock_loose  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
REAL_FIXTURE = ROOT / "tests" / "fixtures" / "ec_report.csv"
EC_HEADER = next(csv.reader(io.StringIO(REAL_FIXTURE.read_text(encoding="utf-8-sig"))))

CO1, CO2, LINKOU, TAIPEI, KEELUNG = TRACKED_WAREHOUSES
HOSPITALS = (LINKOU, TAIPEI, KEELUNG)
HEADER = ["品項編碼", "品項名稱", "規格", *TRACKED_WAREHOUSES]
GTIN_A = "04719886972191"  # bound to A1 by the shared `bound_item` fixture
GTIN_B = "04719886972208"  # bound to B2 by the `two_items` fixture
CELL = re.compile(r"<td>(.*?)</td>", re.S)
ROW = re.compile(r"<tr>(.*?)</tr>", re.S)
NO_DATA = "沒有任何品項"


# --------------------------------------------------------------------------- builders


def qty_cells(**qty):
    return [qty.get(w, 0) for w in TRACKED_WAREHOUSES]


def rowof(code, name="脊椎螺釘", spec="", **qty):
    return [code, name, spec, *qty_cells(**qty)]


def csv_bytes(rows, header=HEADER, encoding="utf-8-sig", newline="\n") -> bytes:
    buf = io.StringIO()
    csv.writer(buf, lineterminator=newline).writerows([header, *rows])
    return buf.getvalue().encode(encoding)


def xlsx_bytes(rows, header=HEADER, title_rows=0) -> bytes:
    wb = Workbook()
    ws = wb.active
    for i in range(title_rows):
        ws.append([f"EC 按倉庫庫存 {i}"])
    if header is not None:
        ws.append(header)
    for r in rows:
        ws.append(list(r))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def patch_zip(data: bytes, member: str, fn) -> bytes:
    """A copy of an xlsx with one member rewritten by fn(bytes) -> bytes."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as zin,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout,
    ):
        for info in zin.infolist():
            content = zin.read(info.filename)
            zout.writestr(
                info.filename, fn(content) if info.filename == member else content
            )
    return out.getvalue()


def post(client, data: bytes, filename="ec.csv", field="file"):
    return client.post(
        "/reconcile", files={field: (filename, data, "application/octet-stream")}
    )


def table(response_text: str) -> list[list[str]]:
    """The cells of every body row of the (single) result table, HTML-unescaped."""
    body = (
        response_text.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        if "<tbody>" in response_text
        else ""
    )
    return [[html.unescape(c) for c in CELL.findall(r)] for r in ROW.findall(body)]


def error_of(response_text: str) -> str:
    m = re.search(r'<p class="error">(.*?)</p>', response_text, re.S)
    return html.unescape(m.group(1)) if m else ""


def diffs(rows: list[Diff]) -> list[tuple]:
    return [(d.item_code, d.warehouse, d.ec_qty, d.poc_qty) for d in rows]


def ec(code, name="脊椎螺釘", **qty):
    return EcRow(code, name, "", qty)


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend(attrs)


def tags_of(page: str) -> Tags:
    parser = Tags()
    parser.feed(page)
    return parser


@pytest.fixture
def two_items(repos, user, bound_item):
    """A1 (GTIN_A, bound by `bound_item`) and B2 人工椎間盤 (GTIN_B)."""
    import_items(repos, [EcRow("B2", "人工椎間盤", "", {})])
    bind_gtin(repos, GTIN_B, "B2", user)


@pytest.fixture
def stocked(repos, user, bound_item, scan):
    """PoC: 冠亞暫存倉 holds 3 pieces of A1 (loose 2 + tray S1 1)."""
    stock_loose(repos, user, scan, ["L1", "L2"])
    put_in_tray(repos, user, scan, ["L3"], tray_no="S1")


def ledger_dump(session, skip=("activity_log",)) -> dict[str, list]:
    """Every row of every table (sqlite_master), so 'nothing was written' means all of it."""
    names = [
        r[0]
        for r in session.execute(
            text("select name from sqlite_master where type='table' order by name")
        )
    ]
    return {
        n: [
            tuple(r)
            for r in session.execute(text(f'select * from "{n}" order by 1, 2'))
        ]
        for n in names
        if n not in skip and not n.startswith("sqlite_")
    }


# =========================================================== AC1: PoC quantity = sum over all lots and trays


def test_the_poc_quantity_is_loose_stock_plus_every_tray_minus_what_left(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1", "L2", "L2"])  # loose 3
    put_in_tray(repos, user, scan, ["L3", "L3", "L4"], tray_no="S1")  # tray S1: 3
    put_in_tray(repos, user, scan, ["L5"], tray_no="S2")  # tray S2: 1
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=7)]) == []
    assert diffs(reconcile(repos, [ec("A1", 冠亞暫存倉=6)])) == [("A1", CO1, 6, 7)]


def test_a_full_journey_inbound_baseline_loan_return_used_exchange_all_land_in_the_right_warehouse(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1", "L2", "L2", "L2"])  # loose 4 in 冠亞暫存倉
    put_in_tray(repos, user, scan, ["T1", "T1", "T2"], tray_no="S1")  # S1: 3
    put_in_tray(repos, user, scan, ["T3", "T3"], tray_no="S2")  # S2: 2
    out1 = loans.start_loan(repos, COMPANY, LINKOU, "S1", user)
    loans.submit_loan(repos, out1, user)
    out2 = loans.start_loan(repos, COMPANY, TAIPEI, "S2", user)
    loans.submit_loan(repos, out2, user)
    # company: loose 4; 林口長庚 3; 台北長庚 2
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=4, 林口長庚=3, 台北長庚=2)]) == []
    ret = returns.start_return(repos, out1.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, 1 if line.lot == "T1" else 0)  # one T1 used up
    returns.submit_return(repos, ret, user)
    # company: loose 4 + 2 back in S1 = 6; 林口 0; 台北 2; 已使用 1 (not compared)
    assert (
        reconcile(repos, [ec("A1", 冠亞暫存倉=6, 林口長庚=0, 台北長庚=2, 基隆長庚=0)])
        == []
    )
    # an exchange sends one loose piece back to the supplier warehouse
    exc = documents.create_document(repos, "exchange_out", COMPANY, "冠亞倉", user)
    inventory.post(
        repos,
        document=exc,
        specs=[
            inventory.MoveSpec(
                "A1", "L1", None, None, 1, (COMPANY, None), ("冠亞倉", None)
            )
        ],
        user=user,
    )
    repos.commit()
    assert diffs(reconcile(repos, [ec("A1", 冠亞暫存倉=6, 台北長庚=2)])) == [
        ("A1", CO1, 6, 5)
    ]
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=5, 台北長庚=2)]) == []


def test_the_second_company_warehouse_and_the_other_hospitals_are_each_compared(
    repos, user, two_items, scan
):
    stock_loose(
        repos, user, scan, ["L1", "L1"], company="天誠倉"
    )  # 天誠寄存倉: 2 of A1
    put_in_tray(repos, user, scan, ["T1"], tray_no="K1", company=CO2)
    loan = loans.start_loan(repos, CO2, KEELUNG, "K1", user)
    loans.submit_loan(repos, loan, user)  # 基隆長庚: 1
    assert reconcile(repos, [ec("A1", 天誠寄存倉=2, 基隆長庚=1)]) == []
    assert diffs(reconcile(repos, [ec("A1", 天誠寄存倉=1, 台北長庚=1)])) == [
        ("A1", CO2, 1, 2),
        ("A1", TAIPEI, 1, 0),
        ("A1", KEELUNG, 0, 1),
    ]


def test_lots_netting_to_zero_across_the_warehouse_do_not_show_a_difference(
    repos, user, bound_item, scan
):
    # lot X is short by one (negative) while lot Y has one extra: the item's sum in the warehouse is the spec's quantity
    put_in_tray(repos, user, scan, ["Y"], tray_no="S1")  # +1 Y in S1
    loan = loans.start_loan(repos, COMPANY, LINKOU, "S1", user)
    loans.submit_loan(repos, loan, user)  # Y moved to the hospital
    loan2 = loans.start_loan(repos, COMPANY, TAIPEI, "S9", user)
    loans.add_loan_scan(repos, loan2, scan("X"))  # X was never stocked: company X = -1
    loans.submit_loan(repos, loan2, user)
    stock_loose(repos, user, scan, ["Z"])  # +1 loose Z in the company
    assert inventory.lot_qty(repos, COMPANY, "A1", "X") == -1
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=0, 林口長庚=1, 台北長庚=1)]) == []


def test_a_negative_poc_balance_is_listed_and_a_negative_ec_quantity_can_match_it(
    repos, user, bound_item, scan
):
    loan = loans.start_loan(repos, COMPANY, LINKOU, "S9", user)
    loans.add_loan_scan(repos, loan, scan("NOSTOCK"))
    loans.submit_loan(repos, loan, user)  # company -1, hospital +1
    assert diffs(reconcile(repos, [ec("A1", 林口長庚=1)])) == [("A1", CO1, 0, -1)]
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=-1, 林口長庚=1)]) == []
    assert diffs(reconcile(repos, [ec("A1", 冠亞暫存倉=-2, 林口長庚=1)])) == [
        ("A1", CO1, -2, -1)
    ]


def test_loan_stock_at_a_hospital_is_what_the_loan_delivered_not_what_was_prefilled_and_removed(
    repos, user, bound_item, scan
):
    put_in_tray(repos, user, scan, ["L1", "L2"], tray_no="S1")
    loan = loans.start_loan(repos, COMPANY, LINKOU, "S1", user)
    removed = next(line for line in loan.lines if line.lot == "L2")
    loans.remove_line(repos, removed, "破損")
    loans.submit_loan(repos, loan, user)
    # L1 went to the hospital; the removed L2 went to loose company stock: both still count somewhere
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=1, 林口長庚=1)]) == []


def test_a_return_with_everything_used_leaves_zero_at_the_hospital_and_nothing_in_the_company_for_that_tray(
    repos, user, bound_item, scan
):
    put_in_tray(repos, user, scan, ["L1", "L1"], tray_no="S1")
    loan = loans.start_loan(repos, COMPANY, LINKOU, "S1", user)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    for line in ret.lines:
        returns.set_used(repos, line, line.qty)
    returns.submit_return(repos, ret, user)
    assert (
        reconcile(repos, []) == []
    )  # the whole ledger is back to zero in the 5 warehouses
    assert diffs(reconcile(repos, [ec("A1", 林口長庚=2)])) == [("A1", LINKOU, 2, 0)]


def test_the_poc_total_equals_three_independent_ways_over_random_journeys(
    repos, user, two_items, scan, session
):
    """Model check: for seeded random journeys the reconcile figures equal (a) the `sums` query summed per
    item, (b) a plain Python replay of every movement row; an EC report copied from them matches exactly and
    a single perturbed cell yields exactly one difference."""

    def scan2(idx, lot):
        return scan(lot, gtin=(GTIN_A, GTIN_B)[idx])

    done = {k: 0 for k in ("inbound", "baseline", "loan", "return", "exchange")}
    hospital_cells = 0
    for seed in range(6):
        rnd = random.Random(seed)
        tray_n = 0
        for step in range(30):
            op = rnd.choice(["inbound", "baseline", "loan", "return", "exchange"])
            done[op] += 1
            if op == "inbound":
                doc = documents.create_inbound(
                    repos, rnd.choice(["冠亞倉", "天誠倉"]), None, user
                )
                for _ in range(rnd.randint(1, 4)):
                    documents.add_line(
                        repos, doc, scan2(rnd.randint(0, 1), f"L{rnd.randint(1, 3)}")
                    )
                documents.submit_simple(repos, doc, user)
            elif op == "baseline":
                tray_n += 1
                doc = documents.create_baseline(
                    repos, rnd.choice([CO1, CO2]), f"R{seed}-{tray_n}", user
                )
                for _ in range(rnd.randint(1, 3)):
                    documents.add_line(
                        repos, doc, scan2(rnd.randint(0, 1), f"B{rnd.randint(1, 3)}")
                    )
                documents.submit_simple(repos, doc, user)
            elif op == "loan":
                here = [t for t in inventory.trays(repos) if t.warehouse in (CO1, CO2)]
                if not here:
                    continue
                t = rnd.choice(here)
                loan = loans.start_loan(
                    repos, t.warehouse, rnd.choice(HOSPITALS), t.tray_no, user
                )
                if rnd.random() < 0.4:
                    loans.add_loan_scan(
                        repos, loan, scan2(rnd.randint(0, 1), f"X{rnd.randint(1, 2)}")
                    )
                loans.submit_loan(repos, loan, user)
            elif op == "return":
                open_ = loans.open_loans(repos)
                if not open_:
                    continue
                ret = returns.start_return(repos, rnd.choice(open_).id, user)
                for line in ret.lines:
                    returns.set_used(repos, line, rnd.randint(0, line.qty))
                returns.submit_return(repos, ret, user)
            else:
                exc = documents.create_document(
                    repos, "exchange_out", rnd.choice([CO1, CO2]), "冠亞倉", user
                )
                frm = exc.from_wh
                inventory.post(
                    repos,
                    document=exc,
                    specs=[
                        inventory.MoveSpec(
                            "A1",
                            "L1",
                            None,
                            None,
                            rnd.randint(1, 2),
                            (frm, None),
                            ("冠亞倉", None),
                        )
                    ],
                    user=user,
                )
                repos.commit()

        # (b) replay of every movement row, in Python
        replay: dict[tuple[str, str], int] = {}
        for m in session.scalars(select(Movement)):
            if m.to_wh in TRACKED_WAREHOUSES:
                replay[(m.item_code, m.to_wh)] = (
                    replay.get((m.item_code, m.to_wh), 0) + m.qty
                )
            if m.from_wh in TRACKED_WAREHOUSES:
                replay[(m.item_code, m.from_wh)] = (
                    replay.get((m.item_code, m.from_wh), 0) - m.qty
                )
        # (a) the existing `sums` query, summed over lots
        via_sums: dict[tuple[str, str], int] = {}
        for wh in TRACKED_WAREHOUSES:
            for b in inventory.content(repos, wh):
                via_sums[(b.item_code, wh)] = via_sums.get((b.item_code, wh), 0) + b.qty
        nonzero = {k: v for k, v in replay.items() if v}
        hospital_cells += sum(1 for (_, wh) in nonzero if wh in HOSPITALS)
        assert {k: v for k, v in via_sums.items() if v} == nonzero, seed

        rows = [
            ec(code, name, **{w: nonzero.get((code, w), 0) for w in TRACKED_WAREHOUSES})
            for code, name in (("A1", "脊椎螺釘"), ("B2", "人工椎間盤"))
        ]
        assert reconcile(repos, rows) == [], (
            seed
        )  # an EC report equal to the ledger has no difference
        # no EC row at all: every non-zero ledger cell is listed with EC 0
        assert {
            (d.item_code, d.warehouse): d.poc_qty for d in reconcile(repos, [])
        } == nonzero, seed
        # one perturbed cell: exactly that cell is listed
        code, wh = rnd.choice(
            [(c, w) for c in ("A1", "B2") for w in TRACKED_WAREHOUSES]
        )
        bump = rnd.choice([-3, -1, 1, 5])
        rows = [
            ec(
                c,
                n,
                **{
                    w: nonzero.get((c, w), 0) + (bump if (c, w) == (code, wh) else 0)
                    for w in TRACKED_WAREHOUSES
                },
            )
            for c, n in (("A1", "脊椎螺釘"), ("B2", "人工椎間盤"))
        ]
        poc = nonzero.get((code, wh), 0)
        assert diffs(reconcile(repos, rows)) == [(code, wh, poc + bump, poc)], seed
    assert min(done.values()) >= 10 and hospital_cells >= 6, (done, hospital_cells)  # the journeys were not trivial


# =========================================================== AC2: only unequal rows, five columns


def test_only_unequal_pairs_are_returned_and_equal_pairs_including_zero_are_not(
    repos, user, two_items, scan
):
    stock_loose(repos, user, scan, ["L1"])  # A1 company 1
    rows = [
        ec(
            "A1", 冠亞暫存倉=1, 天誠寄存倉=0, 林口長庚=0, 台北長庚=0, 基隆長庚=0
        ),  # all equal
        ec("B2", "人工椎間盤", 林口長庚=0),  # all zero both sides
    ]
    assert reconcile(repos, rows) == []


def test_each_difference_carries_code_name_warehouse_ec_and_poc_in_that_order(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1"])
    (d,) = reconcile(repos, [ec("A1", "EC 上的舊名稱", 冠亞暫存倉=9)])
    assert [f for f in Diff.__dataclass_fields__] == [
        "item_code",
        "name",
        "warehouse",
        "ec_qty",
        "poc_qty",
    ]
    assert (d.item_code, d.name, d.warehouse, d.ec_qty, d.poc_qty) == (
        "A1",
        "脊椎螺釘",
        CO1,
        9,
        1,
    )  # master name wins


def test_the_report_name_is_used_for_an_item_the_poc_has_never_seen_and_blank_stays_blank(
    repos,
):
    assert [
        (d.name)
        for d in reconcile(
            repos, [ec("N1", "只有 EC", 林口長庚=1), ec("N2", "", 林口長庚=1)]
        )
    ] == ["只有 EC", ""]


def test_results_sort_by_item_code_text_then_by_the_tracked_warehouse_order(repos):
    rows = [
        ec("A2", 基隆長庚=1, 冠亞暫存倉=1),
        ec("A10", 台北長庚=1),
        ec("a1", 天誠寄存倉=1),
        ec("B", 林口長庚=1),
    ]
    assert [(d.item_code, d.warehouse) for d in reconcile(repos, rows)] == [
        ("A10", TAIPEI),
        ("A2", CO1),
        ("A2", KEELUNG),
        ("B", LINKOU),
        ("a1", CO2),
    ]


def test_the_page_table_has_exactly_the_five_headings_in_order_and_one_row_per_difference(
    logged_in_client, stocked
):
    r = post(
        logged_in_client,
        csv_bytes(
            [
                rowof("A1", 冠亞暫存倉=2, 林口長庚=1),
                rowof("Z9", "只有 EC", 天誠寄存倉=4),
            ]
        ),
    )
    assert r.status_code == 200
    heads = re.findall(r"<th>(.*?)</th>", r.text)
    assert heads == ["品項編碼", "品項名稱", "倉庫", "EC 數量", "PoC 數量"]
    assert table(r.text) == [
        ["A1", "脊椎螺釘", CO1, "2", "3"],
        ["A1", "脊椎螺釘", LINKOU, "1", "0"],
        ["Z9", "只有 EC", CO2, "4", "0"],
    ]
    assert "報表共 2 個品項，3 筆差異。" in r.text


def test_when_nothing_differs_the_page_says_all_agree_and_shows_no_table(
    logged_in_client, stocked
):
    r = post(logged_in_client, csv_bytes([rowof("A1", 冠亞暫存倉=3)]))
    assert r.status_code == 200 and "全部一致" in r.text and "<table" not in r.text
    assert "報表共 1 個品項" in r.text


def test_a_get_shows_the_form_and_the_compared_warehouses_but_no_result(
    logged_in_client, stocked
):
    r = logged_in_client.get("/reconcile")
    assert r.status_code == 200 and "<table" not in r.text and "全部一致" not in r.text
    assert "冠亞暫存倉、天誠寄存倉、林口長庚、台北長庚、基隆長庚" in r.text
    assert "原廠倉不參與" in r.text and "只讀取" in r.text
    assert (
        'name="file"' in r.text
        and 'accept=".xlsx,.csv"' in r.text
        and "required" in r.text
    )


# =========================================================== AC3: EC-only and PoC-only items


def test_ec_has_it_poc_does_not_and_poc_has_it_ec_does_not_are_both_listed(
    repos, user, two_items, scan
):
    stock_loose(repos, user, scan, ["L1", "L1"])  # PoC: A1 company 2; B2 nothing
    rows = [ec("B2", "人工椎間盤", 林口長庚=3), ec("C3", "EC 獨有", 天誠寄存倉=1)]
    assert diffs(reconcile(repos, rows)) == [
        ("A1", CO1, 0, 2),  # PoC only
        ("B2", LINKOU, 3, 0),  # EC only (known to the master, no movements)
        ("C3", CO2, 1, 0),  # EC only (unknown to the master)
    ]


def test_an_unregistered_item_the_clerk_scanned_in_is_a_poc_only_difference(
    repos, user, scan
):
    doc = documents.create_inbound(repos, "冠亞倉", None, user)
    documents.add_line(
        repos, doc, resolve_scan(repos, "(01)04719886972215(10)ZZ"), reason="主檔沒有"
    )
    documents.submit_simple(repos, doc, user)
    (d,) = reconcile(repos, [])
    assert (d.item_code, d.warehouse, d.ec_qty, d.poc_qty) == (
        "UNREG-04719886972215",
        CO1,
        0,
        1,
    )
    assert d.name == "未建檔品項"


def test_an_item_that_only_has_a_report_row_of_all_zeros_and_no_stock_is_not_listed(
    repos,
):
    assert reconcile(repos, [ec("Q1", "零", 冠亞暫存倉=0, 林口長庚=0)]) == []


# =========================================================== AC4: supplier warehouses and virtual locations are never compared


def test_supplier_warehouses_the_consumed_and_opening_locations_never_appear_even_when_their_ledger_is_off(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1"])  # 冠亞倉 -1 in the ledger, 冠亞暫存倉 +1
    put_in_tray(repos, user, scan, ["T1"], tray_no="S1")  # 期初 -1
    loan = loans.start_loan(repos, COMPANY, LINKOU, "S1", user)
    loans.submit_loan(repos, loan, user)
    ret = returns.start_return(repos, loan.id, user)
    returns.set_used(repos, ret.lines[0], 1)
    returns.submit_return(repos, ret, user)  # 已使用 +1
    report = ec(
        "A1", 冠亞暫存倉=1, 冠亞倉=999, 天誠倉=-5, 已使用=77, 期初=-2
    )  # these keys must be ignored
    assert reconcile(repos, [report]) == []
    seen = {
        d.warehouse
        for d in reconcile(
            repos,
            [ec("A1", 冠亞暫存倉=9, 林口長庚=9, 台北長庚=9, 基隆長庚=9, 天誠寄存倉=9)],
        )
    }
    assert seen <= set(TRACKED_WAREHOUSES) and seen == set(TRACKED_WAREHOUSES)


def test_garbage_in_the_supplier_columns_and_all_other_ec_columns_is_ignored_over_http(
    logged_in_client, stocked
):
    header = EC_HEADER
    row = [""] * len(header)
    for name, value in (
        ("品項編碼", "A1"),
        ("品項名稱", "脊椎螺釘"),
        ("冠亞暫存倉", "3"),
        ("冠亞倉", "很多"),
        ("天誠倉", "<b>"),
        ("序號", "abc"),
        ("合計", "N/A"),
        ("不合格品倉", "x y"),
        ("冠亞寄存倉", "=1+1"),
    ):
        row[header.index(name)] = value
    r = post(logged_in_client, csv_bytes([row], header=header))
    assert r.status_code == 200 and "全部一致" in r.text


def test_the_real_ec_fixture_header_with_its_33_columns_reconciles(logged_in_client):
    # hand-read from tests/fixtures/ec_report.csv: A1001 冠亞暫存倉 1,234 / 林口長庚 20 / 基隆長庚 46 (天誠寄存倉 0);
    # B2002 天誠寄存倉 7 / 林口長庚 5 / 台北長庚 3; every other column (冠亞倉 500, 合計, 序號 ...) is ignored
    r = post(logged_in_client, REAL_FIXTURE.read_bytes(), "ec_report.csv")
    assert r.status_code == 200
    assert table(r.text) == [
        ["A1001", "脊椎椎弓根螺釘", CO1, "1234", "0"],
        ["A1001", "脊椎椎弓根螺釘", LINKOU, "20", "0"],
        ["A1001", "脊椎椎弓根螺釘", KEELUNG, "46", "0"],
        ["B2002", "人工椎間盤", CO2, "7", "0"],
        ["B2002", "人工椎間盤", LINKOU, "5", "0"],
        ["B2002", "人工椎間盤", TAIPEI, "3", "0"],
    ]
    assert "報表共 2 個品項，6 筆差異。" in r.text


# =========================================================== EC quantities in every shape


@pytest.mark.parametrize(
    "cell,expected",
    [
        ("5", 5),
        ("1,234", 1234),
        ("12,345,678", 12345678),
        (" 7 ", 7),
        ("2.0", 2),
        ("2.00", 2),
        ("-3", -3),
        ("-1,000", -1000),
        ("", 0),
        ("   ", 0),
        ("007", 7),
        ("0", 0),
        ("-0", 0),
        ("999999999999", 999999999999),
        ("-999999999999", -999999999999),
    ],
)
def test_ec_quantities_that_are_whole_numbers_are_read(cell, expected):
    rows = parse_ec_report(
        csv_bytes([["A1", "x", "", cell, 0, 0, 0, 0]]), "r.csv", require_warehouses=True
    )
    assert rows[0].qty_by_warehouse[CO1] == expected


@pytest.mark.parametrize(
    "cell",
    [
        "abc",
        "1.5",
        "0.5",
        "1e3",
        "1E3",
        "0x10",
        "+5",
        "NaN",
        "nan",
        "inf",
        "-inf",
        "1e999",
        "1_000",
        "1 000",
        "5%",
        "$5",
        "(5)",
        "5-",
        "'5",
        "=1+1",
        "@A1",
        "１２",
        "１,２３４",
        "١٢",
        "一二",
        "1，234",
        "9999999999999",
        "-9999999999999",
        "1.",
        ".5",
        "--5",
        "5.0.0",
        "1,2.5",
        "5 pcs",
        "N/A",
        "#N/A",
        "-",
    ],
)
def test_ec_quantities_that_are_not_whole_numbers_are_refused_with_a_message_never_read_as_zero(
    cell,
):
    with pytest.raises(ReportFormatError, match="數量欄位不是數字"):
        parse_ec_report(
            csv_bytes([["A1", "x", "", cell, 0, 0, 0, 0]]),
            "r.csv",
            require_warehouses=True,
        )


@pytest.mark.parametrize(
    "cell", ["abc", "１２", "1.5", "=1+1", "1e999", "inf", "9" * 13]
)
def test_a_bad_quantity_gives_400_over_http_and_changes_nothing(
    logged_in_client, session, stocked, cell
):
    before = ledger_dump(session)
    r = post(logged_in_client, csv_bytes([rowof("A1", 冠亞暫存倉=cell)]))
    assert (
        r.status_code == 400
        and "數量欄位不是數字" in error_of(r.text)
        and "<table" not in r.text
    )
    assert ledger_dump(session) == before


def test_a_hostile_quantity_cell_is_escaped_in_the_error_message(logged_in_client):
    r = post(
        logged_in_client,
        csv_bytes([rowof("A1", 冠亞暫存倉="<script>alert(1)</script>")]),
    )
    assert r.status_code == 400
    assert "<script>alert(1)</script>" not in r.text and "&lt;script&gt;" in r.text


def test_a_quantity_error_in_an_untracked_column_is_not_an_error(logged_in_client):
    header = [*HEADER, "備註", "合計"]
    r = post(
        logged_in_client, csv_bytes([[*rowof("A1"), "很多", "N/A"]], header=header)
    )
    assert r.status_code == 200 and "全部一致" in r.text


def test_xlsx_numeric_cells_floats_strings_and_blanks(logged_in_client, stocked):
    data = xlsx_bytes(
        [["A1", "脊椎螺釘", None, 3.0, "0", None, " 0 ", -0.0]],
    )
    r = post(logged_in_client, data, "ec.xlsx")
    assert r.status_code == 200 and "全部一致" in r.text


@pytest.mark.parametrize(
    "value", [2.5, True, "N/A", "#N/A", 10**20, 1e15, float("1e300")]
)
def test_xlsx_cells_that_are_not_whole_numbers_are_refused(logged_in_client, value):
    r = post(
        logged_in_client, xlsx_bytes([["A1", "x", "", value, 0, 0, 0, 0]]), "ec.xlsx"
    )
    assert r.status_code == 400 and "數量欄位" in r.text


def test_an_xlsx_date_cell_in_a_quantity_column_is_refused_not_misread(
    logged_in_client,
):
    import datetime

    r = post(
        logged_in_client,
        xlsx_bytes([["A1", "x", "", datetime.date(2026, 1, 2), 0, 0, 0, 0]]),
        "ec.xlsx",
    )
    assert r.status_code == 400 and "數量欄位" in r.text


def test_a_formula_cell_with_a_cached_value_reads_the_cached_value(
    logged_in_client, stocked
):
    data = xlsx_bytes([["A1", "脊椎螺釘", "", 3, 0, 0, 0, 0]])

    def add_formula(xml: bytes) -> bytes:
        s = xml.decode()
        patched = re.sub(r'(<c r="D2"[^>]*>)<v>3</v>', r"\1<f>1+2</f><v>3</v>", s)
        assert patched != s, s
        return patched.encode()

    patched = patch_zip(data, "xl/worksheets/sheet1.xml", add_formula)
    r = post(logged_in_client, patched, "ec.xlsx")
    assert r.status_code == 200 and "全部一致" in r.text


def test_text_that_looks_like_a_formula_in_name_and_code_is_shown_verbatim_as_text(
    logged_in_client,
):
    payloads = [
        '=HYPERLINK("http://evil.example","x")',
        "+cmd|' /C calc'!A0",
        "-2+3",
        "@SUM(1+1)",
        "=1+1",
    ]
    rows = [rowof(f"C{i}", p, 林口長庚=1) for i, p in enumerate(payloads)]
    r = post(logged_in_client, csv_bytes(rows))
    assert r.status_code == 200
    assert [row[1] for row in table(r.text)] == payloads
    assert 'href="http://evil.example"' not in r.text


# =========================================================== item codes: case, whitespace, width


def test_codes_differing_only_in_case_are_different_items_on_both_sides(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1", "L2"])  # A1 company 2
    got = diffs(reconcile(repos, [ec("a1", 冠亞暫存倉=2)]))
    assert got == [("A1", CO1, 0, 2), ("a1", CO1, 2, 0)]


@pytest.mark.parametrize(
    "code",
    [" A1", "A1 ", "\tA1\t", "A1\u3000", "\u00a0A1", "\u3000A1\u3000", " \u00a0A1 \t"],
)
def test_blanks_around_a_code_are_trimmed_and_the_row_matches(repos, user, bound_item, scan, code):
    stock_loose(repos, user, scan, ["L1"])
    data = csv_bytes([rowof(code, "脊椎螺釘", 冠亞暫存倉=1)])
    assert reconcile_report(repos, data, "r.csv").diffs == []


@pytest.mark.parametrize("code", ["Ａ１", "A 1", "A-1", "A１", "A1\u200b", "a1"])
def test_full_width_inner_spaces_and_zero_width_characters_make_a_different_code(
    repos, user, bound_item, scan, code
):
    stock_loose(repos, user, scan, ["L1"])
    got = diffs(reconcile(repos, [ec(code, 冠亞暫存倉=1)]))
    assert ("A1", CO1, 0, 1) in got and len(
        got
    ) == 2  # the real A1 is PoC-only, the look-alike is EC-only


def test_a_code_cell_that_is_blank_skips_the_row_even_when_quantities_are_set(repos):
    rows = parse_ec_report(
        csv_bytes(
            [["", "沒有編碼", "", 5, 5, 5, 5, 5], ["  ", "x", "", 1, 0, 0, 0, 0]]
        ),
        "r.csv",
        True,
    )
    assert rows == []
    with pytest.raises(ReportFormatError, match=NO_DATA):
        reconcile_report(
            repos, csv_bytes([["", "沒有編碼", "", 5, 5, 5, 5, 5]]), "r.csv"
        )


def test_numeric_codes_in_xlsx_read_without_a_decimal_point(repos):
    rows = parse_ec_report(
        xlsx_bytes(
            [[12345, "x", "", 1, 0, 0, 0, 0], [12345.0, "x", "", 1, 0, 0, 0, 0]]
        ),
        "r.xlsx",
        True,
    )
    assert [r.item_code for r in rows] == ["12345", "12345"]


def test_leading_zeros_in_a_text_code_are_kept(repos):
    assert diffs(
        reconcile(
            repos,
            parse_ec_report(
                csv_bytes([["00123", "x", "", 1, 0, 0, 0, 0]]), "r.csv", True
            ),
        )
    ) == [("00123", CO1, 1, 0)]


def test_the_same_item_on_several_rows_adds_up_and_two_rows_can_cancel(
    repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1", "L2", "L3"])
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=1), ec("A1", 冠亞暫存倉=2)]) == []
    two_rows = csv_bytes([rowof("A1", 冠亞暫存倉=5), rowof("A1 ", 冠亞暫存倉=-2)])  # the second code has a blank
    assert reconcile_report(repos, two_rows, "r.csv").diffs == []
    assert diffs(
        reconcile(repos, [ec("A1", 冠亞暫存倉=5), ec("A1", 冠亞暫存倉=5)])
    ) == [("A1", CO1, 10, 3)]


def test_the_first_row_name_is_used_when_a_poc_unknown_item_repeats_with_other_names(
    repos,
):
    (d,) = reconcile(
        repos, [ec("N1", "第一個名稱", 林口長庚=1), ec("N1", "第二個名稱", 林口長庚=1)]
    )
    assert (d.name, d.ec_qty) == ("第一個名稱", 2)


# =========================================================== header variants


def test_reordered_columns_and_extra_columns_around_the_header_are_fine(
    logged_in_client, stocked
):
    header = [
        "備註",
        *reversed(TRACKED_WAREHOUSES),
        "規格",
        "品項名稱",
        "合計",
        "品項編碼",
    ]
    row = ["x", 0, 0, 0, 0, 3, "", "脊椎螺釘", 3, "A1"]
    r = post(logged_in_client, csv_bytes([row], header=header))
    assert r.status_code == 200 and "全部一致" in r.text


def test_a_report_without_a_spec_column_is_still_reconcilable(
    logged_in_client, stocked
):
    header = ["品項編碼", "品項名稱", *TRACKED_WAREHOUSES]
    r = post(
        logged_in_client, csv_bytes([["A1", "脊椎螺釘", 3, 0, 0, 0, 0]], header=header)
    )
    assert r.status_code == 200 and "全部一致" in r.text


@pytest.mark.parametrize("missing", TRACKED_WAREHOUSES)
def test_a_report_missing_any_one_tracked_warehouse_column_is_refused_naming_it(
    logged_in_client, stocked, missing
):
    header = [h for h in HEADER if h != missing]
    keep = [i for i, h in enumerate(HEADER) if h != missing]
    row = [rowof("A1", 冠亞暫存倉=3)[i] for i in keep]
    r = post(logged_in_client, csv_bytes([row], header=header))
    assert (
        r.status_code == 400 and missing in error_of(r.text) and "<table" not in r.text
    )


def test_a_report_missing_all_warehouse_columns_names_all_five(repos):
    with pytest.raises(ReportFormatError) as e:
        reconcile_report(
            repos, csv_bytes([["A1", "x"]], header=["品項編碼", "品項名稱"]), "r.csv"
        )
    assert all(w in str(e.value) for w in TRACKED_WAREHOUSES)


def test_the_item_import_does_not_require_the_warehouse_columns_but_the_reconcile_does(
    logged_in_client, session
):
    data = csv_bytes([["A1", "新名稱"]], header=["品項編碼", "品項名稱"])
    assert (
        "匯入完成：新增 1、更新 0"
        in logged_in_client.post(
            "/items/import", files={"file": ("r.csv", data, "text/csv")}
        ).text
    )
    assert post(logged_in_client, data).status_code == 400


@pytest.mark.parametrize(
    "header",
    [
        ["品項編碼 ", "品項名稱", *TRACKED_WAREHOUSES],
        [" 品項編碼", "品項名稱", *TRACKED_WAREHOUSES],
        ["品項編碼", "品項名稱", " 冠亞暫存倉", *TRACKED_WAREHOUSES[1:]],
        ["品項編碼", "品項名稱", "冠亞暫存倉 ", *TRACKED_WAREHOUSES[1:]],
        ["品項編碼", "品項名稱", "冠亞暫存倉\u3000", *TRACKED_WAREHOUSES[1:]],
        ["品項編碼", "品項名稱", "冠亞暫存仓", *TRACKED_WAREHOUSES[1:]],
        [
            "品項編碼",
            "品項名稱",
            "林口長庚(實際)",
            *TRACKED_WAREHOUSES[:2],
            *TRACKED_WAREHOUSES[3:],
        ],
    ],
)
def test_headers_with_padding_or_look_alike_names_are_refused_not_read_as_zero(
    logged_in_client, stocked, header
):
    row = [("A1" if i == 0 else "x" if i == 1 else 3) for i in range(len(header))]
    r = post(logged_in_client, csv_bytes([row], header=header))
    assert r.status_code == 400 and "<table" not in r.text and error_of(r.text)


def test_title_and_blank_rows_above_the_header_are_skipped_in_csv_and_xlsx(
    logged_in_client, stocked
):
    body = [rowof("A1", 冠亞暫存倉=3)]
    wb_title = xlsx_bytes(body, title_rows=3)
    assert "全部一致" in post(logged_in_client, wb_title, "ec.xlsx").text
    prefix = "報表標題\n\n日期,2026-12-16\n".encode("utf-8")
    assert (
        "全部一致"
        in post(
            logged_in_client,
            prefix + csv_bytes(body).decode("utf-8-sig").encode(),
            "ec.csv",
        ).text
    )


def test_the_header_is_found_at_row_101_but_not_at_row_152(repos):
    body = [rowof("A1", 林口長庚=1)]
    ok = ("\n" * 100).encode() + csv_bytes(body, encoding="utf-8")
    assert reconcile_report(repos, ok, "r.csv").compared == 1
    with pytest.raises(ReportFormatError, match="表頭"):
        reconcile_report(repos, ("\n" * 152).encode() + csv_bytes(body, encoding="utf-8"), "r.csv")


def test_duplicate_item_header_rows_inside_the_data_are_just_rows_with_a_bad_quantity(
    repos,
):
    data = csv_bytes([rowof("A1", 林口長庚=1), HEADER])
    with pytest.raises(ReportFormatError, match="數量欄位"):
        reconcile_report(repos, data, "r.csv")


def test_a_merged_title_row_above_the_header_is_ignored_in_xlsx(
    logged_in_client, stocked
):
    wb = Workbook()
    ws = wb.active
    ws.append(["EC 按倉庫庫存報表"])
    ws.merge_cells("A1:H1")
    ws.append(HEADER)
    ws.append(rowof("A1", 冠亞暫存倉=3))
    out = io.BytesIO()
    wb.save(out)
    assert "全部一致" in post(logged_in_client, out.getvalue(), "ec.xlsx").text


def test_a_merged_header_cell_that_swallows_the_next_warehouse_header_is_refused(
    logged_in_client, stocked
):
    wb = Workbook()
    ws = wb.active
    ws.append(HEADER)
    ws.merge_cells(
        "D1:E1"
    )  # 冠亞暫存倉 spread over two columns: 天誠寄存倉's header is gone
    ws.append(rowof("A1", 冠亞暫存倉=3))
    out = io.BytesIO()
    wb.save(out)
    r = post(logged_in_client, out.getvalue(), "ec.xlsx")
    assert r.status_code == 400 and CO2 in error_of(r.text)


def test_merged_data_cells_read_as_blank_below_the_first_row(
    logged_in_client, repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1"])
    wb = Workbook()
    ws = wb.active
    ws.append(HEADER)
    ws.append(rowof("A1", 冠亞暫存倉=1))
    ws.append(rowof("A1", 冠亞暫存倉=0))
    ws.merge_cells(
        "A2:A3"
    )  # the second row's code cell becomes empty: that row is skipped
    out = io.BytesIO()
    wb.save(out)
    r = post(logged_in_client, out.getvalue(), "ec.xlsx")
    assert r.status_code == 200 and "全部一致" in r.text and "報表共 1 個品項" in r.text


def test_only_the_active_sheet_of_a_workbook_is_read_and_a_wrong_active_sheet_is_refused(
    logged_in_client, stocked
):
    wb = Workbook()
    notes = wb.active
    notes.title = "說明"
    notes.append(["這一頁不是報表"])
    data = wb.create_sheet("按倉庫庫存")
    data.append(HEADER)
    data.append(rowof("A1", 冠亞暫存倉=3))
    out = io.BytesIO()
    wb.active = 1  # the report sheet is the active one
    wb.save(out)
    assert "全部一致" in post(logged_in_client, out.getvalue(), "ec.xlsx").text
    out = io.BytesIO()
    wb.active = 0  # the notes sheet is active: no header found, a refusal rather than a wrong answer
    wb.save(out)
    r = post(logged_in_client, out.getvalue(), "ec.xlsx")
    assert r.status_code == 400 and "品項編碼" in r.text


def test_xlsx_with_a_lying_dimension_tag_is_read_in_full(
    logged_in_client, repos, user, bound_item, scan
):
    stock_loose(repos, user, scan, ["L1"])
    base = xlsx_bytes([rowof("A1", 冠亞暫存倉=1), rowof("Z9", "尾端", 林口長庚=2)])
    for ref in ("A1", "A1:B2", "A1:XFD1048576"):
        patched = patch_zip(
            base,
            "xl/worksheets/sheet1.xml",
            lambda x, ref=ref: re.sub(
                rb'<dimension ref="[^"]*"', b'<dimension ref="%s"' % ref.encode(), x
            ),
        )
        r = post(logged_in_client, patched, "ec.xlsx")
        assert table(r.text) == [["Z9", "尾端", LINKOU, "2", "0"]], ref


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8", "cp950"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_the_same_report_in_every_csv_encoding_and_in_xlsx_gives_the_same_table(
    logged_in_client, stocked, encoding, newline
):
    rows = [
        rowof("A1", 冠亞暫存倉=2, 林口長庚=1),
        rowof("Z9", "只有 EC 的品項", 天誠寄存倉=4),
    ]
    want = [
        ["A1", "脊椎螺釘", CO1, "2", "3"],
        ["A1", "脊椎螺釘", LINKOU, "1", "0"],
        ["Z9", "只有 EC 的品項", CO2, "4", "0"],
    ]
    assert (
        table(
            post(
                logged_in_client, csv_bytes(rows, encoding=encoding, newline=newline)
            ).text
        )
        == want
    )
    assert table(post(logged_in_client, xlsx_bytes(rows), "ec.xlsx").text) == want


def test_a_utf16_csv_and_junk_bytes_are_refused_not_crashed(logged_in_client):
    assert (
        post(logged_in_client, csv_bytes([rowof("A1")], encoding="utf-16")).status_code
        == 400
    )
    assert post(logged_in_client, b"\xff\xfe\x00\x81" * 100).status_code == 400


# =========================================================== empty and degenerate reports


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n\n\n",
        csv_bytes([]),
        csv_bytes([[]]),
        csv_bytes([["", "", "", 1, 1, 1, 1, 1]]),
    ],
)
def test_a_report_without_item_rows_is_refused_and_does_not_flag_the_whole_ledger(
    logged_in_client, stocked, data
):
    r = post(logged_in_client, data)
    assert r.status_code == 400 and "<table" not in r.text and error_of(r.text)


def test_an_xlsx_without_any_row_or_with_only_a_header_is_refused(logged_in_client):
    for data in (xlsx_bytes([]), xlsx_bytes([], header=None)):
        r = post(logged_in_client, data, "ec.xlsx")
        assert r.status_code == 400 and error_of(r.text)


# =========================================================== uploads: spoofing, size, bombs, limits


@pytest.mark.parametrize(
    "data,filename,fragment",
    [
        (csv_bytes([rowof("A1")]), "ec.xlsx", "xlsx"),  # csv bytes under an xlsx name
        (xlsx_bytes([rowof("A1")]), "ec.csv", ""),  # xlsx bytes under a csv name
        (b"%PDF-1.4 fake", "ec.csv", ""),
        (b"MZ\x90\x00" + b"\x00" * 100, "ec.xlsx", "xlsx"),
        (b"PK\x03\x04" + b"\x00" * 100, "ec.xlsx", "xlsx"),
        (b"", "ec.xlsx", "xlsx"),
        (csv_bytes([rowof("A1")]), "ec.xls", "xlsx 或 CSV"),
        (csv_bytes([rowof("A1")]), "ec.txt", "xlsx 或 CSV"),
        (csv_bytes([rowof("A1")]), "ec", "xlsx 或 CSV"),
        (csv_bytes([rowof("A1")]), "ec.csv.exe", "xlsx 或 CSV"),
        (csv_bytes([rowof("A1")]), "ec.xlsx.csv.php", "xlsx 或 CSV"),
        (csv_bytes([rowof("A1")]), ".csv.", "xlsx 或 CSV"),
    ],
)
def test_spoofed_or_wrongly_named_uploads_are_refused_with_a_chinese_message(
    logged_in_client, data, filename, fragment
):
    r = post(logged_in_client, data, filename)
    assert (
        r.status_code == 400 and fragment in error_of(r.text) and "<table" not in r.text
    )


@pytest.mark.parametrize(
    "name",
    [
        "EC.CSV",
        "ec.Csv",
        "REPORT.XLSX",
        "ec.XlSx",
        "../../etc/ec.csv",
        "C:\\x\\ec.csv",
        "報表 (1).csv",
        "<img src=x>.csv",
    ],
)
def test_the_file_name_only_matters_through_its_extension_and_is_never_echoed(
    logged_in_client, stocked, name
):
    is_xlsx = name.lower().endswith(".xlsx")
    data = (
        xlsx_bytes([rowof("A1", 冠亞暫存倉=3)])
        if is_xlsx
        else csv_bytes([rowof("A1", 冠亞暫存倉=3)])
    )
    r = post(logged_in_client, data, name)
    assert r.status_code == 200 and "全部一致" in r.text and "<img src=x>" not in r.text


def test_exactly_10_mib_is_accepted_and_one_byte_more_is_refused_with_the_message(
    logged_in_client, stocked
):
    """A report padded to the byte with filler rows (blank codes, a long note column; 20,000 rows is the row cap)."""
    header = [*HEADER, "備註"]

    def build(filler: int, extra: int) -> bytes:
        rows = [[*rowof("A1", "脊椎螺釘", 冠亞暫存倉=3), ""]]
        rows += [["", "", "", 0, 0, 0, 0, 0, "x" * filler] for _ in range(MAX_DATA_ROWS - 2)]
        rows += [["", "", "", 0, 0, 0, 0, 0, "x" * (filler + extra)]]
        return csv_bytes(rows, header=header, encoding="utf-8")

    filler = (MAX_UPLOAD_BYTES - len(build(0, 0))) // (MAX_DATA_ROWS - 1)
    extra = MAX_UPLOAD_BYTES - len(build(filler, 0))
    assert 0 <= extra < MAX_DATA_ROWS
    exact = build(filler, extra)
    assert len(exact) == MAX_UPLOAD_BYTES
    r = post(logged_in_client, exact)
    assert r.status_code == 200 and "全部一致" in r.text
    r = post(logged_in_client, build(filler, extra + 1))
    assert r.status_code == 400 and "檔案超過 10 MB 上限" in error_of(r.text)


def test_the_service_itself_refuses_a_file_over_10_mb_even_without_the_route(repos):
    with pytest.raises(ReportFormatError, match="10 MB"):
        reconcile_report(repos, b"x" * (MAX_UPLOAD_BYTES + 1), "r.csv")
    with pytest.raises(ReportFormatError, match="10 MB"):
        reconcile_report(repos, b"x" * (MAX_UPLOAD_BYTES + 1), "r.xlsx")


@pytest.mark.parametrize(
    "declared",
    ["99999999999", str(60 * 1024 * 1024), str(10 * 1024 * 1024 + 64 * 1024 + 1)],
)
def test_a_declared_content_length_over_the_cap_is_refused_before_reading(
    logged_in_client, declared
):
    r = logged_in_client.post(
        "/reconcile",
        files={"file": ("r.csv", csv_bytes([rowof("A1")]))},
        headers={"Content-Length": declared},
    )
    assert r.status_code == 400 and "10 MB" in r.text


def test_a_body_larger_than_it_declared_is_cut_off_while_streaming(logged_in_client):
    r = logged_in_client.post(
        "/reconcile",
        files={"file": ("r.csv", b"x" * (12 * 1024 * 1024))},
        headers={"Content-Length": "200"},
    )
    assert r.status_code == 400 and "10 MB" in r.text


def test_a_real_zip_bomb_over_50_mb_uncompressed_is_refused_fast(logged_in_client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b"0" * (60 * 1024 * 1024))
    assert len(buf.getvalue()) < MAX_UPLOAD_BYTES
    t = time.time()
    r = post(logged_in_client, buf.getvalue(), "ec.xlsx")
    assert r.status_code == 400 and "xlsx" in r.text and time.time() - t < 20


def test_a_single_member_over_10_mb_with_a_ratio_over_100_is_refused(logged_in_client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/worksheets/sheet1.xml", b"0" * (45 * 1024 * 1024))
        z.writestr("[Content_Types].xml", b"<Types/>")
    r = post(logged_in_client, buf.getvalue(), "ec.xlsx")
    assert r.status_code == 400 and "壓縮比" in r.text


def test_a_small_member_with_a_huge_row_count_is_refused_by_the_row_cap_without_reading_it_all(
    logged_in_client,
):
    """A 9 MB sheet of blank-ish rows passes the byte checks (member under 10 MB); the row cap must stop it."""
    sheet = (
        b'<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        + b"".join(
            b'<row r="%d"><c r="A%d" t="inlineStr"><is><t>x</t></is></c></row>' % (i, i)
            for i in range(1, 100_000)
        )
        + b"</sheetData></worksheet>"
    )
    assert len(sheet) < 10 * 1024 * 1024
    data = patch_zip(
        xlsx_bytes([rowof("A1")]), "xl/worksheets/sheet1.xml", lambda _: sheet
    )
    t = time.time()
    r = post(logged_in_client, data, "ec.xlsx")
    assert r.status_code == 400 and time.time() - t < 30


def test_row_and_column_limits_are_the_same_as_the_item_import(logged_in_client):
    at_cap = csv_bytes([rowof(f"I{i}") for i in range(MAX_DATA_ROWS)])
    over = csv_bytes([rowof(f"I{i}") for i in range(MAX_DATA_ROWS + 1)])
    t = time.time()
    assert post(logged_in_client, at_cap).status_code == 200
    assert time.time() - t < 60
    r = post(logged_in_client, over)
    assert r.status_code == 400 and "列" in error_of(r.text)
    assert (
        post(
            logged_in_client,
            xlsx_bytes([rowof(f"I{i}") for i in range(MAX_DATA_ROWS + 1)]),
            "ec.xlsx",
        ).status_code
        == 400
    )
    wide_ok = csv_bytes(
        [[*rowof("A1"), *[""] * (MAX_COLUMNS - len(HEADER))]],
        header=[*HEADER, *[f"c{i}" for i in range(MAX_COLUMNS - len(HEADER))]],
    )
    assert post(logged_in_client, wide_ok).status_code == 200
    wide_bad = csv_bytes(
        [rowof("A1")],
        header=[*HEADER, *[f"c{i}" for i in range(MAX_COLUMNS - len(HEADER) + 1)]],
    )
    assert post(logged_in_client, wide_bad).status_code == 400


def test_a_report_of_20000_rows_that_all_differ_in_every_warehouse_is_answered_in_reasonable_time(
    logged_in_client,
):
    rows = [
        rowof(
            f"I{i}",
            f"品項{i}",
            冠亞暫存倉=1,
            天誠寄存倉=1,
            林口長庚=1,
            台北長庚=1,
            基隆長庚=1,
        )
        for i in range(MAX_DATA_ROWS)
    ]
    t = time.time()
    r = post(logged_in_client, csv_bytes(rows))
    elapsed = time.time() - t
    assert r.status_code == 200 and f"{MAX_DATA_ROWS * 5} 筆差異" in r.text
    assert elapsed < 90, elapsed


def test_xxe_and_billion_laughs_in_an_xlsx_are_refused_and_nothing_leaks(
    logged_in_client,
):
    base = xlsx_bytes([rowof("A1", 冠亞暫存倉=3)])
    xxe = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>&e;</t></is></c></row></sheetData></worksheet>'
    r = post(
        logged_in_client,
        patch_zip(base, "xl/worksheets/sheet1.xml", lambda _: xxe),
        "ec.xlsx",
    )
    assert r.status_code == 400 and "root:" not in r.text
    lol = (
        b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        b'<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;"><!ENTITY d "&c;&c;&c;&c;&c;&c;&c;&c;&c;&c;">'
        b'<!ENTITY e "&d;&d;&d;&d;&d;&d;&d;&d;&d;&d;">]><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>&e;</t></is></c></row></sheetData></worksheet>'
    )
    t = time.time()
    r = post(
        logged_in_client,
        patch_zip(base, "xl/worksheets/sheet1.xml", lambda _: lol),
        "ec.xlsx",
    )
    assert r.status_code == 400 and time.time() - t < 10


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # no body
        {"data": {"x": "y"}},  # urlencoded
        {"json": {"file": "x"}},
        {"content": b"hello", "headers": {"Content-Type": "text/plain"}},
        {
            "content": b"--b\r\n",
            "headers": {"Content-Type": "multipart/form-data; boundary=b"},
        },
        {
            "content": b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\nabc',
            "headers": {"Content-Type": "multipart/form-data; boundary=b"},
        },
        {"content": b"junk", "headers": {"Content-Type": "multipart/form-data"}},
        {"files": {"upload": ("r.csv", b"x")}},  # wrong field name
        {
            "data": {"file": "just text, not an upload"},
            "files": {"other": ("r.csv", b"x")},
        },
    ],
)
def test_malformed_requests_are_4xx_with_the_page_and_never_a_500(
    logged_in_client, kwargs
):
    r = logged_in_client.post("/reconcile", **kwargs)
    assert r.status_code in (400, 422) and "對帳" in r.text and 'name="file"' in r.text


def test_upload_level_failures_answer_exactly_like_the_item_import(logged_in_client):
    """The refactor moved the reader out of items_routes; both pages must treat the same bad bodies the same way."""
    cases = [
        {},
        {"data": {"x": "y"}},
        {"content": b"hello", "headers": {"Content-Type": "text/plain"}},
        {"files": {"upload": ("r.csv", b"x")}},
        {"files": {"file": ("r.csv", b"x" * (11 * 1024 * 1024))}},
        {
            "files": {"file": ("r.csv", b"x")},
            "headers": {"Content-Length": "99999999999"},
        },
        {
            "files": {"file": ("r.csv", b"x" * (12 * 1024 * 1024))},
            "headers": {"Content-Length": "100"},
        },
        {"files": {"file": ("r.txt", b"x")}},
        {"files": {"file": ("r.xlsx", b"not a zip")}},
    ]
    for kwargs in cases:
        a = logged_in_client.post("/items/import", **kwargs)
        b = logged_in_client.post("/reconcile", **kwargs)
        assert (a.status_code, error_of(a.text)) == (b.status_code, error_of(b.text)), (
            kwargs
        )


# =========================================================== escaping and Traditional Chinese


HOSTILE = [
    "<script>alert(1)</script>",
    '"><img src=x onerror=alert(1)>',
    "'><svg/onload=alert(1)>",
    "</td></tr></table><h1>x</h1>",
    "{{ 7*7 }}",
    "{% for x in y %}",
    "${7*7}",
    "&amp;&lt;b&gt;",
    "javascript:alert(1)",
    "\u202e反轉",
]


def test_hostile_names_and_codes_are_inert_in_the_result_table(logged_in_client):
    rows = [
        rowof(f"<b>{i}</b>" if i % 2 else f"C{i}", p, 林口長庚=1)
        for i, p in enumerate(HOSTILE)
    ]
    r = post(logged_in_client, csv_bytes(rows))
    assert r.status_code == 200
    tags = tags_of(r.text)
    assert (
        "img" not in tags.tags
        and "svg" not in tags.tags
        and "h1" in tags.tags
        and tags.tags.count("h1") == 1
    )
    assert [t for t in tags.tags if t == "script"] == [
        "script"
    ]  # only the page's own htmx script tag
    assert not [a for a in tags.attrs if a[0].startswith("on")]
    names = {row[0]: row[1] for row in table(r.text)}
    assert names == {(f"<b>{i}</b>" if i % 2 else f"C{i}"): p for i, p in enumerate(HOSTILE)}  # text, verbatim
    assert "49" not in "".join(
        row[1] for row in table(r.text)
    )  # the template expression was never evaluated


def test_the_page_is_traditional_chinese_with_the_nav_and_report_button_and_error_pages_too(
    logged_in_client,
):
    for r in (
        logged_in_client.get("/reconcile"),
        post(logged_in_client, b"x,y\n", "e.csv"),
        post(logged_in_client, b"", "e.txt"),
    ):
        assert '<html lang="zh-Hant">' in r.text
        assert 'href="/reconcile"' in r.text and "這裡不符合實際" in r.text
        assert "<h1>對帳</h1>" in r.text
    assert re.search(
        r"[\u4e00-\u9fff]", error_of(post(logged_in_client, b"x,y\n", "e.csv").text)
    )
    assert re.search(
        r"[\u4e00-\u9fff]", error_of(logged_in_client.post("/reconcile").text)
    )


def test_every_refusal_message_is_in_chinese(logged_in_client):
    bodies = [
        (b"x,y\n", "e.csv"),
        (b"", "e.xlsx"),
        (b"a", "e.txt"),
        (csv_bytes([rowof("A1", 冠亞暫存倉="x")]), "e.csv"),
        (csv_bytes([rowof("A1\x00")]), "e.csv"),
        (csv_bytes([]), "e.csv"),
        (b"x" * (MAX_UPLOAD_BYTES + 1), "e.csv"),
        (csv_bytes([rowof("A1")], header=["品項編碼", "品項名稱"]), "e.csv"),
    ]
    for data, name in bodies:
        message = error_of(post(logged_in_client, data, name).text)
        assert message and re.search(r"[\u4e00-\u9fff]", message), (name, message)


@pytest.mark.parametrize(
    "code,name",
    [
        ("A\x001", "螺釘"),
        ("A1", "螺\x07釘"),
        ("A1\x1b2", "x"),
        ("A\u00851", "x"),
        ("A1", "x\x7fy"),
        ("A\x0b1", "x"),
    ],
)
def test_a_control_character_inside_a_code_or_name_refuses_the_whole_report(
    logged_in_client, session, stocked, code, name
):
    before = ledger_dump(session)
    r = post(
        logged_in_client,
        csv_bytes([rowof("A1", 冠亞暫存倉=3), rowof(code, name, 林口長庚=1)]),
    )
    assert (
        r.status_code == 400
        and "控制字元" in error_of(r.text)
        and "<table" not in r.text
    )
    assert ledger_dump(session) == before


def test_a_control_character_next_to_blanks_at_the_edge_of_a_name_is_trimmed_not_refused(
    repos,
):
    rows = parse_ec_report(
        csv_bytes([["A1", "\x1f螺釘\x1f", "", 0, 0, 1, 0, 0]]), "r.csv", True
    )
    assert (
        rows[0].name == "螺釘"
    )  # str.strip removes \x1c-\x1f: nothing unsafe reaches the page
    assert [d.name for d in reconcile(repos, rows)] == ["螺釘"]


# =========================================================== auth, CSRF, verbs


def test_anonymous_get_and_post_go_to_login_and_nothing_is_computed(client, stocked):
    for r in (
        client.get("/reconcile", follow_redirects=False),
        client.post(
            "/reconcile",
            files={"file": ("r.csv", csv_bytes([rowof("A1", 冠亞暫存倉=1)]))},
            follow_redirects=False,
        ),
    ):
        assert (
            r.status_code == 303
            and r.headers["location"] == "/login"
            and "A1" not in r.text
        )


def test_anonymous_follow_through_shows_the_login_form_not_the_result(client, stocked):
    r = client.post(
        "/reconcile", files={"file": ("r.csv", csv_bytes([rowof("A1", 冠亞暫存倉=1)]))}
    )
    assert "登入" in r.text and "<table" not in r.text and "脊椎螺釘" not in r.text


def test_after_logout_the_old_session_can_no_longer_reconcile(
    logged_in_client, stocked
):
    assert logged_in_client.get("/reconcile").status_code == 200
    assert logged_in_client.post("/logout", follow_redirects=False).status_code == 303
    r = post(logged_in_client, csv_bytes([rowof("A1")]))
    assert "<table" not in r.text and "脊椎螺釘" not in r.text
    assert logged_in_client.get("/reconcile", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "null",
        "http://testserver.evil.com",
        "http://testserver:8000",
        "https://testserver",
        "http://TESTSERVER.evil",
        "",
    ],
)
def test_a_cross_origin_or_originless_post_is_forbidden_and_computes_nothing(
    logged_in_client, stocked, origin
):
    headers = {"Origin": origin} if origin else {}
    client = logged_in_client
    saved = client.headers.pop("Origin")
    try:
        r = client.post(
            "/reconcile",
            files={"file": ("r.csv", csv_bytes([rowof("A1", 冠亞暫存倉=1)]))},
            headers=headers,
        )
    finally:
        client.headers["Origin"] = saved
    assert r.status_code == 403 and "A1" not in r.text


def test_the_same_origin_referer_is_accepted_when_origin_is_missing_and_a_foreign_one_is_not(
    logged_in_client, stocked
):
    client = logged_in_client
    saved = client.headers.pop("Origin")
    try:
        files = {"file": ("r.csv", csv_bytes([rowof("A1", 冠亞暫存倉=3)]))}
        ok = client.post(
            "/reconcile",
            files=files,
            headers={"Referer": "http://testserver/reconcile"},
        )
        bad = client.post(
            "/reconcile",
            files=files,
            headers={"Referer": "http://evil.example/reconcile"},
        )
    finally:
        client.headers["Origin"] = saved
    assert ok.status_code == 200 and "全部一致" in ok.text and bad.status_code == 403


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_other_verbs_on_the_page_are_405_not_500(logged_in_client, method):
    assert logged_in_client.request(method, "/reconcile").status_code == 405


def test_get_with_a_query_string_computes_nothing(logged_in_client, stocked):
    r = logged_in_client.get("/reconcile?file=x&q=A1")
    assert r.status_code == 200 and "<table" not in r.text and "全部一致" not in r.text


def test_the_nav_link_is_on_every_page_and_the_page_is_not_a_404_screen(
    logged_in_client,
):
    for path in ("/", "/items", "/reconcile"):
        assert 'href="/reconcile"' in logged_in_client.get(path).text
    r = logged_in_client.get("/reconcile")
    assert (
        r.status_code == 200
        and "找不到此頁面" not in r.text
        and "這裡不符合實際" in r.text
        and "feedback?screen=%2Freconcile" in r.text
    )


def test_every_reconcile_request_is_written_to_the_activity_log_with_its_status(
    logged_in_client, session, stocked
):
    logged_in_client.get("/reconcile")
    post(logged_in_client, csv_bytes([rowof("A1")]))
    post(logged_in_client, b"x,y\n", "e.csv")
    logged_in_client.post("/reconcile")
    rows = session.execute(
        text(
            "select method, path, status_code from activity_log where path='/reconcile' order by id"
        )
    ).all()
    assert [tuple(r) for r in rows] == [
        ("GET", "/reconcile", 200),
        ("POST", "/reconcile", 200),
        ("POST", "/reconcile", 400),
        ("POST", "/reconcile", 422),
    ]
    stored = " ".join(
        str(c) for r in session.execute(text("select * from activity_log")) for c in r
    )
    assert (
        "x,y" not in stored and "e.csv" not in stored and "A1" not in stored
    )  # no file name or content kept


# =========================================================== read-only: nothing is written


def test_no_table_changes_on_a_get_a_good_post_and_every_kind_of_bad_post(
    logged_in_client, session, stocked, scan
):
    before = ledger_dump(session)
    logged_in_client.get("/reconcile")
    post(
        logged_in_client,
        csv_bytes(
            [rowof("A1", 冠亞暫存倉=9), rowof("NEW1", "全新品項", "新規格", 林口長庚=5)]
        ),
    )
    post(
        logged_in_client,
        csv_bytes([rowof("NEW2", "x", 林口長庚=1), rowof("Q\x00", "x")]),
    )
    post(logged_in_client, b"x,y\n", "e.csv")
    post(logged_in_client, b"", "e.xlsx")
    logged_in_client.post("/reconcile")
    session.rollback()
    assert ledger_dump(session) == before
    assert (
        session.execute(
            text("select count(*) from items where code like 'NEW%'")
        ).scalar()
        == 0
    )


def test_only_activity_log_rows_are_written_by_reconcile_requests_at_the_sql_level(
    logged_in_client, session, stocked
):
    statements: list[str] = []

    def spy(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", spy)
    try:
        logged_in_client.get("/reconcile")
        post(
            logged_in_client,
            csv_bytes(
                [rowof("A1", 冠亞暫存倉=1, 林口長庚=2), rowof("NEW", "x", 天誠寄存倉=1)]
            ),
        )
        post(logged_in_client, b"bad", "e.csv")
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    writes = [
        s
        for s in statements
        if re.match(r"\s*(INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)", s, re.I)
    ]
    assert writes, "the activity log should have been written"
    assert all("activity_log" in s for s in writes), writes
    assert any(
        s.lstrip().upper().startswith("SELECT") and "movements" in s for s in statements
    )


def test_reconciling_twice_gives_the_same_answer_and_does_not_disturb_later_inventory_queries(
    repos, user, stocked
):
    rows = [ec("A1", 冠亞暫存倉=1), ec("Z", 林口長庚=1)]
    first = reconcile(repos, rows)
    assert reconcile(repos, rows) == first
    assert sum(b.qty for b in inventory.content(repos, COMPANY)) == 3


def test_reconcile_never_touches_the_master_even_for_items_that_exist_with_other_names(
    logged_in_client, session, stocked
):
    before = session.execute(
        text("select code, name, spec, registered from items order by code")
    ).all()
    post(
        logged_in_client,
        csv_bytes([rowof("A1", "完全不同的名稱", "7.0x99", 冠亞暫存倉=1)]),
    )
    session.rollback()
    assert (
        session.execute(
            text("select code, name, spec, registered from items order by code")
        ).all()
        == before
    )


def test_the_ledger_service_and_the_http_route_do_not_commit_or_add_anything_to_the_session(
    repos, session, stocked
):
    reconcile(repos, [ec("A1", 冠亞暫存倉=1), ec("NEW", "x", 林口長庚=1)])
    assert not session.new and not session.dirty and not session.deleted
    reconcile_report(repos, csv_bytes([rowof("A1", 冠亞暫存倉=1)]), "r.csv")
    assert not session.new and not session.dirty and not session.deleted


# =========================================================== layering and the repository guard


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text())


def _imported_modules(tree) -> set[str]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def test_the_reconcile_service_imports_no_sqlalchemy_or_repository_module_and_never_touches_the_session():
    path = APP / "services" / "reconcile.py"
    mods = _imported_modules(_tree(path))
    assert not [
        m
        for m in mods
        if m.startswith("sqlalchemy") or m.startswith("app.repositories.")
    ], mods
    assert "sqlalchemy" not in path.read_text() and ".session" not in path.read_text()
    assert "app.models" not in mods  # it works on repositories and dataclasses only


def test_the_reconcile_service_functions_take_repos_first_and_the_totals_query_is_the_only_data_access():
    for fn in (reconcile_service.reconcile, reconcile_service.reconcile_report):
        assert next(iter(inspect.signature(fn).parameters)) == "repos"
    src = (APP / "services" / "reconcile.py").read_text()
    accessed = set(re.findall(r"repos\.(\w+\.\w+)", src))
    assert accessed == {"movements.warehouse_item_totals"}, accessed


def test_the_reconcile_page_only_calls_the_reconcile_service():
    path = APP / "web" / "reconcile_routes.py"
    tree = _tree(path)
    mods = _imported_modules(tree)
    assert not [
        m for m in mods if m.startswith("sqlalchemy") and m != "sqlalchemy.orm"
    ], mods
    assert not [
        m for m in mods if m.startswith("app.repositories.") or m == "app.models.Item"
    ], mods
    for node in ast.walk(tree):  # no repos.<repo>.<method>() in the page layer
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            assert node.value.attr not in {
                "users",
                "warehouses",
                "movements",
                "documents",
                "items",
                "photos",
                "gtins",
            }, node.lineno
    calls = {
        n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "reconcile"
    }
    assert calls == {"reconcile_report"}


def test_the_shared_upload_reader_has_no_data_access_and_is_used_by_both_pages():
    path = APP / "web" / "report_upload.py"
    mods = _imported_modules(_tree(path))
    assert not [
        m
        for m in mods
        if m.startswith("sqlalchemy")
        or m.startswith("app.repositories")
        or m == "app.models"
    ], mods
    assert items_routes.read_report_upload is report_upload.read_report_upload
    assert reconcile_routes.read_report_upload is report_upload.read_report_upload
    assert not hasattr(items_routes, "_read_upload") and not hasattr(
        items_routes, "_limited_stream"
    )
    assert (
        report_upload.CHUNK_SIZE,
        report_upload.MULTIPART_OVERHEAD,
        report_upload.TOO_LARGE,
    ) == (64 * 1024, 64 * 1024, "檔案超過 10 MB 上限")


def test_the_movement_repository_gained_exactly_one_read_only_method():
    public = {
        n
        for n, _ in inspect.getmembers(MovementRepo, inspect.isfunction)
        if not n.startswith("_")
    }
    assert public == {
        "add_many",
        "by_document",
        "get",
        "sums",
        "trays",
        "warehouse_item_totals",
        "by_lot",  # ticket #12: lot trace queries and the append of a reversal
        "reversals_of",
        "add_reversal",
    }
    src = inspect.getsource(MovementRepo.warehouse_item_totals)
    for forbidden in (
        "update(",
        "delete(",
        "insert(",
        ".merge(",
        ".add(",
        ".add_all(",
        ".flush(",
        ".commit(",
        ".execute(update",
        "session.delete",
    ):
        assert forbidden not in src, forbidden
    assert "select(" in src and "self.session.execute(stmt)" in src
    repo_src = (APP / "repositories" / "movements.py").read_text()
    for forbidden in ("update(", "delete(", "insert(", ".merge("):
        assert forbidden not in repo_src


def test_warehouse_item_totals_only_reads_and_returns_nonzero_sums_for_the_asked_warehouses(
    repos, session, user, stocked
):
    before = ledger_dump(session)
    got = repos.movements.warehouse_item_totals([CO1])
    assert [(t.warehouse, t.item_code, t.item_name, t.qty) for t in got] == [
        (CO1, "A1", "脊椎螺釘", 3)
    ]
    assert repos.movements.warehouse_item_totals([]) == []
    assert (
        repos.movements.warehouse_item_totals(["冠亞倉"])[0].qty == -2
    )  # the query itself is generic; the service picks the 5
    assert not session.new and not session.dirty and ledger_dump(session) == before


def test_the_parser_stays_a_pure_function_and_its_new_flag_is_off_by_default():
    params = inspect.signature(parse_ec_report).parameters
    assert (
        list(params) == ["data", "filename", "require_warehouses"]
        and params["require_warehouses"].default is False
    )
    data = csv_bytes([["A1", "x"]], header=["品項編碼", "品項名稱"])
    assert (
        parse_ec_report(data, "r.csv")[0].item_code == "A1"
    )  # the item import's call shape is unchanged
    assert parse_ec_report(data, "r.csv", False)[0].qty_by_warehouse == {
        w: 0 for w in TRACKED_WAREHOUSES
    }


# =========================================================== the item import is unchanged by the refactor


def test_the_item_import_still_creates_updates_and_refuses_exactly_as_before(
    logged_in_client,
):
    data = csv_bytes(
        [["A1", "第一版", "6.0"], ["B2", "乙", ""]],
        header=["品項編碼", "品項名稱", "規格"],
    )
    r = logged_in_client.post(
        "/items/import", files={"file": ("r.csv", data, "text/csv")}
    )
    assert r.status_code == 200 and "匯入完成：新增 2、更新 0" in r.text
    data = csv_bytes([["A1", "第二版", "7.0"]], header=["品項編碼", "品項名稱", "規格"])
    assert (
        "匯入完成：新增 0、更新 1"
        in logged_in_client.post("/items/import", files={"file": ("r.csv", data)}).text
    )
    assert logged_in_client.post("/items/import").status_code == 422
    bad = logged_in_client.post("/items/import", files={"file": ("r.csv", b"a,b\n")})
    assert bad.status_code == 400 and "品項編碼" in bad.text
    assert "第二版" in logged_in_client.get("/items?q=A1").text


def test_reconciling_after_an_import_leaves_the_imported_master_alone(
    logged_in_client, session
):
    logged_in_client.post(
        "/items/import",
        files={
            "file": ("r.csv", csv_bytes([rowof("A1", "主檔名稱", "規格")]), "text/csv")
        },
    )
    before = session.execute(text("select * from items order by code")).all()
    r = post(
        logged_in_client, csv_bytes([rowof("A1", "EC 名稱", "別的規格", 林口長庚=1)])
    )
    assert table(r.text) == [
        ["A1", "EC 名稱", LINKOU, "1", "0"]
    ]  # PoC has no movements: the report's name shows
    session.rollback()
    assert session.execute(text("select * from items order by code")).all() == before


def test_the_item_import_caps_still_hold(logged_in_client):
    big = logged_in_client.post(
        "/items/import", files={"file": ("r.csv", b"x" * (MAX_UPLOAD_BYTES + 1))}
    )
    assert big.status_code == 400 and "檔案超過 10 MB 上限" in big.text
    lie = logged_in_client.post(
        "/items/import",
        files={"file": ("r.csv", b"x")},
        headers={"Content-Length": str(60 * 1024 * 1024)},
    )
    assert lie.status_code == 400 and "10 MB" in lie.text


# =========================================================== concurrency (file-backed SQLite, one session per request)


def _file_world(filedb, pieces_per_doc=6, docs=4):
    """`docs` submitted-later inbound drafts of `pieces_per_doc` pieces each, plus the report text."""
    ids = []
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        for _ in range(docs):
            doc = documents.create_inbound(repos, "冠亞倉", None, user)
            for j in range(pieces_per_doc):
                documents.add_line(
                    repos, doc, resolve_scan(repos, f"(01){GTIN_A}(10)L{j}")
                )
            ids.append(doc.id)
    return ids


ZERO_REPORT = csv_bytes([rowof("A1", 冠亞暫存倉=0)])


@pytest.mark.parametrize("attempt", range(2))
def test_uploads_racing_several_submits_always_see_whole_documents_and_a_growing_ledger(
    filedb, attempt
):
    ids = _file_world(filedb)
    clients = [filedb.client() for _ in range(len(ids) + 4)]
    barrier = threading.Barrier(len(clients), timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            if i < len(ids):
                return [
                    (
                        "submit",
                        c.post(
                            f"/inbound/{ids[i]}/submit", follow_redirects=False
                        ).status_code,
                        0,
                    )
                ]
            seen = []
            for _ in range(8):
                r = post(c, ZERO_REPORT)
                cells = table(r.text) if r.status_code == 200 else []
                seen.append(
                    ("reconcile", r.status_code, int(cells[0][4]) if cells else 0)
                )
            return seen

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert not [o for o in outcomes if isinstance(o, Exception)], outcomes
    assert [o[0][1] for o in outcomes[: len(ids)]] == [303] * len(ids)
    for o in outcomes[len(ids) :]:
        assert {code for _, code, _ in o} == {200}
        qtys = [q for _, _, q in o]
        assert all(q % 6 == 0 and 0 <= q <= 24 for q in qtys), (
            qtys
        )  # a submit is seen entirely or not at all
        assert qtys == sorted(qtys), qtys  # the ledger only grows during the test
    final = post(filedb.client(), ZERO_REPORT)
    assert table(final.text) == [["A1", "脊椎螺釘", CO1, "0", "24"]]


def test_uploads_racing_loan_submits_always_see_the_same_total_across_the_five_warehouses(
    filedb,
):
    trays = ["S1", "S2", "S3"]
    loan_ids = []
    with filedb.maker() as s:
        repos = Repositories(s)
        user = s.get(User, filedb.user_id)
        for tray in trays:
            doc = documents.create_baseline(repos, COMPANY, tray, user)
            for j in range(2):
                documents.add_line(
                    repos, doc, resolve_scan(repos, f"(01){GTIN_A}(10){tray}L{j}")
                )
            documents.submit_simple(repos, doc, user)
        for tray, hospital in zip(trays, HOSPITALS):
            loan_ids.append(loans.start_loan(repos, COMPANY, hospital, tray, user).id)
    clients = [filedb.client() for _ in range(len(loan_ids) + 3)]
    barrier = threading.Barrier(len(clients), timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            if i < len(loan_ids):
                return [
                    (
                        "loan",
                        c.post(
                            f"/loans/{loan_ids[i]}/submit", follow_redirects=False
                        ).status_code,
                        0,
                    )
                ]
            out = []
            for _ in range(10):
                r = post(c, ZERO_REPORT)
                rows = table(r.text) if r.status_code == 200 else []
                out.append(
                    (r.status_code, sum(int(x[4]) for x in rows), {x[2] for x in rows})
                )
            return out

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert not [o for o in outcomes if isinstance(o, Exception)], outcomes
    assert [o[0][1] for o in outcomes[: len(loan_ids)]] == [303] * len(loan_ids)
    for o in outcomes[len(loan_ids) :]:
        for status, total, warehouses in o:
            assert status == 200 and total == 6, (
                status,
                total,
            )  # a loan moves pieces between two of the five warehouses
            assert warehouses <= {CO1, *HOSPITALS}
    final = table(post(filedb.client(), ZERO_REPORT).text)
    assert {(r[2], r[4]) for r in final} == {(h, "2") for h in HOSPITALS}


def test_many_different_uploads_at_once_each_get_their_own_correct_table(filedb):
    ids = _file_world(filedb, pieces_per_doc=2, docs=1)
    with filedb.maker() as s:
        documents.submit_simple(
            Repositories(s),
            s.get(__import__("app.models", fromlist=["Document"]).Document, ids[0]),
            s.get(User, filedb.user_id),
        )
    clients = [filedb.client() for _ in range(10)]
    barrier = threading.Barrier(len(clients), timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            r = post(
                c,
                csv_bytes(
                    [
                        rowof("A1", 冠亞暫存倉=2, 林口長庚=i),
                        rowof(f"EC{i}", f"品項{i}", 天誠寄存倉=i + 1),
                    ]
                ),
            )
            return r.status_code, table(r.text)

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    for i, o in enumerate(outcomes):
        assert not isinstance(o, Exception), o
        status, rows = o
        want = ([["A1", "脊椎螺釘", LINKOU, str(i), "0"]] if i else []) + [
            [f"EC{i}", f"品項{i}", CO2, str(i + 1), "0"]
        ]
        assert status == 200 and rows == want, (i, rows)


def test_the_same_upload_sent_from_many_clients_at_once_gives_identical_pages(filedb):
    _file_world(filedb, pieces_per_doc=1, docs=0)
    clients = [filedb.client() for _ in range(8)]
    barrier = threading.Barrier(len(clients), timeout=30)
    report = csv_bytes([rowof("A1", 林口長庚=3), rowof("B9", "乙", 台北長庚=1)])

    def go(c):
        def job():
            barrier.wait()
            return post(c, report).text

        return job

    pages = run_in_threads([go(c) for c in clients])
    assert not [p for p in pages if isinstance(p, Exception)], pages
    assert len({tuple(map(tuple, table(p))) for p in pages}) == 1
    with filedb.maker() as s:
        assert (
            s.execute(text("select count(*) from movements")).scalar() == 0
        )  # nothing was written by any of them
