import io
import json
import unittest
from types import SimpleNamespace as M

from unittest import mock

from ingest import build
from ingest.build import merge_quarter, pick_filings


def f(acc, form, filed):
    return M(accession=acc, form=form, filing_date=filed, report_date="2025-03-31")


class AmendmentTest(unittest.TestCase):
    def test_new_holdings_amendment_adds_to_original(self):
        # Buffett 2025Q1: original in May, 4-line NEW HOLDINGS /A in August.
        orig, add = f("o", "13F-HR", "2025-05-15"), f("a", "13F-HR/A", "2025-08-14")
        base, extra = pick_filings([add, orig], {"a": "NEW HOLDINGS"})
        self.assertEqual((base.accession, [m.accession for m in extra]), ("o", ["a"]))

    def test_restatement_replaces_and_drops_earlier_additions(self):
        orig = f("o", "13F-HR", "2025-05-15")
        add = f("a", "13F-HR/A", "2025-06-01")
        rest = f("r", "13F-HR/A", "2025-07-01")
        late = f("b", "13F-HR/A", "2025-08-01")
        types = {"a": "NEW HOLDINGS", "r": "RESTATEMENT", "b": "NEW HOLDINGS"}
        base, extra = pick_filings([late, rest, add, orig], types)
        self.assertEqual((base.accession, [m.accession for m in extra]), ("r", ["b"]))

    def test_same_day_new_holdings_accepted_before_a_restatement_is_superseded(self):
        # 1607 Capital 2026Q2: NEW HOLDINGS 0001172661-26-004331 at 13:12Z, RESTATEMENT 0001172661-26-004334 at 20:30Z,
        # both Sep 2; the restatement is the filer's last word. P.A.W. 2026Q1: NEW HOLDINGS after it is still added.
        orig, nh, rest = f("o", "13F-HR", "2026-08-14"), f("n", "13F-HR/A", "2026-09-02"), f("r", "13F-HR/A", "2026-09-02")
        orig.accepted_at, nh.accepted_at, rest.accepted_at = "2026-08-14T20:14:48Z", "2026-09-02T13:12:11Z", "2026-09-02T20:30:51Z"
        base, extra = pick_filings([orig, nh, rest], {"n": "NEW HOLDINGS", "r": "RESTATEMENT"})
        self.assertEqual((base.accession, extra), ("r", []))
        nh.accepted_at = "2026-09-02T21:00:00Z"
        base, extra = pick_filings([orig, nh, rest], {"n": "NEW HOLDINGS", "r": "RESTATEMENT"})
        self.assertEqual((base.accession, [m.accession for m in extra]), ("r", ["n"]))

    def test_data_set_same_day_new_holdings_accepted_before_a_restatement_is_superseded(self):
        # Coastal Bridge 2025Q1 (data set): NEW HOLDINGS 0001725547-25-003736 accepted 13:55:21, RESTATEMENT -003737
        # 13:55:29 on 2025-08-25. Data sets carry no acceptance time; EDGAR's filing index does.
        from ingest import datasets
        fl = lambda a, filed, t: {"accession": a, "cik": "1665976", "filing_date": filed, "amendment": bool(t),
                                  "amendment_type": t}
        fs = [fl("0001085146-25-002829", "2025-05-08", ""), fl("0001725547-25-003736", "2025-08-25", "NEW HOLDINGS"),
              fl("0001725547-25-003737", "2025-08-25", "RESTATEMENT")]
        times = {"0001725547-25-003736": "2025-08-25 13:55:21", "0001725547-25-003737": "2025-08-25 13:55:29"}
        base, extra = datasets.pick(fs, lambda cik, a: times.get(a, ""))
        self.assertEqual((base["accession"], extra), ("0001725547-25-003737", []))
        times["0001725547-25-003736"] = "2025-08-25 13:56:00"  # accepted after: still added
        self.assertEqual([f["accession"] for f in datasets.pick(fs, lambda cik, a: times.get(a, ""))[1]],
                         ["0001725547-25-003736"])
        self.assertEqual(len(datasets.pick(fs, lambda cik, a: "")[1]), 1)  # times unread: the same day counts as after

    def test_new_holdings_amendment_that_refiles_the_whole_book_replaces_it(self):
        # First Eagle 2026Q2: a NEW HOLDINGS /A repeating the whole book doubled it ($59.9B + $60.8B).
        def book(acc, rows, at):
            hs = [{"issuer": c, "title": "COM", "cusip": c, "ticker": None, "value": v, "shares": n, "put_call": None,
                   "shares_type": "SH", "source_accession": acc, "first_disclosed_at": at} for c, n, v in rows]
            return {"accession": acc, "total_value": sum(h["value"] for h in hs), "holdings": hs, "line_count": len(hs)}
        orig = book("o", [("GOOG", 7_300_000, 600), ("A", 10, 300), ("B", 5, 100)], "2026-08-14T20:00:00Z")
        refile = book("r", [("GOOG", 7_300_000, 610), ("A", 10, 300), ("B", 5, 100), ("C", 1, 5)], "2026-09-01T20:00:00Z")
        small = book("s", [("D", 3, 50)], "2026-10-01T20:00:00Z")  # a genuine late disclosure stays additive
        loads = {"o": orig, "r": refile, "s": small}
        group = [f("o", "13F-HR", "2026-08-14"), f("r", "13F-HR/A", "2026-09-01"), f("s", "13F-HR/A", "2026-10-01")]
        for m in group:
            m.accepted_at = ""
        with mock.patch.object(build, "load_filing", side_effect=lambda cik, m: loads[m.accession]), \
                mock.patch.object(build, "amend_cover", return_value={"type": "NEW HOLDINGS", "no": 1,
                                                                    "confidential_treatment_expired": False}):
            q = build.load_period("1", group, {})
        by = {h["cusip"]: h for h in q["holdings"]}
        self.assertEqual((by["GOOG"]["shares"], q["total_value"]), (7_300_000, 1065))
        self.assertEqual((by["GOOG"]["first_disclosed_at"], by["C"]["source_accession"], by["D"]["source_accession"]),
                         ("2026-08-14T20:00:00Z", "r", "s"))
        roles = {t["accession"]: (t["role"], t.get("mislabeled_amendment")) for t in q["filings"]}
        self.assertEqual(roles, {"o": ("superseded", None), "r": ("base", True), "s": ("addition", None)})

    def test_data_set_books_do_not_double_count_a_refiled_amendment(self):
        from ingest import datasets
        row = lambda c, n, v: [c, "COM", c, None, n, v, "SH"]
        books = {"o": {(c, "", "SH"): row(c, n, v) for c, n, v in (("A", 10, 300), ("B", 5, 100))},
                 "r": {(c, "", "SH"): row(c, n, v) for c, n, v in (("A", 10, 300), ("B", 5, 100), ("C", 1, 5))},
                 "s": {("D", "", "SH"): row("D", 3, 50)}}
        meta = lambda a, d: {"accession": a, "cik": "1", "name": "X", "form": "13F-HR", "filing_date": d}
        b = datasets.book("2026Q2", meta("o", "2026-08-14"), [meta("r", "2026-09-01"), meta("s", "2026-10-01")],
                          books, {})
        self.assertEqual((b["total_value"], b["accession"], b["superseded"], b["amendments"]), (455, "r", ["o"], ["s"]))

    def test_data_set_book_rows_carry_unit_fields_and_their_filing(self):
        # LSV 2026Q1 filed its values in thousands: Mueller (624756102) 161,799 is $161,799,000.
        from ingest import datasets
        row = lambda c, n, v: [c, "COM", c, None, n, v, "SH"]
        o = {(c, "", "SH"): row(c, 1_000_000, 100_000 + i) for i, c in enumerate(["624756102", "B", "C", "D", "E"])}
        o[("624756102", "", "SH")] = row("624756102", 1_500_000, 161_799)
        books = {"o": o, "a": {("F", "", "SH"): row("F", 1_000, 50)}}
        meta = lambda a, d: {"accession": a, "cik": "1", "name": "X", "form": "13F-HR", "filing_date": d}
        b = datasets.book("2026Q1", meta("o", "2026-05-14"), [meta("a", "2026-06-01")], books, {})
        rows = {r[3]: dict(zip(b["columns"], r)) for r in b["rows"]}
        m = rows["624756102"]
        self.assertEqual((m["value"], m["value_as_filed"], m["value_scale"], m["value_adjusted"], m["source_accession"]),
                         (161_799_000, 161_799, 1000.0, True, "o"))
        self.assertEqual(rows["F"]["source_accession"], "a")  # the amendment that added it

    def test_lone_additive_amendment_is_not_a_book(self):
        self.assertEqual(pick_filings([f("a", "13F-HR/A", "2025-08-14")], {"a": "NEW HOLDINGS"}), (None, []))

    def test_merge_sums_overlaps_and_reweights(self):
        h = lambda c, v, pc=None: {"cusip": c, "put_call": pc, "value": v, "shares": v, "weight": 0}
        base = {"accession": "o", "line_count": 2, "holdings": [h("X", 300), h("Y", 100)]}
        add = {"accession": "a", "line_count": 2, "holdings": [h("Y", 50), h("Z", 50, "Put")]}
        q = merge_quarter(base, [add])
        self.assertEqual([(r["cusip"], r["value"]) for r in q["holdings"]], [("X", 300), ("Y", 150), ("Z", 50)])
        self.assertEqual((q["total_value"], q["position_count"], q["amendments"]), (500, 3, ["a"]))
        # One weight definition: share positions only; the put is notional, outside the denominator.
        x, y, z = q["holdings"]
        self.assertEqual((x["pct_of_book"], x["weight"], z["pct_of_book"], z["notional_pct_of_book"]),
                         (0.666667, 0.666667, None, 0.111111))
        # Z was first disclosed by the amendment; Y existed in the original and keeps it as its source.
        self.assertEqual((z.get("late_disclosure"), y.get("late_disclosure")), (True, None))


