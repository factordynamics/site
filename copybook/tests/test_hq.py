"""Past-quarter holder index (moves.write_quarters, hq/{quarter}/): each quarter from its own books, gated."""

import json
import tempfile
import unittest
from pathlib import Path

from ingest import moves
from ingest.bulk import FB_COLUMNS

AAPL, MSFT, NVDA, TSLA = "037833100", "594918104", "67066G104", "88160R101"


def fb(data: Path, q: str, cik: str, *lines):
    """lines: (cusip, ticker, shares, value[, title])."""
    rows = [[x[1], "ISSUER " + x[1], (x[4:] or ("COM",))[0], x[0], None, x[2], x[3], "SH", f"{cik}-{q}", None, None, None, None]
            for x in lines]
    (data / "fb" / q).mkdir(parents=True, exist_ok=True)
    (data / "fb" / q / f"{cik}.json").write_text(json.dumps({
        "ok": True, "name": f"Filer {cik[-1]}", "accession": f"{cik}-{q}", "filing_date": "2026-01-01",
        "columns": list(FB_COLUMNS), "rows": rows}))


class PastQuarters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.saved = (moves.DATA, moves.HQ, moves.HQ_MIN_BOOKS, moves.prior_books)
        moves.DATA, moves.HQ, moves.HQ_MIN_BOOKS = self.data, self.data / "hq", 1
        moves.prior_books = lambda q: {}
        moves.MF_TICKERS.update({"VFIAX"})  # never read from SEC here
        A, B, C = "0000000001", "0000000002", "0000000003"
        # 2026Q1: A 100 AAPL; B 40 AAPL and 10 MSFT.
        fb(self.data, "2026Q1", A, (AAPL, "AAPL", 100, 1000))
        fb(self.data, "2026Q1", B, (AAPL, "AAPL", 40, 400), (MSFT, "MSFT", 10, 300), (NVDA, "NVDA", 3, 60))
        # 2026Q2: A adds 50 AAPL at $12; B sells all AAPL, keeps MSFT; C (first book) buys 5 MSFT.
        fb(self.data, "2026Q2", A, (AAPL, "AAPL", 150, 1800), (TSLA, "TSLA", 2, 800))
        fb(self.data, "2026Q2", B, (MSFT, "MSFT", 10, 330))
        fb(self.data, "2026Q2", C, (MSFT, "MSFT", 5, 165))
        for q in ("2026Q1", "2026Q2"):
            (self.data / "fb" / q / ".complete").write_text('{"format": "4"}\n')
        # 2025Q4: a few books, no .complete (SEC's late window not read): never built.
        fb(self.data, "2025Q4", A, (AAPL, "AAPL", 90, 900))
        # 2026Q3, the newest (hl/'s quarter): A trims to 120.
        fb(self.data, "2026Q3", A, (AAPL, "AAPL", 120, 1560))
        # D's 2026Q3 book is only a public f/ shard (no fb/ book yet): hl/ reads it, so the parity build must too.
        (self.data / "f").mkdir()
        (self.data / "f" / "0000000004.json").write_text(json.dumps({
            "ok": True, "quarter": "2026Q3", "name": "Filer 4", "accession": "4-q3", "columns": list(FB_COLUMNS),
            "rows": [["AAPL", "ISSUER AAPL", "COM", AAPL, None, 7, 91, "SH", "4-q3", None, None, None, None]]}))

    def tearDown(self):
        moves.DATA, moves.HQ, moves.HQ_MIN_BOOKS, moves.prior_books = self.saved
        self.tmp.cleanup()

    def hl_now(self):
        """hlf/ as the run's hl/ build left it: the newest quarter, from the same books and D's f/ shard. A sold all its
        TSLA in 2026Q3 and nobody else holds it, so hl/ (current holders) has no TSLA file."""
        assert moves.quarter_holders("2026Q3", {}, {}, {}, self.data / "hlf", {}) > 0
        (self.data / "hlf" / "88160R.json").unlink()
        assert any(r[0] == "0000000004" for r in json.loads((self.data / "hlf" / "037833.json").read_text())["rows"])

    def rows(self, q, cusip):
        body = json.loads((self.data / "hq" / q / f"{cusip[:6]}.json").read_text())
        cols = body["columns"]
        return body, {r[0][-1]: {c: r[cols.index(c)] for c in ("period", "change", "shares", "prev_shares", "value_delta")}
                      for r in body["rows"]}

    def test_each_past_quarter_is_built_from_its_own_books(self):
        self.hl_now()
        got = moves.write_quarters({}, {}, {}, "2026Q3")
        self.assertEqual(sorted(got), ["2026Q1", "2026Q2"])  # complete ones only, never the newest: hl/ serves it
        body, rows = self.rows("2026Q2", AAPL)
        # A: +50 shares at Q2's $12 = +600 (not the 800 value change); B's 40 shares are gone: -400 at Q1's value.
        self.assertEqual(rows["1"], {"period": "2026Q2", "change": "added", "shares": 150, "prev_shares": 100,
                                     "value_delta": 600})
        self.assertEqual(rows["2"]["change"], "exited")
        self.assertEqual(rows["2"]["value_delta"], -400)
        self.assertNotIn("3", rows)  # C never held AAPL
        self.assertEqual((body["counts"]["holders"], body["counts"]["added"], body["counts"]["exited"]), (1, 1, 1))
        self.assertEqual(body["counts"]["net"], 200)
        self.assertEqual(body["counts"]["net_quarter"], "2026Q2")
        _, ms = self.rows("2026Q2", MSFT)
        # C's first book: no prior on file, as in hl/ (counted no_prior, never "new").
        self.assertEqual((ms["2"]["change"], ms["3"]["change"]), ("unchanged", None))
        # 2025Q4 is never built (not complete), but its books are still 2026Q1's prior quarter.
        _, q1 = self.rows("2026Q1", AAPL)
        self.assertEqual((q1["1"]["change"], q1["1"]["prev_shares"], q1["1"]["shares"]), ("added", 90, 100))
        self.assertFalse((self.data / "hq" / "2025Q4").exists())
        # B left NVDA in 2026Q2 and nobody holds it: the quarter still has the file, with the exit.
        body, nv = self.rows("2026Q2", NVDA)
        self.assertEqual((body["counts"]["holders"], body["counts"]["exited"], nv["2"]["change"], nv["2"]["value_delta"]),
                         (0, 1, "exited", -60))
        idx = json.loads((self.data / "hq" / "2026Q2" / "index.json").read_text())
        self.assertEqual((idx["funds"], idx["classes"]), ({}, {}))
        self.assertEqual((idx["tickers"], idx["complete"]), ({"AAPL": "037833", "MSFT": "594918", "NVDA": "67066G", "TSLA": "88160R"}, True))
        self.assertFalse((self.data / "hq" / "_check").exists())

    def test_a_quarter_lists_its_own_funds_and_share_classes(self):
        # Only in 2026Q1: two VanEck ETFs under one code (since gone from every book) and Berkshire's two classes.
        fb(self.data, "2026Q1", "0000000005", ("92189F676", "SMH", 10, 3000, "SEMICONDUCTR ETF"),
           ("92189F106", "GDX", 20, 1000, "GOLD MINERS ETF"), ("084670108", "BRK.A", 1, 700000, "CL A"),
           ("084670702", "BRK.B", 100, 50000, "CL B NEW"))
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        q1 = json.loads((self.data / "hq" / "2026Q1" / "index.json").read_text())
        q2 = json.loads((self.data / "hq" / "2026Q2" / "index.json").read_text())
        self.assertEqual(q1["funds"], {"92189F": [{"cusip": "92189F106", "ticker": "GDX"},
                                                  {"cusip": "92189F676", "ticker": "SMH"}]})
        self.assertEqual(q1["classes"], {"084670": [{"cusip": "084670108", "ticker": "BRK.A"},
                                                    {"cusip": "084670702", "ticker": "BRK.B"}]})
        self.assertEqual((q2["funds"], q2["classes"]), ({}, {}))  # the next quarter has neither: its own lists

    def test_a_reseeded_prior_quarter_changes_the_next_quarters_sig(self):
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        sig = lambda q: json.loads((self.data / "hq" / q / "index.json").read_text())["sig"]
        before = (sig("2026Q1"), sig("2026Q2"))
        (self.data / "fb" / "2025Q4" / ".complete").write_text('{"format": "4", "sets": 2}\n')  # 2025Q4 re-seeded
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        self.assertNotEqual(sig("2026Q1"), before[0])  # its prior's books changed: re-sent
        self.assertEqual(sig("2026Q2"), before[1])

    def test_a_book_restated_after_its_quarter_completed_changes_the_sig(self):
        # Nov 30: the late-amendment re-read replaced 106 fb/ books without touching .complete; hq/ wasn't re-sent.
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        sig = lambda q: json.loads((self.data / "hq" / q / "index.json").read_text())["sig"]
        before = (sig("2026Q1"), sig("2026Q2"))
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        self.assertEqual((sig("2026Q1"), sig("2026Q2")), before)  # nothing changed: nothing re-sent
        p = next((self.data / "fb" / "2026Q1").glob("*.json"))
        b = json.loads(p.read_text())
        p.write_text(json.dumps(b | {"accession": "0000000009-26-000099", "total_value": (b.get("total_value") or 0) + 1}))
        self.hl_now()
        moves.write_quarters({}, {}, {}, "2026Q3")
        self.assertNotEqual(sig("2026Q1"), before[0])  # its own book was restated
        self.assertNotEqual(sig("2026Q2"), before[1])  # its prior quarter's book was restated

    def test_nothing_is_written_when_the_newest_quarter_differs_from_hl(self):
        self.hl_now()
        path = self.data / "hlf" / "037833.json"
        body = json.loads(path.read_text())
        body["rows"][0][body["columns"].index("value_delta")] += 1
        path.write_text(json.dumps(body))
        self.assertEqual(moves.write_quarters({}, {}, {}, "2026Q3"), {})
        self.assertFalse(any((self.data / "hq").glob("*Q?")))

    def test_an_issuer_hl_lacks_must_have_no_holders(self):
        self.hl_now()
        (self.data / "hlf" / "037833.json").unlink()  # AAPL still has holders: hl/ lacking it is a real miss
        self.assertEqual(moves.write_quarters({}, {}, {}, "2026Q3"), {})

    def test_a_filer_reported_by_another_manager_is_no_holder_and_no_exit(self):
        # AEW 2026Q3: restated to a placeholder beside a 13F-NT; bulk writes its shard and fb/ book as reported_by_other.
        # C held 5 MSFT in 2026Q2; neither hl/'s build nor hq/'s may show C as a holder or as 5 shares sold.
        aew = {"ok": False, "cik": "0000000003", "status": "reported_by_other", "quarter": "2026Q3",
               "accession": "0001104659-26-130039", "source": "SEC EDGAR"}
        (self.data / "fb" / "2026Q3" / "0000000003.json").write_text(json.dumps(aew))
        (self.data / "f" / "0000000003.json").write_text(json.dumps(aew))
        fb(self.data, "2026Q3", "0000000002", (MSFT, "MSFT", 10, 340))
        self.assertGreater(moves.quarter_holders("2026Q3", {}, {}, {}, self.data / "q3", {}), 0)
        body = json.loads((self.data / "q3" / "594918.json").read_text())
        self.assertEqual([r[0] for r in body["rows"]], ["0000000002"])
        self.assertEqual(body["counts"].get("exited", 0), 0)

    def test_curated_funds_are_left_out_of_the_parity_check(self):
        self.hl_now()
        path = self.data / "hlf" / "037833.json"
        body = json.loads(path.read_text())
        body["rows"][0][body["columns"].index("value_delta")] += 1  # A's own page (with page holds) may differ
        path.write_text(json.dumps(body))
        got = moves.write_quarters({}, {"0000000001": {"slug": "a"}}, {}, "2026Q3")
        self.assertEqual(sorted(got), ["2026Q1", "2026Q2"])


