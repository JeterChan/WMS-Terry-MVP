import pytest

from app.services import loans
from app.services.catalog import EcRow, parse_ec_report
from app.services.errors import ReportFormatError
from app.services.reconcile import Diff, reconcile

from test_svc_loans import COMPANY, put_in_tray, stock_loose  # noqa: F401

HOSPITAL = "林口長庚"


def ec(code, name="脊椎螺釘", **qty):
    return EcRow(code, name, "", qty)


def test_only_the_differences_are_reported(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1", "L2"])  # PoC: 冠亞暫存倉 A1 = 2
    rows = [ec("A1", 冠亞暫存倉=2, 林口長庚=1)]
    assert reconcile(repos, rows) == [Diff("A1", "脊椎螺釘", HOSPITAL, 1, 0)]


def test_an_item_only_the_poc_knows_is_listed_with_ec_zero(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1", "L1", "L2"])
    assert reconcile(repos, []) == [Diff("A1", "脊椎螺釘", COMPANY, 0, 3)]
    assert reconcile(repos, [ec("B9", 冠亞暫存倉=0)]) == [Diff("A1", "脊椎螺釘", COMPANY, 0, 3)]


def test_an_item_only_ec_knows_is_listed_with_ec_name_and_poc_zero(repos):
    assert reconcile(repos, [ec("Z9", "只有 EC 的品項", 天誠寄存倉=4)]) == [
        Diff("Z9", "只有 EC 的品項", "天誠寄存倉", 4, 0)
    ]


def test_the_poc_quantity_adds_up_every_lot_and_every_tray_in_the_warehouse(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1", "L2"])  # loose in 冠亞暫存倉
    put_in_tray(repos, user, scan, ["L3", "L3"], tray_no="S1")  # in tray S1
    put_in_tray(repos, user, scan, ["L4"], tray_no="S2")  # in tray S2
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=5)]) == []
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=4)]) == [Diff("A1", "脊椎螺釘", COMPANY, 4, 5)]


def test_a_loaned_tray_counts_at_the_hospital_and_no_longer_at_the_company(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1", "L1"])
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.submit_loan(repos, loan, user)
    assert reconcile(repos, [ec("A1", 林口長庚=2)]) == []
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=2)]) == [
        Diff("A1", "脊椎螺釘", COMPANY, 2, 0),
        Diff("A1", "脊椎螺釘", HOSPITAL, 0, 2),
    ]


def test_the_supplier_warehouses_and_the_virtual_locations_are_not_compared(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1"])  # leaves 冠亞倉 at -1 and puts 1 in 冠亞暫存倉
    assert reconcile(repos, [ec("A1", 冠亞暫存倉=1, 冠亞倉=50, 天誠倉=7, 已使用=3)]) == []


def test_a_negative_poc_balance_is_a_difference_like_any_other(repos, user, bound_item, scan):
    put_in_tray(repos, user, scan, ["L1"])
    loan = loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)
    loans.submit_loan(repos, loan, user)
    # the clerk later sends the same piece out again from the company warehouse (no stock there)
    loan2 = loans.start_loan(repos, COMPANY, "台北長庚", "S9", user)
    loans.add_loan_scan(repos, loan2, scan("L1"))
    loans.submit_loan(repos, loan2, user)
    assert Diff("A1", "脊椎螺釘", COMPANY, 0, -1) in reconcile(repos, [])


def test_a_repeated_item_row_in_the_report_adds_up(repos):
    rows = [ec("A1", 林口長庚=2), ec("A1", 林口長庚=3)]
    assert reconcile(repos, rows) == [Diff("A1", "脊椎螺釘", HOSPITAL, 5, 0)]


def test_results_are_ordered_by_item_then_by_the_tracked_warehouse_order(repos):
    rows = [ec("B", 基隆長庚=1, 冠亞暫存倉=1), ec("A", 台北長庚=1, 天誠寄存倉=1)]
    assert [(d.item_code, d.warehouse) for d in reconcile(repos, rows)] == [
        ("A", "天誠寄存倉"),
        ("A", "台北長庚"),
        ("B", "冠亞暫存倉"),
        ("B", "基隆長庚"),
    ]


def test_the_master_name_is_used_when_the_report_row_has_none(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1"])
    assert reconcile(repos, [ec("A1", "", 冠亞暫存倉=0)]) == [Diff("A1", "脊椎螺釘", COMPANY, 0, 1)]


def test_reconcile_writes_nothing(repos, user, bound_item, scan):
    stock_loose(repos, user, scan, ["L1"])
    before = {t: repos.export.rows(t) for t in ("movements", "documents", "document_lines", "items")}
    reconcile(repos, [ec("A1", 冠亞暫存倉=9), ec("NEW", "新品項", 林口長庚=1)])
    repos.rollback()
    assert {t: repos.export.rows(t) for t in before} == before
    assert repos.items.get("NEW") is None


HEADER = "品項編碼,品項名稱,規格,冠亞暫存倉,天誠寄存倉,林口長庚,台北長庚,基隆長庚"


def test_a_report_for_reconciling_must_have_a_column_for_every_tracked_warehouse():
    data = (HEADER + "\nA1,螺釘,,1,2,3,4,5\n").encode()
    assert parse_ec_report(data, "r.csv", require_warehouses=True)[0].qty_by_warehouse["基隆長庚"] == 5
    short = data.replace("台北長庚,".encode(), b"")
    with pytest.raises(ReportFormatError, match="台北長庚"):
        parse_ec_report(short.replace(b",4,5", b",5"), "r.csv", require_warehouses=True)
    parse_ec_report(short, "r.csv")  # the item import does not care about warehouse columns


@pytest.mark.parametrize("code,name", [("A\x001", "螺釘"), ("A1", "螺\x07釘"), ("A1\x1b", "x"), ("A\u00851", "x")])
def test_control_characters_in_a_report_row_are_refused(repos, code, name):
    with pytest.raises(ReportFormatError, match="控制字元"):
        reconcile(repos, [ec(code, name, 林口長庚=1)])


def test_reconcile_report_reads_the_upload_and_counts_the_item_rows(repos, user, bound_item, scan):
    from app.services.reconcile import reconcile_report

    stock_loose(repos, user, scan, ["L1", "L2"])
    data = (HEADER + "\nA1,脊椎螺釘,,2,0,1,0,0\nB2,另一品項,,0,0,0,0,0\n").encode()
    result = reconcile_report(repos, data, "ec.csv")
    assert result.compared == 2
    assert result.diffs == [Diff("A1", "脊椎螺釘", HOSPITAL, 1, 0)]


def test_a_report_without_any_item_row_is_refused_rather_than_read_as_all_zero(repos):
    from app.services.reconcile import reconcile_report

    with pytest.raises(ReportFormatError, match="沒有任何品項"):
        reconcile_report(repos, (HEADER + "\n,,,,,,,\n").encode(), "ec.csv")