if __name__ == "__main__":
    unittest.main()


class ConsolidatedRefilingTest(unittest.TestCase):
    def test_same_total_fewer_lines_replaces(self):
        from ingest.build import is_refiled_book
        h = lambda c, v: {"cusip": c, "put_call": None, "value": v}
        book = {"total_value": 100.0, "holdings": [h(f"C{i:08d}", 100 / 53) for i in range(53)]}
        refile = {"total_value": 99.0, "holdings": [h(f"C{i:08d}", 99 / 17) for i in range(17)]}
        addition = {"total_value": 62.0, "holdings": [h(f"C{i:08d}", 62 / 17) for i in range(17)]}
        self.assertTrue(is_refiled_book(book, [], refile))
        self.assertFalse(is_refiled_book(book, [], addition))


class RowProvenanceTest(unittest.TestCase):
    def test_full_books_get_source_and_disclosure_time_per_row(self):
        # A NEW HOLDINGS amendment's row is disclosed at the amendment's acceptance, not the original's.
        import json, tempfile, time
        from pathlib import Path
        from ingest import accepted
        cols = ["ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type"]
        plain = {"ok": True, "cik": "0000000001", "accession": "0000000001-26-000001", "columns": list(cols),
                 "rows": [["AAA", "A", "COM", "000000AAA", None, 10, 100, "SH"]]}
        amended = {"ok": True, "cik": "0000000002", "accession": "0000000002-26-000001",
                   "amendments": ["0000000002-26-000009"], "columns": list(cols),
                   "rows": [["BBB", "B", "COM", "000000BBB", None, 10, 100, "SH"],
                            ["CCC", "C", "COM", "000000CCC", "Call", 1, 5, "SH"]]}
        cache = {"0000000001-26-000001": "2026-11-12T21:05:00Z", "0000000002-26-000001": "2026-08-14T20:00:00Z",
                 "0000000002-26-000009": "2026-09-30T13:00:00Z"}
        listed = {("000000BBB", ""): "0000000002-26-000001", ("000000CCC", "call"): "0000000002-26-000009"}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "fb" / "2026Q3").mkdir(parents=True)
            for b in (plain, amended):
                (Path(d) / "fb" / "2026Q3" / f"{b['cik']}.json").write_text(json.dumps(b))
            with mock.patch.object(accepted, "DATA", Path(d)), mock.patch.object(accepted, "first_listed", return_value=listed):
                self.assertEqual(accepted.fill_rows(cache, time.monotonic()), (2, 0))
            got = {cik: json.loads((Path(d) / "fb" / "2026Q3" / f"{cik}.json").read_text()) for cik in ("0000000001", "0000000002")}
        self.assertEqual(got["0000000001"]["columns"][-2:], ["source_accession", "first_disclosed_at"])
        self.assertEqual(got["0000000001"]["rows"][0][-2:], ["0000000001-26-000001", "2026-11-12T21:05:00Z"])
        self.assertEqual([r[-2:] for r in got["0000000002"]["rows"]],
                         [["0000000002-26-000001", "2026-08-14T20:00:00Z"], ["0000000002-26-000009", "2026-09-30T13:00:00Z"]])