if __name__ == "__main__":
    unittest.main()


class BuildsSig(unittest.TestCase):
    """meta/builds.json stores.hq lists each quarter's sig once every one of its keys is in R2 as built: readers gate on
    the sig, because a partial resend keeps built_at (the oldest key's stamp)."""

    def test_sig_published_only_when_every_key_matches(self):
        from unittest import mock
        from ingest import upload_history as up
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "h").mkdir()
            for q, sig in (("2026Q1", "newsig"), ("2025Q4", "newsig4")):
                (data / "hq" / q).mkdir(parents=True)
                (data / "hq" / q / "index.json").write_text(json.dumps({"sig": sig, "issuers": 2}))
            sources = {f"hq/{q}/{k}.json": data / "x" for q in ("2026Q1", "2025Q4") for k in ("037833", "594918")}
            digests = {k: "d" for k in sources}
            stamps = {"hq/2026Q1/037833.json": "2026-11-25T02:07:13Z", "hq/2026Q1/594918.json": "2026-12-01T06:22:59Z",
                      "hq/2025Q4/037833.json": "2026-11-28T23:07:54Z", "hq/2025Q4/594918.json": "2026-11-28T23:07:54Z"}
            manifest = {**digests, "hq/2025Q4/594918.json": "stale", "_at": stamps,
                        "_hq": {"2025Q4": {"sig": "oldsig4", "built_at": "2026-11-28T23:07:54Z", "issuers": 2}}}
            sent = []
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
            def fake(req, timeout=0):
                sent.append(json.loads(req.data))
                return Resp()
            with mock.patch.object(up, "HIST", data / "h"), mock.patch.object(up, "MANIFEST", data / "m.json"), \
                    mock.patch.object(up, "BUILD", {"build_id": "gh-1", "data_built_at": "2026-12-01T06:22:59Z"}), \
                    mock.patch.object(up, "API", "http://api.test", create=True), \
                    mock.patch.object(up, "urlopen", fake), mock.patch.dict("os.environ", {"SCOPE": "full"}):
                up.publish_builds(sources, digests, manifest, mock.Mock(get=lambda: "t"))
            hq = sent[0]["stores"]["hq"]["quarters"]
            # every 2026Q1 key matches: its new sig, built_at still the oldest stamp
            self.assertEqual(hq["2026Q1"], {"built_at": "2026-11-25T02:07:13Z", "issuers": 2, "sig": "newsig"})
            # one 2025Q4 key not in R2 as built: the last verified sig stays, never the unverified new one
            self.assertEqual(hq["2025Q4"]["sig"], "oldsig4")


