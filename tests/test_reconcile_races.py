"""Uploads for reconciliation racing a submit (file-backed SQLite, one session per request).

Reconciling only reads: whatever the timing, every upload is answered 200 and sees the submit
entirely or not at all, never half of it; nothing answers 500.
"""

import re
import threading

import pytest

from app.models import User
from app.repositories import Repositories
from app.services import documents
from app.services.catalog import resolve_scan

from test_document_races import COMPANY, filedb, label, run_in_threads  # noqa: F401  (filedb is a fixture)

REPORT = "品項編碼,品項名稱,冠亞暫存倉,天誠寄存倉,林口長庚,台北長庚,基隆長庚\nA1,脊椎螺釘,0,0,0,0,0\n".encode()
PIECES = 6


@pytest.mark.parametrize("attempt", range(3))
def test_reconciling_during_a_submit_sees_all_of_it_or_none_of_it(filedb, attempt):
    with filedb.maker() as s:
        repos = Repositories(s)
        doc = documents.create_inbound(repos, "冠亞倉", None, s.get(User, filedb.user_id))
        for j in range(PIECES):
            documents.add_line(repos, doc, resolve_scan(repos, label(f"L{j}")))
        doc_id = doc.id
    clients = [filedb.client() for _ in range(5)]
    barrier = threading.Barrier(len(clients), timeout=30)

    def go(c, i):
        def job():
            barrier.wait()
            if i == 0:
                return [("submit", c.post(f"/inbound/{doc_id}/submit", follow_redirects=False).status_code, "")]
            out = []
            for _ in range(6):
                r = c.post("/reconcile", files={"file": ("ec.csv", REPORT)})
                out.append(("reconcile", r.status_code, r.text))
            return out

        return job

    outcomes = run_in_threads([go(c, i) for i, c in enumerate(clients)])
    assert not [o for o in outcomes if isinstance(o, Exception)], outcomes
    flat = [item for o in outcomes for item in o]
    assert [code for kind, code, _ in flat if kind == "submit"] == [303]
    assert {code for kind, code, _ in flat if kind == "reconcile"} == {200}
    for kind, _, text in flat:
        if kind != "reconcile":
            continue
        cells = re.findall(r"<td>([^<]*)</td>", text)
        assert cells in ([], ["A1", "脊椎螺釘", COMPANY, "0", str(PIECES)]), cells