class UnitFieldsTest(unittest.TestCase):
    def test_value_scale_and_adjusted_per_row_survive_an_amendment_merge(self):
        # A book filed in thousands (scale 1000) with one line filed in dollars (rescaled back, scale 1),
        # plus a NEW HOLDINGS amendment filed in dollars that adds to the first line.
        row = lambda c, v, filed: {"cusip": c, "put_call": None, "shares_type": "SH", "shares": 10.0, "value": v,
                                   "value_as_filed": filed}
        base = {"accession": "o", "holdings": [row("A", 5_000_000.0, 5_000.0), row("B", 2_000.0, 2_000.0)]}
        add = {"accession": "a", "holdings": [row("A", 1_000_000.0, 1_000_000.0)]}
        q = build.merge_quarter(base, [add])
        build.stamp_units([{"history": [q]}])
        got = {h["cusip"]: (h["value_as_filed"], h["value_scale"], h["value_adjusted"]) for h in q["holdings"]}
        self.assertEqual(got["B"], (2_000.0, 1.0, False))
        self.assertEqual(got["A"], (1_005_000.0, float(f"{6_000_000 / 1_005_000:.6g}"), True))
        v1 = build.v1_position(q["holdings"][1])
        self.assertEqual((v1["value_as_filed"], v1["value_scale"], v1["value_adjusted"]), (2_000.0, 1.0, False))