class SingleLineInDollarBook(unittest.TestCase):
    """A past quarter's book in dollars as filed keeps a line priced ~1/1000 of its peers held at its filed value,
    never x1000 (hq/2026Q1, Dec 1: Diamant COST 6,726,899 shares, $6,726,899 filed, served $6.73B). REJECTED has
    no entry for it: only the newest quarter's f/ shards fill that."""
    COST, CAT, LLY, KO = "22160K105", "149123101", "532457108", "191216100"

    def setUp(self):
        self.saved = dict(moves.CONS), set(moves.REJECTED)
        moves.CONS.clear(); moves.REJECTED.clear()
        moves.CONS.update({("2026Q1", self.COST): 990.0, ("2026Q1", self.CAT): 470.0, ("2026Q1", self.LLY): 780.0,
                           ("2026Q1", self.KO): 70.0})

    def tearDown(self):
        moves.CONS.clear(); moves.CONS.update(self.saved[0])
        moves.REJECTED.clear(); moves.REJECTED.update(self.saved[1])

    def rec(self, lines, scale):
        """lines: (cusip, shares, value as filed); scale: how the book was read (1000 for a $000s filer)."""
        rows = [["", "", "COM", c, None, s, v * scale, "SH", "x", None, v, scale, False] for c, s, v in lines]
        return {"ok": True, "cik": "0001731124", "quarter": "2026Q1", "filing_date": "2026-05-12",
                "columns": list(FB_COLUMNS), "rows": rows}

    def test_dollar_book_holds_the_line_at_its_filed_value(self):
        b = moves.book(self.rec([(self.COST, 6_726_899, 6_726_899), (self.CAT, 1_000, 470_000),
                                 (self.LLY, 2_000, 1_560_000), (self.KO, 10_000, 700_000)], 1))
        cost = next(h for h in b["holdings"] if h["cusip"] == self.COST)
        self.assertEqual(cost["value"], 6_726_899)  # was 6,726,899,000
        self.assertTrue(cost["price_outlier"])
        self.assertEqual(cost["value_rescale"], "rejected")
        self.assertEqual(sum(1 for h in b["holdings"] if h.get("price_outlier")), 1)

    def test_undecided_book_holds_the_line(self):
        # Diamant 2026Q1: most lines filed with shares = value ($1 a share), so its prices decide neither dollars nor
        # $000s; a line at 1/1000 of the peers is held at its filed value, not x1000.
        b = moves.book(self.rec([(self.COST, 6_726_899, 6_726_899), (self.CAT, 3_140_603, 3_140_603),
                                 (self.LLY, 1_070_612, 1_070_612), (self.KO, 10_000, 700_000)], 1))
        for h in b["holdings"]:
            self.assertLessEqual(h["value"], 6_726_899, h["cusip"])
        self.assertEqual(sum(1 for h in b["holdings"] if h.get("value_rescale") == "rejected"), 3)

    def test_thousands_filer_line_still_rescaled(self):
        # A $000s filer (lines as filed at 1/1000 of the peers, read x1000) is not in dollars: its one line read
        # 1/1000 too low (filed in dollars x1/1000) still lands on the peers' price x1000, as before.
        rec = self.rec([(self.CAT, 1_000, 470), (self.LLY, 2_000, 1_560), (self.KO, 10_000, 700)], 1000)
        rec["rows"].append(["", "", "COM", self.COST, None, 1_000, 990, "SH", "x", None, 0.99, 1000, False])
        b = moves.book(rec)
        cost = next(h for h in b["holdings"] if h["cusip"] == self.COST)
        self.assertEqual(cost["value"], 990_000)
        self.assertFalse(cost.get("value_rescale"))


