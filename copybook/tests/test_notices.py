"""13F-NT filers (lead, Dec 11): a filer whose holdings another manager reports from some quarter on (Vanguard Group
from 2026Q1, Nuveen Asset Management from 2025Q1) didn't sell. It leaves hl/'s holder counts with no exit rows, its
successors' first books are holdings only, and an ordinary exit still counts."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingest import bulk
from ingest.bulk import FB_COLUMNS

ROOT = Path(__file__).resolve().parents[1]
AAPL, MSFT = "037833100", "594918104"
PRED, SUCC, PLAIN, OLD = "0000000001", "0000000002", "0000000003", "0000000004"

# moves.main in a fresh interpreter (its per-run tables are module globals), on COPYBOOK_WEB_DIR, with no SEC access.
RUN = """
import json, sys
from ingest import edgar, moves
def no_sec(*a, **k):
    raise OSError("no SEC access in tests")
edgar.get = no_sec
moves.sec_mf_tickers = lambda: set()
moves.sec_13f_lists = lambda quarters: {}
moves.SECS.update({"037833100": {"ticker": "AAPL"}, "594918104": {"ticker": "MSFT"}})
moves.main()
from ingest import stocks
stocks.MIN_FILERS, stocks.stock_period = 1, lambda today: "2026Q3"
stocks.main()
print("STALE " + json.dumps(moves.stale_periods({}) if hasattr(moves, "stale_periods") else {}))
"""


def book(q, cik, *lines):
    """lines: (cusip, ticker, shares, value)."""
    return {"ok": True, "cik": cik, "quarter": q, "name": f"Filer {cik[-1]}", "accession": f"{cik}-{q}",
            "filing_date": "2026-01-01", "columns": list(FB_COLUMNS),
            "rows": [[t, "ISSUER " + t, "COM", c, None, s, v, "SH", f"{cik}-{q}", None, None, None, None]
                     for c, t, s, v in lines]}


def notice(q, cik, *reporters):
    return {"ok": False, "cik": cik, "quarter": q, "status": "reported_by_other", "accession": f"{cik}-nt-{q}",
            "notice": f"{cik}-nt-{q}", "reported_by": [{"cik": r, "name": f"Filer {r[-1]}"} for r in reporters],
            "source": "SEC EDGAR"}


class NoticeFilers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        (self.data / "f").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rec, shard=True, fb=True):
        """As bulk.write_shard leaves a filer: its public f/ shard and its fb/ book of that quarter."""
        q, cik = rec["quarter"], rec["cik"]
        if fb:
            (self.data / "fb" / q).mkdir(parents=True, exist_ok=True)
            (self.data / "fb" / q / f"{cik}.json").write_text(json.dumps(rec))
        if shard:
            (self.data / "f" / f"{cik}.json").write_text(json.dumps(bulk.slim(rec) if rec.get("ok") else rec))

    def run_moves(self):
        env = os.environ | {"COPYBOOK_WEB_DIR": str(self.data.parent), "SCOPE": "curated", "PYTHONPATH": str(ROOT)}
        out = subprocess.run([sys.executable, "-c", RUN], env=env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr[-3000:])
        self.log = out.stdout
        return json.loads(next(l for l in out.stdout.splitlines() if l.startswith("STALE "))[6:])

    def changes(self, q):
        p = self.data / "changes" / f"{q}.json"
        if not p.exists():
            return []
        body = json.loads(p.read_text())
        return [dict(zip(body["columns"], r)) for r in body["rows"]]

    def holders(self, issuer6):
        body = json.loads((self.data / "hlf" / f"{issuer6}.json").read_text())
        return {r[0]: dict(zip(body["columns"], r)) for r in body["rows"]}, body["counts"]

    def subs(self, *forms):
        return {"cik": PRED, "name": "FILER", "filings": {"recent": {
            "form": [r[0] for r in forms], "accessionNumber": [r[1] for r in forms], "filingDate": [r[2] for r in forms],
            "reportDate": [r[3] for r in forms], "primaryDocument": [""] * len(forms),
            "acceptanceDateTime": [r[2] + "T20:00:00.000Z" for r in forms]}}}

    def ingest(self, subs, reporters=(SUCC,), nt=None):
        def load(cik, group, cache):
            q = {"03-31": "Q1", "06-30": "Q2", "09-30": "Q3", "12-31": "Q4"}[group[0].report_date[5:]]
            q = group[0].report_date[:4] + q
            return {k: v for k, v in book(q, cik, (AAPL, "AAPL", 100, 1000)).items() if k not in ("ok", "cik", "name")} \
                | {"holdings": [{"ticker": "AAPL", "issuer": "ISSUER AAPL", "title": "COM", "cusip": AAPL,
                                 "put_call": None, "shares": 100, "value": 1000, "shares_type": "SH"}]}
        nt = nt or {"reporters": [{"cik": r, "name": f"Filer {r[-1]}"} for r in reporters], "note": ""}
        with mock.patch.object(bulk, "fetch_submissions", return_value=subs), \
                mock.patch.object(bulk, "load_period", side_effect=load), \
                mock.patch.object(bulk, "notice_reporters", return_value=nt, create=True), \
                mock.patch.object(bulk, "amend_type", return_value=""):
            return bulk.ingest_one(PRED)

    def test_a_filer_that_switches_to_13f_nt_leaves_hl_with_no_exits(self):
        # Vanguard Group: 13F-HR through 2025Q4, then 13F-NT naming its successors. bulk fetches it again (its NT is
        # newer than its last HR) and writes it reported_by_other; hl/ drops it with no exit row, alert or flow sell.
        rec = self.ingest(self.subs(("13F-NT", "nt-q2", "2026-08-14", "2026-06-30"),
                                    ("13F-HR", "hr-q1", "2026-05-15", "2026-03-31")))
        self.assertEqual((rec["ok"], rec.get("status"), rec["quarter"], rec.get("notice")),
                         (False, "reported_by_other", "2026Q2", "nt-q2"))
        self.assertEqual([r["cik"] for r in rec["reported_by"]], [SUCC])
        # bulk's catalog came from the 13F-HR index only, so Vanguard Group was never fetched again: its 13F-NT, newer
        # than its last HR, now puts it back in the run when it has a book on file. A notice-only filer never enters.
        hr = {PRED: {"cik": PRED, "filing_date": "2026-05-15"}}
        nt = {PRED: {"cik": PRED, "filing_date": "2026-08-14"}, OLD: {"cik": OLD, "filing_date": "2026-08-14"}}
        self.assertEqual(bulk.with_notices(hr, nt, lambda cik: cik == PRED), {PRED: nt[PRED]})
        self.put(book("2026Q1", PRED, (AAPL, "AAPL", 100, 1000), (MSFT, "MSFT", 10, 300)), shard=False)
        self.put(rec)
        self.put(book("2026Q1", PLAIN, (AAPL, "AAPL", 50, 500)), shard=False)
        self.put(book("2026Q2", PLAIN, (AAPL, "AAPL", 60, 660)))
        self.run_moves()
        rows, counts = self.holders("037833")
        self.assertEqual(sorted(rows), [PLAIN])
        self.assertEqual(counts["exited"], 0)
        self.assertFalse([r for q in ("2026Q1", "2026Q2") for r in self.changes(q) if r["cik"] == PRED])
        self.assertNotIn(PRED, (self.data / "recent_filings.json").read_text())
        self.assertNotIn(PRED, (self.data / "hedge_flow.json").read_text())

    def test_a_notice_naming_no_manager_keeps_the_last_book_in_hl(self):
        # Morningstar Investment Services' 2026Q3 13F-NT lists one otherManager, name "NONE", no CIK or file number.
        # Nobody else is named as reporting its holdings, so its last 13F-HR book stands (notice_pending), in hl/.
        subs = self.subs(("13F-NT", "nt-q2", "2026-08-14", "2026-06-30"), ("13F-HR", "hr-q1", "2026-05-15", "2026-03-31"))
        rec = self.ingest(subs, nt={"reporters": [{"cik": None, "name": "NONE"}], "note": ""})
        self.assertEqual((rec["ok"], rec["quarter"], rec.get("status")), (True, "2026Q1", None))
        # Named by 13F file number or by name alone (Oaktree's Brookfield Corp 028-14349; Burgundy's Bank of Montreal):
        # another manager reports the holdings.
        for r in ({"cik": None, "name": "Brookfield Corp", "file_number": "028-14349"},
                  {"cik": None, "name": "BANK OF MONTREAL /CAN/"}):
            rec2 = self.ingest(subs, nt={"reporters": [r], "note": ""})
            self.assertEqual((rec2["ok"], rec2.get("status")), (False, "reported_by_other"))
        self.put(book("2026Q1", PRED, (AAPL, "AAPL", 100, 1000)))
        self.run_moves()
        rows, _ = self.holders("037833")
        self.assertEqual((sorted(rows), rows[PRED]["period"]), ([PRED], "2026Q1"))

    def test_a_filer_back_on_13f_hr_after_a_notice_is_a_current_holder_with_no_buy(self):
        # 13F-NT for 2026Q2, then its own 13F-HR again for 2026Q3: current again, and the gap is no trade.
        rec = self.ingest(self.subs(("13F-HR", "hr-q3", "2026-11-13", "2026-09-30"),
                                    ("13F-NT", "nt-q2", "2026-08-14", "2026-06-30"),
                                    ("13F-HR", "hr-q1", "2026-05-15", "2026-03-31")))
        self.assertEqual((rec["ok"], rec["quarter"], rec.get("status")), (True, "2026Q3", None))
        self.put(book("2026Q1", PRED, (AAPL, "AAPL", 100, 1000)), shard=False)
        self.put(notice("2026Q2", PRED, SUCC), shard=False)
        self.put(book("2026Q3", PRED, (AAPL, "AAPL", 100, 1100)))
        self.run_moves()
        rows, counts = self.holders("037833")
        self.assertEqual((rows[PRED]["period"], rows[PRED]["change"]), ("2026Q3", None))
        self.assertEqual((counts["holders"], counts["new"]), (1, 0))
        self.assertFalse(self.changes("2026Q3"))

    def test_a_successors_first_quarter_is_holdings_only(self):
        # Regression guard: Vanguard Capital Management's first book (2026Q1) is no buy, and the predecessor's last
        # book no sale. The successor is linked for display only (reported_by), never as a change baseline.
        self.put(book("2026Q1", PRED, (AAPL, "AAPL", 100, 1000)), shard=False)
        self.put(notice("2026Q2", PRED, SUCC))
        self.put(book("2026Q2", SUCC, (AAPL, "AAPL", 100, 1100)))
        self.run_moves()
        rows, counts = self.holders("037833")
        self.assertEqual(sorted(rows), [SUCC])
        self.assertEqual((counts["new"], counts["exited"]), (0, 0))
        self.assertFalse(self.changes("2026Q2"))

    def test_an_ordinary_exit_still_counts(self):
        # Regression guard: the notice handling must not swallow real sales. PLAIN sells all its MSFT in 2026Q2.
        self.put(book("2026Q1", PLAIN, (AAPL, "AAPL", 50, 500), (MSFT, "MSFT", 10, 300)), shard=False)
        self.put(book("2026Q2", PLAIN, (AAPL, "AAPL", 50, 550)))
        self.run_moves()
        exits = [(r["cik"], r["cusip"], r["value_delta"]) for r in self.changes("2026Q2") if r["change"] == "exited"]
        self.assertEqual(exits, [(PLAIN, MSFT, -300)])

    def test_reported_by_other_books_are_out_of_hl_and_the_stale_report(self):
        # PRED has only its old 2026Q1 book and a 2026Q3 notice in fb/ (no f/ shard yet): not a holder on that book.
        # OLD filed nothing since 2026Q1: still a holder, and the stale-period report lists it.
        self.put(book("2026Q1", PRED, (AAPL, "AAPL", 100, 9000)), shard=False)
        self.put(notice("2026Q3", PRED, SUCC), shard=False)
        self.put(book("2026Q1", OLD, (AAPL, "AAPL", 10, 100)))
        self.put(book("2026Q3", PLAIN, (AAPL, "AAPL", 50, 650)))
        stale = self.run_moves()
        rows, counts = self.holders("037833")
        self.assertEqual(sorted(rows), sorted([OLD, PLAIN]))
        self.assertEqual(counts["holders"], 2)
        self.assertEqual((stale["season"], stale["filers"]), ("2026Q3", 1))
        self.assertEqual([(x["cik"], x["period"]) for x in stale["top"]], [(OLD, "2026Q1")])
        self.assertIn("moves: stale periods (report only): 1 filers", self.log)
        # every stale filer gets its own log line, not only the top 10 by value
        self.assertIn(f"moves: stale period: {OLD} Filer 4 2026Q1 1 rows $100", self.log)

    def test_every_code_the_holder_index_names_has_an_hl_file(self):
        # G3121H (Dec 15): two share classes and no ticker, so moves kept no hl/G3121H.json, yet hl/index.json still
        # listed it in `classes`; the bucket's old copy could not be deleted while the index named it.
        a = book("2026Q3", PLAIN, (AAPL, "AAPL", 50, 650))
        a["rows"] += [[None, "ISSUER G3121H", t, c, None, s, v, "SH", a["accession"], None, None, None, None]
                      for t, c, s, v in (("CL A ORD", "G3121H103", 10, 100), ("CL B ORD", "G3121H111", 20, 200))]
        self.put(a)
        self.put(book("2026Q3", OLD, (AAPL, "AAPL", 10, 130)))
        self.run_moves()
        idx = json.loads((self.data / "hl" / "index.json").read_text())
        named = set(idx["tickers"].values()) | set(idx["funds"]) | set(idx["classes"])
        self.assertIn("037833", named)
        self.assertEqual(sorted(c for c in named if not (self.data / "hl" / f"{c}.json").exists()), [])

    def test_a_curated_page_showing_another_managers_book_counts_it_once(self):
        # bill-ackman (Pershing Square Capital Management) is reported_by_other for 2026Q3: its page shows Pershing
        # Square Inc.'s book. hl/ counted that book under both CIKs (17 issuers, the MSFT trim twice in Flow). Once now,
        # under the curated CIK, with its label; the page itself is untouched.
        C, R, R2, X = "0001336528", "0002026053", "0000000005", "0000000006"
        q2, q3 = (MSFT, "MSFT", 6206730, 2315234425), (MSFT, "MSFT", 4064779, 2084825149)
        self.put(book("2026Q2", C, q2), shard=False)
        self.put(book("2026Q2", R, q2), shard=False)
        self.put(book("2026Q3", R, q3))
        line = {"ticker": "MSFT", "issuer": "MICROSOFT CORP", "title": "COM", "cusip": MSFT, "put_call": None,
                "shares_type": "SH", "shares": 4064779, "value": 2084825149, "prev_shares": 6206730,
                "prev_value": 2315234425, "change": "trimmed", "share_change": -2141951, "value_delta": -1098606668,
                "value_delta_basis": "trade", "weight": 1.0}
        page = {"cik": C, "slug": "bill-ackman", "name": "Pershing Square Capital Management", "quarter": "2026Q3",
                "status": "reported_by_other", "reported_by": {"cik": R, "name": "PERSHING SQUARE INC."},
                "accession": f"{R}-2026Q3", "filing_date": "2026-11-16", "holdings": [line], "exited": []}
        (self.data / "bill-ackman.json").write_text(json.dumps(page))
        (self.data / "bill-ackman-history.json").write_text(json.dumps({"slug": "bill-ackman", "cik": C, "history": [
            {"quarter": "2026Q3", "status": "notice", "reported_by": {"cik": R, "name": "PERSHING SQUARE INC."}},
            {"quarter": "2026Q2", "status": "filed", "reported_by": None}]}))
        (self.data / "index.json").write_text(json.dumps({"managers": [
            {"cik": C, "slug": "bill-ackman", "name": page["name"], "manager": "Bill Ackman"}]}))
        # A non-curated filer reported by another manager changes nothing for that manager.
        self.put(book("2026Q2", R2, (AAPL, "AAPL", 10, 100)), shard=False)
        self.put(book("2026Q3", R2, (AAPL, "AAPL", 20, 260)))
        self.put(notice("2026Q3", X, R2))
        (self.data / "filer_types.json").write_text(json.dumps({"filers": {
            c: {"type": "hedge_fund"} for c in (C, R, R2, X)}}))
        self.run_moves()
        rows, counts = self.holders("594918")
        self.assertEqual(sorted(rows), [C])
        self.assertEqual((rows[C]["curated"], rows[C]["change"], counts["holders"], counts["trimmed"]),
                         (True, "trimmed", 1, 1))
        msft = [r for r in self.changes("2026Q3") if r["cusip"] == MSFT]
        self.assertEqual([(r["cik"], r["change"]) for r in msft], [(C, "trimmed")])
        flow = json.loads((self.data / "hedge_flow.json").read_text())
        m = flow["periods"][0]["stocks"]["MSFT"]
        self.assertEqual((m["sellers"], m["holders"], m["sold_usd"]), (1, 1, -1098606668))
        held = json.loads((self.data / "s" / "594918.json").read_text())["holders"]
        self.assertEqual([(h[0], h[8]) for h in held if h[4]], [(C, "trimmed")])
        self.assertEqual(json.loads((self.data / "bill-ackman.json").read_text()), page)
        self.assertEqual((sorted(self.holders("037833")[0]), self.holders("037833")[1]["added"]), ([R2], 1))

    def test_a_curated_page_keeping_its_own_book_never_dedupes_a_named_manager(self):
        # howard-marks (Oaktree Capital Management): its 2026Q3 13F-NT names Brookfield Corp 028-14349, Russell and
        # Hartree, by name and file number. The page keeps its own 2026Q2 book, now reported_by_other with every named
        # manager listed, and never Brookfield's book. Brookfield's hl/ rows stay whole even if the page carries a
        # reported_by with its CIK: the Pershing dedupe only fires when the page shows the reporting CIK's book.
        from ingest import build
        named = [{"name": "Brookfield Corp", "file_number": "028-14349", "cik": None},
                 {"name": "Russell Investments Group, Ltd.", "file_number": "028-17598", "cik": None}]
        st = build.manager_status([{"quarter": "2026Q2", "report_date": "2026-06-30"}],
                                  [{"quarter": "2026Q3", "report_date": "2026-09-30", "reason": "notice",
                                    "reported_by": None, "reported_by_managers": named}], "2026-12-13")
        self.assertEqual((st["status"], st["reported_by_managers"], "reported_by" in st),
                         ("reported_by_other", named, False))
        self.assertIn("Brookfield Corp (028-14349)", st["status_note"])
        C, R = "0000949509", "0001001085"
        self.put(book("2026Q1", C, (AAPL, "AAPL", 100, 1000)), shard=False)
        self.put(book("2026Q2", C, (AAPL, "AAPL", 100, 1100)))
        self.put(book("2026Q1", R, (AAPL, "AAPL", 500, 5000)), shard=False)
        self.put(book("2026Q2", R, (AAPL, "AAPL", 600, 6600)))
        page = {"cik": C, "slug": "howard-marks", "name": "Oaktree Capital Management", "quarter": "2026Q2",
                "status": "reported_by_other", "reported_by": {"cik": R, "name": "Brookfield Corp"},
                "reported_by_managers": named, "accession": f"{C}-2026Q2", "holdings": [], "exited": []}
        (self.data / "howard-marks.json").write_text(json.dumps(page))
        (self.data / "howard-marks-history.json").write_text(json.dumps({"slug": "howard-marks", "cik": C, "history": [
            {"quarter": "2026Q2", "status": "filed", "reported_by": None}]}))
        (self.data / "index.json").write_text(json.dumps({"managers": [
            {"cik": C, "slug": "howard-marks", "name": page["name"], "manager": "Howard Marks"}]}))
        self.run_moves()
        rows, _ = self.holders("037833")
        self.assertEqual((rows[R]["period"], rows[R]["shares"]), ("2026Q2", 600))
        self.assertNotIn("counted once, under curated", self.log)



if __name__ == "__main__":
    unittest.main()