class NewestQuarterTest(unittest.TestCase):
    """bulk.ingest_one picks a filer's shard: the newest period, never an older one in its place when it fails to read."""

    def subs(self, *forms):
        rows = [r for r in forms]
        return {"cik": "1814465", "name": "FILER", "filings": {"recent": {
            "form": [r[0] for r in rows], "accessionNumber": [r[1] for r in rows], "filingDate": [r[2] for r in rows],
            "reportDate": [r[3] for r in rows], "primaryDocument": [""] * len(rows),
            "acceptanceDateTime": [r[2] + "T20:00:00.000Z" for r in rows]}}}

    def run_one(self, subs, load, types):
        from ingest import bulk
        with mock.patch.object(bulk, "fetch_submissions", return_value=subs), \
                mock.patch.object(bulk, "load_period", side_effect=load), \
                mock.patch.object(bulk, "amend_type", side_effect=lambda cik, m: types.get(m.accession, "")):
            return bulk.ingest_one("0001814465")

    def test_a_newest_quarter_that_fails_to_read_keeps_the_last_book(self):
        # Findell 2026Q3: its RESTATEMENT 0000921895-26-003243, read moments after acceptance on Nov 23, failed to load;
        # the shard fell back to the 2026Q2 book and was marked indexed, so hl/ lost its Q3 rows.
        from ingest import bulk
        subs = self.subs(("13F-HR/A", "0000921895-26-003243", "2026-11-23", "2026-09-30"),
                         ("13F-HR", "0000921895-26-003181", "2026-11-16", "2026-09-30"),
                         ("13F-HR", "0000921895-26-002185", "2026-08-14", "2026-06-30"))

        def load(cik, group, cache):
            if group[0].report_date == "2026-09-30":
                raise FileNotFoundError("No 13F information table in 0001814465 0000921895-26-003243")
            return {"quarter": "2026Q2", "accession": "0000921895-26-002185", "holdings": []}
        with self.assertRaises(bulk.NewestUnreadable):
            self.run_one(subs, load, {"0000921895-26-003243": "RESTATEMENT"})

    def test_a_placeholder_restatement_beside_a_notice_is_reported_by_another_manager(self):
        # AEW 2026Q3: 13F-HR (78 lines), 13F-NT on Nov 9, then a RESTATEMENT to one 000000000 $0 line on Nov 23.
        subs = self.subs(("13F-HR/A", "0001104659-26-130039", "2026-11-19", "2026-09-30"),
                         ("13F-NT", "0001104659-26-123435", "2026-11-05", "2026-09-30"),
                         ("13F-HR", "0001104659-26-123428", "2026-11-05", "2026-09-30"),
                         ("13F-HR", "0001047469-06-006815", "2006-05-15", "2006-03-31"))
        loads = []

        def load(cik, group, cache):
            loads.append(group[0].report_date)
            return None  # the restated table lists no holdings
        rec = self.run_one(subs, load, {"0001104659-26-130039": "RESTATEMENT"})
        self.assertEqual((rec["ok"], rec["status"], rec["quarter"], rec["accession"], rec["notice"]),
                         (False, "reported_by_other", "2026Q3", "0001104659-26-130039", "0001104659-26-123435"))
        self.assertEqual(loads, ["2026-09-30"])  # never the 2006 book in its place
        from ingest.bulk import slim
        self.assertEqual({k: slim(rec).get(k) for k in ("ok", "status", "notice")},  # the public f/ shard says why
                         {"ok": False, "status": "reported_by_other", "notice": "0001104659-26-123435"})
        # Without the notice it is an empty latest table, as before: the older book stands, flagged.
        subs = self.subs(*[r for r in zip(*[subs["filings"]["recent"][k] for k in ("form", "accessionNumber",
                                                                                   "filingDate", "reportDate")])
                           if r[0] != "13F-NT"])
        self.assertNotEqual(self.run_one(subs, load, {"0001104659-26-130039": "RESTATEMENT"}).get("status"),
                            "reported_by_other")