class LineDividedAtIngest(unittest.TestCase):
    """A line ingest divided by 1000 (over $20k a share as filed) is held unless it then prices at its peers'."""
    ESLT, KO, PEP, RECORD = "M3760D101", "191216100", "713448108", "RECORD000"

    def setUp(self):
        self.saved = dict(moves.CONS), set(moves.REJECTED)
        moves.CONS.clear(); moves.REJECTED.clear()
        moves.CONS.update({("2026Q1", self.ESLT): 450.0, ("2026Q1", self.KO): 70.0, ("2026Q1", self.PEP): 150.0})

    def tearDown(self):
        moves.CONS.clear(); moves.CONS.update(self.saved[0])
        moves.REJECTED.clear(); moves.REJECTED.update(self.saved[1])

    def book(self, extra):
        rows = [["", "", "COM", c, None, s, v, "SH", "x", None, v, 1.0, False]
                for c, s, v in ((self.KO, 10_000, 700_000), (self.PEP, 1_000, 150_000))]
        rows += [["", "", "COM", c, None, s, v, "SH", "x", None, vf, v / vf, True] for c, s, v, vf in extra]
        return moves.book({"ok": True, "cik": "0000927971", "quarter": "2026Q1", "filing_date": "2026-05-14",
                           "columns": list(FB_COLUMNS), "rows": rows})

    def line(self, b, cusip):
        return next(h for h in b["holdings"] if h["cusip"] == cusip)

    def test_divided_line_off_the_peers_is_held(self):
        # BMO 2026Q1 ESLT: 23,302 shares, $1,048,635,486 filed ($45,000 a share), stored /1000 = $1.05M.
        b = self.book([(self.ESLT, 23_302, 1_048_635.486, 1_048_635_486)])
        h = self.line(b, self.ESLT)
        self.assertTrue(h["price_outlier"])
        self.assertEqual(moves.build.unreliable_side(h, "2026Q1"), "value")  # hq/ serves it at value 0
        self.assertEqual(moves.build.unreliable_side(h | {"suspect_units": True}, "2026Q1"), "value")

    def test_unlisted_divided_line_is_held(self):
        b = self.book([(self.RECORD, 1, 2_666.0, 2_666_000)])  # First Merchants: no peer price
        self.assertEqual(moves.build.unreliable_side(self.line(b, self.RECORD), "2026Q1"), "value")

    def test_divided_line_at_the_peers_stands(self):
        # filed x1000 by the filer: 1,000 shares at $450,000; /1000 lands on the peers' $450
        b = self.book([(self.ESLT, 1_000, 450_000.0, 450_000_000)])
        self.assertFalse(self.line(b, self.ESLT).get("value_rescale"))
        self.assertEqual(sum(1 for h in b["holdings"] if h.get("price_outlier")), 0)