class CacheUpgradeTest(unittest.TestCase):
    def test_curated_runs_refetch_old_format_quarters_within_their_budget(self):
        # Egerton 2026Q3 cached in format 4 (no value_as_filed): a curated run refetches it instead of reusing it.
        g = [M(accession="o", form="13F-HR", filing_date="2026-11-10", report_date="2026-09-30", accepted_at="")]
        old = {"o": {"accession": "o", "format": 4, "report_date": "2026-09-30", "holdings": [], "quarter": "2026Q3"}}
        fresh = {"accession": "o", "format": build.CACHE_FORMAT, "holdings": [], "quarter": "2026Q3"}
        with mock.patch.object(build, "load_filing", return_value=fresh) as load, \
                mock.patch.object(build, "UPGRADE", [1]), mock.patch.object(build, "UPGRADE_FROM", [""]), \
                mock.patch.object(build, "merge_quarter", side_effect=lambda q, extras: q):
            build.load_period("1", g, old)
            self.assertEqual((load.call_count, build.UPGRADE[0]), (1, 0))
            build.load_period("1", g, old)  # budget spent: the cached quarter is used as before
            self.assertEqual(load.call_count, 1)


class LateAmendmentTest(unittest.TestCase):
    """bulk.reread_amended: a 13F-HR/A filed after SEC's last 13F data set window replaces (RESTATEMENT) or adds to
    (NEW HOLDINGS) the stored fb/ book, which neither the data sets nor the latest-period shard refresh re-read."""

    AFTER = "2026-08-31"  # end of the Jun-Aug 2026 data set window
    COVERS = {  # accession -> (cik, filed, period, type, tableValueTotal)
        "0001193125-26-379716": ("1535323", "2026-09-02", "06-30-2026", "RESTATEMENT", "123126284393"),  # Allianz AM
        "0000093751-26-000583": ("93751", "2026-09-22", "06-30-2026", "RESTATEMENT", "3383260349220"),  # State Street
        "0000000001-26-000009": ("1", "2026-10-01", "06-30-2026", "NEW HOLDINGS", "5000"),  # merged into the book
        "0000000002-26-000004": ("2", "2026-10-05", "06-30-2026", "NEW HOLDINGS", "700"),  # already in the book
        "0000000003-26-000002": ("3", "2026-09-10", "06-30-2025", "RESTATEMENT", "100"),  # 2025Q2 isn't stored
        "0000000004-26-000002": ("4", "2026-08-20", "06-30-2026", "RESTATEMENT", "100"),  # inside the data set
    }

    def setUp(self):
        import tempfile
        from pathlib import Path
        from ingest import bulk
        self.tmp = tempfile.TemporaryDirectory()
        fb = Path(self.tmp.name) / "fb"
        books = {  # cik -> (accession, filing_date, amendments, total, source): fb/2026Q2 as stored
            "0001535323": ("0001193125-26-352414", "2026-08-14", [], 112_182_022_465, "SEC Form 13F data set"),
            "0000093751": ("0000093751-26-000507", "2026-08-07", [], 3_371_239_854_465, "SEC Form 13F data set"),
            "0000000001": ("0000000001-26-000001", "2026-08-10", [], 9_000, "SEC Form 13F data set"),
            "0000000002": ("0000000002-26-000001", "2026-08-10", ["0000000002-26-000004"], 700, "SEC EDGAR"),
            "0000000004": ("0000000004-26-000001", "2026-08-10", [], 50, "SEC Form 13F data set"),
        }
        for cik, (acc, filed, amends, total, source) in books.items():
            p = fb / "2026Q2" / f"{cik}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"ok": True, "cik": cik, "quarter": "2026Q2", "accession": acc, "filing_date": filed,
                                     "amendments": amends, "total_value": total, "source": source}))
        (fb / "2025Q4").mkdir()
        self.fb, self.patches = fb, [mock.patch.object(bulk, "FB", fb),
                                     mock.patch.object(bulk, "LATE_AMEND", fb / ".late_amendments.json")]
        for p in self.patches:
            p.start()
        self.docs = 0

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_bulk(self, skipped=()):
        from ingest import bulk
        idx = "Form Type   Company Name   CIK   Date Filed   File Name\n---\n" + "".join(
            f"13F-HR/A    FILER {cik}    {cik}    {filed}    edgar/data/{cik}/{acc}.txt\n"
            for acc, (cik, filed, *_rest) in self.COVERS.items()) + "13F-HR      OTHER    9    2026-09-03    x.txt\n"

        def doc(cik, acc):
            self.docs += 1
            _, _, per, typ, total = self.COVERS[acc]
            return (f"<edgarSubmission><reportCalendarOrQuarter>{per}</reportCalendarOrQuarter><amendmentType>{typ}"
                    f"</amendmentType><tableValueTotal>{total}</tableValueTotal></edgarSubmission>")

        def subs(cik):
            rows = [(f"13F-HR{'/A' if a in self.COVERS else ''}", a, filed, "2026-06-30")
                    for a, filed in [(json.loads((self.fb / "2026Q2" / f"{cik}.json").read_text())["accession"],
                                      json.loads((self.fb / "2026Q2" / f"{cik}.json").read_text())["filing_date"])]
                    + [(a, c[1]) for a, c in self.COVERS.items() if c[0].zfill(10) == cik]]
            return NewestQuarterTest.subs(None, *rows) | {"name": f"FILER {cik}"}

        def load(cik, group, cache):  # the live ingest's pick: latest RESTATEMENT is the base, NEW HOLDINGS added
            types = {a: c[3] for a, c in self.COVERS.items()}
            base, extra = pick_filings(group, types)
            return {"quarter": "2026Q2", "accession": base.accession, "filing_date": base.filing_date,
                    "amendments": [m.accession for m in extra], "holdings": [],
                    "filings": [{"accession": m.accession} | ({"role": "ignored", "skipped": "base fails cover check"}
                                                              if cik in skipped and m in extra else {}) for m in group]}
        with mock.patch.object(bulk, "get", return_value=idx.encode()), \
                mock.patch.object(bulk, "fetch_primary_doc", side_effect=doc), \
                mock.patch.object(bulk, "fetch_submissions", side_effect=subs), \
                mock.patch.object(bulk, "load_period", side_effect=load):
            return bulk.reread_amended(__import__("time").monotonic(), self.AFTER)

    def book(self, cik):
        return json.loads((self.fb / "2026Q2" / f"{cik}.json").read_text())

    def test_restated_and_added_books_are_read_again_and_nothing_else(self):
        untouched = {c: (self.fb / "2026Q2" / f"{c}.json").read_text() for c in ("0000000002", "0000000004")}
        out = self.run_bulk()
        self.assertIn("3 stored books behind", out)
        self.assertIn("(2 RESTATEMENT, 1 NEW HOLDINGS)", out)
        self.assertIn("still behind 0", out)
        # Allianz 2026Q2 and State Street 2026Q2 (both data-set books): the RESTATEMENT is the book now.
        for cik, acc in (("0001535323", "0001193125-26-379716"), ("0000093751", "0000093751-26-000583")):
            b = self.book(cik)
            self.assertEqual((b["accession"], b["filing_date"] > self.AFTER, b["source"]), (acc, True, "SEC EDGAR"))
        # A NEW HOLDINGS amendment is merged into the original, which stays the base.
        self.assertEqual((self.book("0000000001")["accession"], self.book("0000000001")["amendments"]),
                         ("0000000001-26-000001", ["0000000001-26-000009"]))
        for c, text in untouched.items():  # already includes it; filed inside the data set window
            self.assertEqual((self.fb / "2026Q2" / f"{c}.json").read_text(), text)
        self.assertFalse((self.fb / "2025Q2").exists())  # an unstored quarter is never written

    def test_a_book_whose_base_fails_its_cover_check_is_kept_as_stored(self):
        # Taconic 2025Q1: the re-read skips its three dollar amendments (base fails cover check), which the stored book
        # holds; writing it would drop them. A book already known wrong stays as stored for its own fix.
        stored = (self.fb / "2026Q2" / "0000000001.json").read_text()
        out = self.run_bulk(skipped={"0000000001"})
        self.assertEqual((self.fb / "2026Q2" / "0000000001.json").read_text(), stored)
        self.assertIn("kept as stored, base fails cover check 1: 0000000001/2026Q2", out)
        self.assertIn("still behind 0", out)
        self.assertEqual(self.book("0001535323")["accession"], "0001193125-26-379716")  # the others are still read

    def test_a_second_run_reads_no_cover_again_and_finds_nothing_behind(self):
        self.run_bulk()
        read = self.docs
        out = self.run_bulk()
        self.assertEqual(self.docs, read)
        self.assertIn("0 stored books behind", out)


class AmendmentUnitsTest(unittest.TestCase):
    """build.in_base_units: a NEW HOLDINGS amendment takes its base book's unit verdict."""

    def book(self, acc, value, filed, thousands, cover):
        h = {"issuer": "X", "title": "COM", "cusip": "123456789", "ticker": None, "value": value, "value_as_filed": filed,
             "shares": 1000, "put_call": None, "shares_type": "SH"}
        return {"accession": acc, "holdings": [h], "total_value": value, "values_in_thousands": thousands,
                "cover_total": cover, "unit_fix": 1.0}

    def test_intrepid_amendment_stays_in_dollars_beside_a_dollar_book(self):
        # Intrepid 2026Q2: book in dollars ($281,850,518 cover); its one-line /A of $240,108 was read as $240.1M.
        base = self.book("0001092838-26-000003", 281_850_518, 281_850_518, False, 281_850_518)
        x = self.book("0001092838-26-000004", 240_108_000, 240_108, True, 240_108_000)
        got = build.in_base_units(x, base)
        self.assertEqual((got["holdings"][0]["value"], got["total_value"], got["cover_total"], got["values_in_thousands"]),
                         (240_108, 240_108, 240_108, False))

    def test_greenwich_amendment_is_scaled_beside_a_thousands_book(self):
        # Greenwich Wealth 2026Q2: book in $000s (cover 2,743,160); its /A line of 4,353,137 was left in dollars.
        base = self.book("0001439805-26-000004", 2_743_160_000, 2_743_160, True, 2_743_160_000)
        x = self.book("0001439805-26-000006", 4_353_137, 4_353_137, False, 4_353_137)
        got = build.in_base_units(x, base)
        self.assertEqual((got["holdings"][0]["value"], got["cover_total"], got["values_in_thousands"]),
                         (4_353_137_000, 4_353_137_000, True))

    def test_taconic_amendment_is_not_merged_into_a_base_off_its_cover(self):
        # Taconic 2025Q1: base book read as $278.9B in $000s against a $415.9M cover; its Aug 14 /A of $872,788,605
        # (11 lines, cover equal) is in dollars. Scaling it gave $1.28T; adding it unscaled gives a mixed-unit book.
        base = self.book("0001085146-25-003214", 278_868_407_418, 278_868_407, True, 415_920_636_000)
        x = self.book("0001085146-25-005222", 872_788_605, 872_788_605, False, 872_788_605)
        self.assertIsNone(build.in_base_units(x, base))
        group = [f("0001085146-25-003214", "13F-HR", "2025-05-15"), f("0001085146-25-005222", "13F-HR/A", "2025-08-14")]
        x["holdings"][0]["cusip"] = "987654321"
        for m in group:
            m.accepted_at = ""
        loads = {"0001085146-25-003214": base, "0001085146-25-005222": x}
        out = io.StringIO()
        with mock.patch.object(build, "load_filing", side_effect=lambda cik, m: loads[m.accession]), \
                mock.patch.object(build, "amend_cover", return_value={"type": "NEW HOLDINGS", "no": 1,
                                                                    "confidential_treatment_expired": False}), \
                mock.patch("sys.stdout", out):
            q = build.load_period("1390113", group, {})
        self.assertEqual(q["total_value"], 278_868_407_418)  # the base book alone, left for its own fix
        self.assertIn("skip amendment 0001085146-25-005222: base fails cover check", out.getvalue())
        roles = {t["accession"]: (t["role"], t.get("skipped")) for t in q["filings"]}
        self.assertEqual(roles["0001085146-25-005222"], ("ignored", "base fails cover check"))

    def test_exor_same_unit_amendment_is_not_merged_into_a_base_off_its_cover(self):
        # Exor 2026Q1: base 0001193125-26-220683 read as $382,073,022 against a $5,383,777,800 cover; its Nov 13 NEW
        # HOLDINGS /A ($20,013,532,063, dollars like the base) must not merge into a book already known wrong.
        base = self.book("0001193125-26-220683", 382_073_022, 382_073_022, False, 5_383_777_800)
        x = self.book("0001193125-26-459418", 20_013_532_063, 20_013_532_063, False, 20_013_532_063)
        x["holdings"][0]["cusip"] = "987654321"
        group = [f("0001193125-26-220683", "13F-HR", "2026-05-13"), f("0001193125-26-459418", "13F-HR/A", "2026-11-13")]
        for m in group:
            m.accepted_at = ""
        loads = {m.accession: b for m, b in zip(group, (base, x))}
        out = io.StringIO()
        with mock.patch.object(build, "load_filing", side_effect=lambda cik, m: loads[m.accession]), \
                mock.patch.object(build, "amend_cover", return_value={"type": "NEW HOLDINGS", "no": 1,
                                                                    "confidential_treatment_expired": False}), \
                mock.patch("sys.stdout", out):
            q = build.load_period("1589122", group, {})
        self.assertEqual(q["total_value"], 382_073_022)
        self.assertIn("skip amendment 0001193125-26-459418: base fails cover check", out.getvalue())

    def test_same_units_are_left_alone(self):
        base = self.book("b", 5_000, 5_000, False, 5_000)
        x = self.book("a", 700, 700, False, 700)
        self.assertIs(build.in_base_units(x, base), x)
