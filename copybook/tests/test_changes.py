import json
import unittest

from ingest import build
from ingest.build import baseline, with_changes
from ingest.enrich import quarter_csv


def row(cusip, shares, value, put_call=None):
    return {"issuer": cusip, "title": "COM", "cusip": cusip, "ticker": None,
            "value": value, "shares": shares, "put_call": put_call, "weight": 0}


class ChangesTest(unittest.TestCase):
    def test_quarter_over_quarter(self):
        latest = {"holdings": [row("A", 10, 100), row("B", 5, 50), row("C", 7, 70),
                               row("D", 3, 30), row("A", 1, 9, "Put")]}
        prev = {"holdings": [row("A", 8, 90), row("B", 9, 80), row("C", 7, 60),
                             row("E", 4, 40), row("A", 2, 5, "Call")]}
        got = [(r["cusip"], r["put_call"], r["change"], r["prev_shares"], r["value"])
               for r in with_changes(latest, prev)]
        self.assertEqual(got, [
            ("A", None, "added", 8, 100),
            ("B", None, "trimmed", 9, 50),
            ("C", None, "unchanged", 7, 70),  # value moved, shares did not
            ("D", None, "new", 0, 30),
            ("A", "Put", "new", 0, 9),
            ("E", None, "exited", 4, 0),
            ("A", "Call", "exited", 2, 0),
        ])

    def test_trade_size_uses_this_filings_price_not_the_value_change(self):
        latest = {"holdings": [row("A", 10, 100), row("B", 5, 50), row("C", 7, 70), row("D", 3, 30)],
                  "total_value": 250}
        prev = {"holdings": [row("A", 8, 90), row("B", 9, 80), row("C", 7, 60), row("E", 4, 40)],
                "total_value": 270}
        got = {r["cusip"]: (r["value_delta"], r["delta_pct_of_book"]) for r in with_changes(latest, prev)}
        # A: +2 sh at $10 = +20 (not 100-90); B: -4 sh at $10 = -40 (not 50-80); C: price only = 0.
        self.assertEqual(got, {"A": (20, 0.08), "B": (-40, -0.16), "C": (0, 0.0), "D": (30, 0.12),
                               "E": (-40, -0.16)})

    def test_split_confirmation_reads_the_first_cover_after_the_quarter(self):
        # APH 2:1 in Q3 2026: the Q2 10-Q cover (Jul 28) is still pre-split; the Q3 cover (Oct 27) shows it.
        from unittest import mock
        from ingest import splits
        series = [("2026-04-28", 1230234445.0), ("2026-07-28", 1232983457.0), ("2026-10-27", 2469261188.0)]
        with mock.patch.object(splits, "_shares_outstanding", return_value=series):
            self.assertAlmostEqual(splits.xbrl_ratio("820313", "2026Q2", "2026Q3"), 2.007, places=3)

    def test_split_adjusts_the_prior_quarter_before_comparing(self):
        # CRWD-style 4:1 split: 100 -> 400 shares is unchanged, 100 -> 500 is +100, not +400.
        build.SPLITS.clear()
        build.SPLITS.update({"S": {"2026Q3": 4}})
        try:
            latest = {"quarter": "2026Q3", "holdings": [row("S", 400, 400), row("S", 20, 20, "CALL")]}
            prev = {"quarter": "2026Q2", "holdings": [row("S", 100, 380), row("S", 5, 19, "CALL")]}
            got = {(r["put_call"], r["change"], r["prev_shares"], r["share_change"], r["value_delta"])
                   for r in with_changes(latest, prev)}
            self.assertEqual(got, {(None, "unchanged", 400, 0, 0), ("CALL", "unchanged", 20, 0, 0)})
            latest["holdings"][0] = row("S", 500, 500)
            r = with_changes(latest, prev)[0]
            self.assertEqual((r["change"], r["share_change"], r["value_delta"], r["prev_shares_as_filed"],
                              r["split"]["ratio"]), ("added", 100, 100, 100, 4))
        finally:
            build.SPLITS.clear()

    def test_prior_quarter_is_taken_as_known_when_this_quarter_was_filed(self):
        # Berkshire 2025Q1: LEN disclosed by an amendment accepted after the Q2 original.
        late = row("L", 10, 10) | {"first_disclosed_at": "2025-08-14T20:10:02Z", "late_disclosure": True}
        q1 = {"quarter": "2025Q1", "holdings": [row("A", 5, 5) | {"first_disclosed_at": "2025-05-15T20:06:43Z"}, late]}
        q2 = {"quarter": "2025Q2", "accepted_at": "2025-08-14T20:05:04Z",
              "holdings": [row("A", 5, 5), row("L", 10, 10)]}
        got = {r["cusip"]: r["change"] for r in with_changes(q2, q1)}
        self.assertEqual(got, {"A": "unchanged", "L": "new"})  # not public yet when Q2 was filed
        q0 = {"quarter": "2024Q4", "holdings": [row("A", 5, 5)]}
        got = {r["cusip"]: (r["change"], r["value_delta"]) for r in with_changes(q1, q0)}
        self.assertEqual(got, {"A": ("unchanged", 0), "L": ("disclosed_later", 0)})  # not "new" in Q1

    def test_principal_amount_notes_are_never_shares(self):
        note = lambda amt, v: row("N", 0, v) | {"shares_type": "PRN", "principal_amount": amt}
        r = with_changes({"holdings": [note(2000, 210)]}, {"holdings": [note(1000, 100)]})[0]
        self.assertEqual((r["change"], r["share_change"], r["prev_shares"], r["prev_principal_amount"],
                          r["value_delta"]), ("added", None, 0, 1000, 105))

    def test_quarters_two_filers_both_filed_are_one_combined_book(self):
        # Ackman: Pershing Square Capital (a) and Pershing Square Inc. (p) both filed 2026Q1 (18M + 9M HHH);
        # from 2026Q2 Pershing Square Inc. reports the fund (27M). Neither page may show a 9M buy.
        q = lambda qq, d, st, n, **kw: {"quarter": qq, "report_date": d, "status": st, "holdings": [row("H", n, n)],
                                         "total_value": n, **kw}
        own_a = q("2026Q1", "2026-03-31", "filed", 18)
        own_p = q("2026Q1", "2026-03-31", "filed", 9, cik="p", name="P")
        fund = {"slug": "a", "cik": "a", "ok": True, "history": [
            q("2026Q2", "2026-06-30", "notice", 27), build.combine_books(own_a, own_p) | {"total_value": 27}]}
        reporter = {"slug": "p", "cik": "p", "ok": True, "history": [
            q("2026Q2", "2026-06-30", "filed", 27), own_p]}
        build.OWN_BOOKS[("a", "2026-03-31")] = own_a
        try:
            build.share_reporter_books({"managers": [fund, reporter]})
            for m in (fund, reporter):
                r = with_changes(m["history"][0], baseline(m, 0))[0]
                self.assertEqual((m["slug"], r["change"], r["prev_shares"], r["value_delta"]),
                                 (m["slug"], "unchanged", 27, 0))
            self.assertEqual(reporter["history"][1]["combined_with"]["cik"], "a")
        finally:
            build.OWN_BOOKS.clear()

    def test_no_baseline_from_another_filers_book_or_across_a_gap(self):
        # MFG filed its own 2026Q2 after 13F-NTs whose 2026Q1 book was Mizuho Bank's 13F-HR; FMR skipped 2025Q2.
        q = lambda qq, st="filed", **kw: {"quarter": qq, "status": st, "holdings": [row("H", 1, 1)], "total_value": 1, **kw}
        bank = {"cik": "0001512734", "name": "Mizuho Bank"}
        mfg = {"cik": "0001335730", "history": [q("2026Q2"), q("2026Q1", "notice", reported_by=bank)]}
        self.assertIsNone(baseline(mfg, 0))
        succession = {"cik": "0001335730", "history": [q("2026Q2", "notice", reported_by=bank),
                                                        q("2026Q1", "notice", reported_by=bank)]}
        self.assertEqual(baseline(succession, 0)["quarter"], "2026Q1")
        gap = {"cik": "0000315066", "history": [q("2025Q3"), q("2025Q1")]}
        self.assertIsNone(baseline(gap, 0))
        self.assertEqual(baseline({"cik": "1", "history": [q("2026Q1"), q("2025Q4")]}, 0)["quarter"], "2025Q4")

    def test_prior_disclosed_only_after_this_filing_is_no_prior(self):
        # Norges Bank 2025Q2 (accepted 2025-08-13) against 2025Q1, disclosed by amendment on 2026-05-11.
        r = row("H", 1, 1)
        late = {"quarter": "2025Q1", "status": "filed", "total_value": 1, "holdings": [r | {"first_disclosed_at": "2026-05-11"}]}
        cur = {"quarter": "2025Q2", "status": "filed", "total_value": 1, "accepted_at": "2025-08-13", "holdings": [r]}
        self.assertIsNone(baseline({"cik": "1", "history": [cur, late]}, 0))
        on_time = late | {"holdings": [r | {"first_disclosed_at": "2025-05-13"}]}
        self.assertEqual(baseline({"cik": "1", "history": [cur, on_time]}, 0)["quarter"], "2025Q1")

    def test_no_prior_filing_is_unknown_not_new(self):
        self.assertEqual({r["change"] for r in with_changes({"holdings": [row("A", 1, 1)]}, None)}, {None})


class QuarterCsvTest(unittest.TestCase):
    def test_csv_contract_for_copy_api(self):
        q = {"manager": "M", "slug": "m", "cik": "1", "quarter": "2026Q2", "report_date": "2026-06-30",
             "filing_date": "2026-08-14", "accession": "a",
             "holdings": [{"ticker": None, "issuer": 'A, "B"', "cusip": "c", "title": "COM",
                           "put_call": None, "shares": 10.0, "value": 2500.0, "weight": 0.5, "pct_of_book": 0.5,
                           "change": "added", "prev_shares": 4, "share_change": 6, "value_delta": 1500,
                           "delta_pct_of_book": 0.3, "shares_type": "SH", "split": {"ratio": 2},
                           "prev_shares_as_filed": 2, "source_accession": "a",
                           "first_disclosed_at": "2026-08-14T20:05:04Z", "discretion": "SOLE",
                           "other_managers": ["1", "2"], "vote_sole": 10, "vote_shared": 0, "vote_none": 0}],
             "exited": [{"ticker": "X", "issuer": "X", "cusip": "x", "title": "NOTE", "put_call": None,
                         "shares": 0, "value": 0, "weight": 0.0, "change": "exited", "prev_shares": 0,
                         "share_change": None, "value_delta": -90, "delta_pct_of_book": -0.018,
                         "shares_type": "PRN"}]}
        lines = quarter_csv(q).split("\r\n")
        self.assertEqual(lines[0].split(",")[:20], [
            "manager", "slug", "cik", "quarter", "report_date", "filing_date", "accession", "ticker", "issuer",
            "cusip", "title", "put_call", "shares", "value_usd", "weight",
            "change", "prev_shares", "share_change", "value_delta_usd", "delta_pct_of_book"])
        self.assertEqual(
            lines[1],
            'M,m,1,2026Q2,2026-06-30,2026-08-14,a,,"A, ""B""",c,COM,,10,2500,0.5,added,4,6,1500,0.3,'
            "0.5,SH,,2,2,a,2026-08-14T20:05:04Z,,SOLE,1 2,10,0,0",
        )
        # A note's share change is blank, never a share count.
        self.assertEqual(lines[2].split(",")[15:22], ["exited", "0", "", "-90", "-0.018", "", "PRN"])
        self.assertEqual(lines[3], "")


class ColdWarmTest(unittest.TestCase):
    def test_a_book_read_back_from_h_builds_the_page_a_fetched_book_did(self):
        """gene's first run had no h/ cache (Dec 4): its pages lacked long_value and the counted totals, carried
        `refiled`, and its h/ index previews had no change fields. A warm run must write what a cold run writes."""
        import copy
        import tempfile
        from pathlib import Path
        saved = build.DATA, build.HIST
        with tempfile.TemporaryDirectory() as tmp:
            build.DATA, build.HIST = Path(tmp), Path(tmp) / "h"
            try:
                def quarter(q, rd, acc, rows, **kw):
                    q = {"quarter": q, "report_date": rd, "accession": acc, "filing_key": acc, "format": build.CACHE_FORMAT,
                         "filing_date": rd, "total_value": sum(r["value"] for r in rows), "holdings": rows, "unit_fix": 1.0, **kw}
                    build.apply_weights(q)  # as load_filing returns it
                    return q
                trail = [{"accession": "B1", "form": "13F-HR", "filing_date": "2026-11-14", "role": "base"},
                         {"accession": "B2", "form": "13F-HR/A", "filing_date": "2026-11-20", "role": "addition"}]
                refiled = [{"accession": "B2", "replaces": ["B1"], "replaced_total": 300, "total": 330}]
                q2 = quarter("2026Q3", "2026-09-30", "B2", [row("A", 12, 120), row("C", 5, 200), row("A", 1, 10, "Call")],
                             refiled=refiled, filings=build.mark_refiled(copy.deepcopy(trail), refiled))
                q1 = quarter("2026Q2", "2026-06-30", "A1", [row("A", 10, 100), row("B", 3, 30)],
                             filings=[{"accession": "A1", "form": "13F-HR", "filing_date": "2026-08-14", "role": "base"}])
                def manager(hist):
                    return {"cik": "0000000001", "slug": "f", "manager": "F", "name": "F", "ok": True,
                            **{k: v for k, v in hist[0].items() if k != "holdings"}, "holdings": hist[0]["holdings"],
                            "history": [{k: q[k] for k in q if k != "holdings"} | {"holdings": q["holdings"]} for q in hist],
                            "history_quarters": [q["quarter"] for q in hist], "skipped_quarters": []}

                def built(m):
                    top = build.settle(m)[:8]  # index.json's preview rows
                    page = build.manager_json(m)
                    build.write_history(m)
                    return page | {"top": top}, json.loads((build.HIST / "f" / "index.json").read_text())

                cold_page, cold_index = built(manager([copy.deepcopy(q2) | {"status": "filed"}, copy.deepcopy(q1) | {"status": "filed"}]))
                # The fund's copy of a reporter's book shares its filing key and adds notice fields (Pershing, Dec 4).
                (build.HIST / "g").mkdir()
                (build.HIST / "g" / "2026Q2.json").write_text(json.dumps(
                    quarter("2026Q2", "2026-06-30", "A1", [row("A", 10, 100), row("B", 3, 30)], status="notice",
                            notice_accession="N1", reported_by={"cik": "0000000001", "name": "F"}, filings=q1["filings"])))
                (build.HIST / "f" / "2026Q2.json").unlink()  # the fund's copy is the one read back
                cache = build.cached_quarters()
                warm = [build.fix_cached(cache[k]) for k in ("B2", "A1")]
                warm[0]["filings"] = build.mark_refiled(copy.deepcopy(trail), build.refiled_from(warm[0]["filings"]))
                warm_page, warm_index = built(manager([q | {"status": "filed"} for q in warm]))

                self.maxDiff = None
                self.assertEqual(warm_page, cold_page)
                self.assertEqual(warm_index, cold_index)
                self.assertNotIn("refiled", cold_page)
                self.assertNotIn("reported_by", warm_page)
                self.assertEqual((cold_page["long_value"], cold_page["mislabeled_amendment"], cold_page["total_value_counted"]),
                                 (320, True, 330))
                self.assertEqual([f["role"] for f in warm_page["filings"]], ["superseded", "base"])
                # A quarter whose prior was confidential says so in both history indexes, cold or warm (Norges Bank).
                from unittest import mock
                note = {"prev_quarter_status": "confidential_omitted", "prev_quarter_accession": "C1",
                        "prev_quarter_note": "Prior 13F (C1) reported 1,507 entries, all confidential"}
                with mock.patch.object(build, "prior_note", lambda m, i: note if i == 0 else {}):
                    build.write_history(manager([q | {"status": "filed"} for q in warm]))
                for path in (build.HIST / "f" / "index.json", build.DATA / "f-history.json"):
                    first = json.loads(path.read_text())["history"][0]
                    self.assertEqual({k: first.get(k) for k in note}, note)
                top = cold_index["history"][0]["top_holdings"][0]
                self.assertEqual((top["cusip"], top["change"], top["prev_shares"]), ("A", "added", 10))
            finally:
                build.DATA, build.HIST = saved


class EnrichNamesTest(unittest.TestCase):
    def test_a_cusip_off_securities_json_is_named_from_its_issuer(self):
        """Discover 254709108 left SEC's ticker list after Capital One took it over: its rows keep a name (lead, Dec 4),
        from the issuer as filed, and every row carries the three label keys, as a warm row did."""
        from ingest.enrich import walk
        secs = {"14040H105": {"ticker": "COF", "name": "Capital One Financial", "sector": "Financials"}}
        book = {"holdings": [row("254709108", 10, 1000) | {"issuer": "DISCOVER FINL SVCS"},
                             row("14040H105", 5, 900) | {"issuer": "CAPITAL ONE FINL CORP"}],
                "columns": ["cusip", "issuer", "value"], "rows": [["254709108", "DISCOVER FINL SVCS", 1000]]}
        walk(book, secs, {})
        disc, cof = book["holdings"]
        self.assertEqual((disc["ticker"], disc["display_name"], disc["sector"]), (None, "Discover Financial Services", "Unclassified"))
        self.assertEqual((cof["ticker"], cof["display_name"]), ("COF", "Capital One Financial"))
        self.assertEqual(book["rows"][0][3:], [None, "Discover Financial Services", "Unclassified"])


class PriorNoteTest(unittest.TestCase):
    def test_a_prior_disclosed_later_by_amendment_keeps_its_placeholder_note(self):
        """Norges Bank 2025Q4 (filed 2026-02-10): its prior 2025Q3 13F-HR 0001374170-25-000104 was all confidential;
        the book came by amendment 0001374170-26-000088 on 2026-11-12. 2025Q4 has no prior to compare, and says why."""
        from unittest import mock
        late = "2026-11-12T20:00:00Z"
        q4 = {"quarter": "2025Q4", "accepted_at": "2026-02-10T12:00:00Z", "holdings": [row("A", 1, 10)]}
        q3 = {"quarter": "2025Q3", "accession": "AMD", "holdings": [row("A", 1, 9) | {"first_disclosed_at": late}],
              "filings": [{"accession": "PH", "form": "13F-HR", "role": "base"},
                          {"accession": "AMD", "form": "13F-HR/A", "role": "addition"}]}
        m = {"cik": "1", "history": [q4, q3], "skipped_quarters": []}
        cover = {"entry_total": 1516, "value_total": 870_100_000_000, "confidential_omitted": True}
        with mock.patch.object(build, "_AMEND", {"PH": cover}):
            self.assertIsNone(build.baseline(m, 0))
            self.assertEqual((build.prior_note(m, 0)["prev_quarter_status"], build.prior_note(m, 0)["prev_quarter_accession"]),
                             ("confidential_omitted", "PH"))
            self.assertEqual(build.with_prior_note([{"change": None}], build.prior_note(m, 0))[0]["prev_reason"],
                             "prior_confidential")
            q3["holdings"][0]["first_disclosed_at"] = "2025-11-13T12:00:00Z"  # public in time: a real prior, no note
            self.assertEqual(build.prior_note(m, 0), {})


class PageHoldsTest(unittest.TestCase):
    def test_curated_page_takes_hl_holds(self):
        import tempfile
        from pathlib import Path
        saved = build.DATA, build.HIST
        with tempfile.TemporaryDirectory() as tmp:
            build.DATA, build.HIST = Path(tmp), Path(tmp) / "h"
            try:
                rows = [{**row("BAD", 900, 600), "prev_shares": 100, "prev_value": 100, "change": "added",
                         "share_change": 800, "value_delta": 500, "weight": 0.6, "pct_of_book": 0.6},
                        {**row("OK", 40, 400), "prev_shares": 50, "prev_value": 500, "change": "trimmed",
                         "share_change": -10, "value_delta": -100, "weight": 0.4, "pct_of_book": 0.4},
                        {**row("OK", 1, 50, "Put"), "change": "new", "value_delta": 50}]
                page = {"slug": "f", "quarter": "2026Q3", "prev_quarter": "2026Q2", "holdings": rows, "accession": "A1",
                        "format": build.CACHE_FORMAT, "report_date": "2026-09-30",
                        "total_value_counted": 1050, "equity_value_counted": 1000}
                (build.DATA / "f.json").write_text(json.dumps(page))
                (build.HIST / "f").mkdir(parents=True)
                (build.HIST / "f" / "2026Q3.json").write_text(json.dumps(page | {"holdings": rows, "exited": []}))
                (build.HIST / "f" / "2026Q3.v1.json").write_text(json.dumps({"holdings": [], "exited": []}))
                holds = {"slug": "f", "quarter": "2026Q3", "lines": {"BAD": ["both", "cusip_check_digit"]}}
                self.assertEqual(build.hold_page(holds), 2)  # the page and its h/ quarter
                got = json.loads((build.DATA / "f.json").read_text())
                bad, ok = got["holdings"][0], got["holdings"][1]
                self.assertEqual((bad["change"], bad["value_delta"], bad["share_change"], bad["held_reason"],
                                  bad["unreliable"], bad["weight"]), (None, 0, None, "cusip_check_digit", "both", 0.0))
                self.assertEqual((ok["change"], ok["weight"]), ("trimmed", 1.0))  # the counted book is OK alone
                self.assertEqual((got["total_value_counted"], got["equity_value_counted"]), (450, 400))
                self.assertEqual(got["changes"]["added"], 0)
                self.assertEqual(got["moves"]["bought_usd"], 50)  # the put, not the held line's $500
                v1 = json.loads((build.HIST / "f" / "2026Q3.v1.json").read_text())
                self.assertEqual([(p["cusip"], p.get("held_reason")) for p in v1["holdings"]],
                                 [("BAD", "cusip_check_digit"), ("OK", None), ("OK", None)])
                self.assertEqual(build.hold_page(holds), 0)  # already held: nothing rewritten
                # moves.py reads the page back as built: the next run judges the line afresh (Nov 21: it read its own
                # holds as filed flags and wrote page_holds.json {}).
                back = build.unheld(bad)
                self.assertEqual({k: back.get(k) for k in ("change", "value_delta", "share_change", "unreliable",
                                                           "held_reason", "held_from")},
                                 {"change": "added", "value_delta": 500, "share_change": 800, "unreliable": None,
                                  "held_reason": None, "held_from": None})
                self.assertIs(build.unheld(ok), ok)
                # h/ is also build.py's cache: a cached quarter comes back without the holds, weights recomputed, so a
                # run without page_holds.json never shows a trade beside a stale held_reason.
                cached = build.cached_quarters()["A1"]["holdings"]
                self.assertFalse(any("held_reason" in h for h in cached))
                self.assertEqual({h["cusip"]: h["weight"] for h in cached if not h.get("put_call")},
                                 {"BAD": 0.6, "OK": 0.4})
                self.assertEqual(build.hold_page(holds | {"quarter": "2026Q2"}), 0)  # another quarter's holds
            finally:
                build.DATA, build.HIST = saved


class PerClassFilesTest(unittest.TestCase):
    def test_hlc_rows_sum_to_the_hl_row_per_filer(self):
        import gzip
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        line = lambda cusip, t, title, issuer, sh, ps, v, pv, ch: {
            "cusip": cusip, "ticker": t, "title": title, "issuer": issuer, "put_call": None, "shares_type": "SH",
            "shares": sh, "prev_shares": ps, "value": v, "prev_value": pv, "change": ch,
            "value_delta": (sh - ps) * v / sh if sh else -pv, "value_delta_basis": "trade"}
        a = lambda sh, ps: line("084670108", "BRK.A", "CL A", "BERKSHIRE", sh, ps, sh * 747005, ps * 700000,
                                "trimmed" if sh < ps else "added")
        b = lambda sh, ps, ch: line("084670702", "BRK.B", "CL B NEW", "BERKSHIRE", sh, ps, sh * 497.95, ps * 466.0, ch)
        smh = line("92189F676", "SMH", "SEMICONDUCTR ETF", "VANECK ETF TRUST", 200, 100, 60000, 25000, "added")
        gdx = line("92189F106", "GDX", "GOLD MINERS ETF", "VANECK ETF TRUST", 50, 80, 4000, 5600, "trimmed")
        books = {"0000315066": [a(6959, 14533), b(9597287, 10400007, "trimmed"), smh, gdx],
                 "0000000002": [b(1000, 0, "new"), gdx | {"shares": 10, "value": 800, "value_delta": -4800}]}
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING), set(moves.MF_TICKERS))
        with tempfile.TemporaryDirectory() as d:
            moves.DATA = P(d)
            try:
                moves.MF_TICKERS.clear()
                moves.MF_TICKERS.add("ZZZZX")  # no network: neither code is on SEC's mutual fund list
                moves.LATEST.clear()
                moves.LATEST.update(books)
                moves.PERIOD.update({c: "2026Q3" for c in books})
                shards = [{"cik": c, "name": c, "quarter": "2026Q3", "accession": "x", "filing_date": "2026-11-10"}
                          for c in books]
                moves.write_holders(shards, {}, {}, {})
                self.assertEqual(moves.CLASS_PARITY_OFF, [])
                ix = json.loads((P(d) / "hl" / "index.json").read_text())
                self.assertEqual(ix["classes"], {"084670": [{"cusip": "084670108", "ticker": "BRK.A"},
                                                            {"cusip": "084670702", "ticker": "BRK.B"}]})
                self.assertEqual(sorted(ix["funds"]), ["92189F"])
                full = lambda c: json.loads((P(d) / "hlcf" / f"{c}.json").read_text())
                hl = json.loads((P(d) / "hlf" / "084670.json").read_text())
                for code, cusips in (("084670", ("084670108", "084670702")), ("92189F", ("92189F676", "92189F106"))):
                    hl = json.loads((P(d) / "hlf" / f"{code}.json").read_text())
                    for r in hl["rows"]:
                        row = dict(zip(hl["columns"], r))
                        parts = [dict(zip(f["columns"], x)) for c in cusips for f in [full(c)] for x in f["rows"]
                                 if x[0] == row["cik"]]
                        for f in ("value", "prev_value", "value_delta"):
                            self.assertAlmostEqual(sum(p[f] or 0 for p in parts), row[f] or 0, delta=1, msg=(code, f))
                brk_a, brk_b, g = full("084670108"), full("084670702"), full("92189F106")
                self.assertEqual((brk_a["counts"]["holders"], brk_b["counts"]["holders"], brk_b["counts"]["new"]), (1, 2, 1))
                self.assertNotIn("classes", brk_b["columns"])
                a_row = dict(zip(brk_a["columns"], brk_a["rows"][0]))
                self.assertEqual((a_row["cusip"], a_row["shares"], a_row["change"]), ("084670108", 6959, "trimmed"))
                self.assertAlmostEqual(a_row["value_delta"], -7574 * 747005, delta=2)
                self.assertEqual((g["ticker"], g["fund"], g["counts"]["holders"], g["counts"]["trimmed"]), ("GDX", True, 2, 2))
                self.assertEqual(g["counts"]["net"], round(-30 * 4000 / 50) - 4800)
                site = {}
                for part in json.loads((P(d) / "hlr" / "index.json").read_text())["parts"]:
                    site |= json.loads(gzip.decompress((P(d) / "hlr" / part["file"]).read_bytes()))["issuers"]
                self.assertEqual(sorted(r[0] for r in site["92189F676"]), ["0000315066"])
                self.assertEqual(len(site["084670702"]), 2)
            finally:
                moves.DATA = saved[0]
                for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING, moves.MF_TICKERS), saved[1:]):
                    g.clear()
                    g.update(v)

    def test_a_line_merged_from_a_note_cusip_counts_as_the_common_and_other_titled_lines_do_not(self):
        # Nomura 2026Q3 (0000905148-26-004867): 14,255 AFRM shares filed as 00827BAD8 "NOTE 0.750%12/1" at $69.23, the
        # common's price, merged into 00827B106 by the change step. A second filer's real note under the same code,
        # priced as a note and never merged, stays out of hl/. A line merged from a share CUSIP keeps the title rule: Private
        # Wealth Asset Management 2026Q3 FPE, 397,855 "PFD SECS INC ETF" filed as 33739E112, stays out like FPE's other
        # holders with that title.
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        base = {"ticker": "AFRM", "issuer": "AFFIRM HLDGS INC", "put_call": None, "shares_type": "SH",
                "value_delta_basis": "trade"}
        nomura = base | {"cusip": "00827B106", "cusip_as_filed": "00827BAD8", "title": "NOTE 0.750%12/1",
                         "shares": 14255, "prev_shares": 159619, "value": 986863, "prev_value": 11050304,
                         "change": "trimmed", "value_delta": -10063441, "cusip_pair": "merged_misfiled",
                         "filed_cusip": "00827BAD8", "filed_price": 69.2293, "matched_cusip": "00827B106"}
        note = base | {"cusip": "00827BAD8", "title": "NOTE 0.750%12/1", "shares": 5000, "prev_shares": 0,
                       "value": 4900000, "prev_value": 0, "change": "new", "value_delta": 4900000}
        common = base | {"cusip": "00827B106", "title": "COM CL A", "shares": 1000, "prev_shares": 0, "value": 69229,
                         "prev_value": 0, "change": "new", "value_delta": 69229}
        fpe = {"ticker": "FPE", "issuer": "FIRST TR EXCHANGE-TRADED FD", "put_call": None, "shares_type": "SH",
               "value_delta_basis": "trade", "cusip": "33739E108", "cusip_as_filed": "33739E112",
               "title": "PFD SECS INC ETF", "shares": 397855, "prev_shares": 230000, "value": 6799342,
               "prev_value": 3927470, "change": "added", "value_delta": 2871872, "cusip_pair": "merged_misfiled",
               "filed_cusip": "33739E112", "filed_price": 17.09, "matched_cusip": "33739E108"}
        books = {"0001163653": [nomura], "0000000002": [note], "0000000003": [common], "0001883006": [fpe]}
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING), set(moves.MF_TICKERS))
        with tempfile.TemporaryDirectory() as d:
            moves.DATA = P(d)
            try:
                moves.MF_TICKERS.clear()
                moves.MF_TICKERS.add("ZZZZX")
                moves.LATEST.clear()
                moves.LATEST.update(books)
                moves.PERIOD.update({c: "2026Q3" for c in books})
                shards = [{"cik": c, "name": c, "quarter": "2026Q3", "accession": "x", "filing_date": "2026-11-16"}
                          for c in books]
                moves.write_holders(shards, {}, {}, {})
                hl = json.loads((P(d) / "hlf" / "00827B.json").read_text())
                self.assertEqual(sorted(dict(zip(hl["columns"], r))["cik"] for r in hl["rows"]),
                                 ["0000000003", "0001163653"])
                self.assertEqual(hl["counts"]["net"], -10063441 + 69229)
                self.assertFalse((P(d) / "hlf" / "33739E.json").exists())
            finally:
                moves.DATA = saved[0]
                for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING, moves.MF_TICKERS), saved[1:]):
                    g.clear()
                    g.update(v)

    def test_an_etf_s_own_shares_count_whatever_their_title_and_preferreds_stay_out(self):
        # Lead, Dec 16-17: not_common's title rule dropped 2026Q3 ETF lines (PFF "PFD AND INCM SEC", 3,053 rows, $18.44B).
        # An ETF or fund is known by its own CUSIP: securities.json sector "Funds & ETFs" (PFF) or a ticker on SEC's
        # mutual fund list (VRP, Unclassified in securities.json). Trust and REIT preferreds stay out (Pebblebrook
        # 70509V704 Real Estate, El Paso Energy Cap Tr 283678209), and so does a closed-end fund's own preferred
        # (Special Opportunities Fund 84741T401) even with the fund's common classed as a fund: the CUSIP decides. A
        # debt-format CUSIP securities.json classes as a fund (WisdomTree's 97717PAK0 note) is never a holder row. Nor is
        # a fund CUSIP under a coupon note, warrant or depositary preferred title (lead, Dec 26: GLDM "NOTE 3.250% 7/0",
        # SMIN "*W EXP", SPCX "... 7 DEP CM SR A"), while QQQE's "EQ WT" (equal weight) and a % fund title still count.
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        line = lambda cusip, t, title, issuer, sh, v: {
            "cusip": cusip, "ticker": t, "title": title, "issuer": issuer, "put_call": None, "shares_type": "SH",
            "shares": sh, "prev_shares": 0, "value": v, "prev_value": 0, "change": "new", "value_delta": v,
            "value_delta_basis": "trade"}
        secs = {"464288687": {"ticker": "PFF", "sector": "Funds & ETFs"},
                "46138G870": {"ticker": "VRP", "sector": "Unclassified"},
                "70509V704": {"ticker": None, "sector": "Real Estate"},
                "283678209": {"ticker": None, "sector": "Unclassified"},
                "84741T104": {"ticker": None, "sector": "Funds & ETFs"},
                "84741T401": {"ticker": None, "sector": "Unclassified"},
                "97717PAK0": {"ticker": None, "sector": "Funds & ETFs"},
                "98149E303": {"ticker": "GLDM", "sector": "Funds & ETFs"},
                "46429B614": {"ticker": "SMIN", "sector": "Funds & ETFs"},
                "84615Q103": {"ticker": "SPCX", "sector": "Funds & ETFs"},
                "25459Y207": {"ticker": "QQQE", "sector": "Funds & ETFs"},
                "316069384": {"ticker": "FIKWX", "sector": "Unclassified"}}
        books = {"0000000001": [line("464288687", "PFF", "PFD AND INCM SEC", "ISHARES TR", 1000, 31000),
                                line("46138G870", "VRP", "VAR RATE PFD", "INVESCO EXCH TRADED FD TR II", 500, 12000),
                                line("70509V704", None, "6.3 CUM PFD SR F", "PEBBLEBROOK HOTEL TR", 300, 6000),
                                line("283678209", None, "PFD CV TR SEC", "EL PASO ENERGY CAP TR I", 200, 9000),
                                line("84741T401", None, "2.75% CNV PFD C", "SPECIAL OPPORTUNITIES FD INC", 100, 2400),
                                line("97717PAK0", None, "NOTE 4.625% 8/1", "WISDOMTREE INC", 5000, 7252500),
                                line("98149E303", "GLDM", "NOTE 3.250% 7/0", "WORLD GOLD TR", 3000, 227567),
                                line("46429B614", "SMIN", "*W EXP 03/02/202", "ISHARES TR", 10, 1032),
                                line("84615Q103", "SPCX", "SUPER MICRO COMPUTER INC 7 DEP CM SR A WI ADDED",
                                     "SUPER MICRO COMPUTER INC", 20, 2112),
                                line("25459Y207", "QQQE", "NASDAQ 100 EQ WT", "DIREXION SHS ETF TR", 700, 70000),
                                line("316069384", "FIKWX", "ADV ASET 30% Z", "FIDELITY CHARLES STR TR", 90, 1800)],
                 "0000000002": [line("84741T104", None, "COM", "SPECIAL OPPORTUNITIES FD INC", 400, 6000)]}
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING), set(moves.MF_TICKERS),
                 dict(moves.SECS))
        with tempfile.TemporaryDirectory() as d:
            moves.DATA = P(d)
            try:
                moves.MF_TICKERS.clear()
                moves.MF_TICKERS.update({"VRP", "FIKWX"})
                moves.SECS.clear()
                moves.SECS.update(secs)
                moves.LATEST.clear()
                moves.LATEST.update(books)
                moves.PERIOD.update({c: "2026Q3" for c in books})
                shards = [{"cik": c, "name": c, "quarter": "2026Q3", "accession": "x", "filing_date": "2026-11-16"}
                          for c in books]
                moves.write_holders(shards, {}, {}, {})
                hl = lambda code: json.loads((P(d) / "hlf" / f"{code}.json").read_text())
                self.assertEqual((hl("464288")["counts"]["holders"], hl("464288")["counts"]["net"]), (1, 31000))
                self.assertEqual(hl("46138G")["counts"]["holders"], 1)
                self.assertFalse((P(d) / "hlf" / "70509V.json").exists())
                self.assertFalse((P(d) / "hlf" / "283678.json").exists())
                self.assertFalse((P(d) / "hlf" / "97717P.json").exists())  # a debt CUSIP, even one classed as a fund
                for misfile in ("98149E", "46429B", "84615Q"):
                    self.assertFalse((P(d) / "hlf" / f"{misfile}.json").exists(), misfile)
                self.assertEqual((hl("25459Y")["counts"]["holders"], hl("25459Y")["counts"]["net"]), (1, 70000))
                self.assertEqual((hl("316069")["counts"]["holders"], hl("316069")["counts"]["net"]), (1, 1800))
                self.assertEqual([dict(zip(hl("84741T")["columns"], r))["cik"] for r in hl("84741T")["rows"]],
                                 ["0000000002"])
            finally:
                moves.DATA = saved[0]
                for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING, moves.MF_TICKERS, moves.SECS), saved[1:]):
                    g.clear()
                    g.update(v)


if __name__ == "__main__":
    unittest.main()


class MoveMathTest(unittest.TestCase):
    """CUSIP reissues and mis-scaled filings must not turn into trades."""

    def setUp(self):
        # Links apply only once their share units checked out on the holders (splits.link_check).
        checked = {"ratio": 1, "units_basis": "holders_1to1", "basis": "sec_13f_list"}
        build._LINKS = {o: {"old": o, "new": n} | checked for o, n in
                        (("30231G102", "30233Q108"), ("682680103", "30609A109"), ("881624209", "M8769Q102"))}
        self.addCleanup(build.reload_links)

    def row(self, cusip, ticker, shares, value, title="COM"):
        return {"issuer": "X", "title": title, "cusip": cusip, "ticker": ticker, "value": float(value),
                "shares": float(shares), "put_call": None, "shares_type": "SH"}

    def test_reissued_cusip_is_one_position(self):
        prev = {"quarter": "2026Q2", "holdings": [self.row("30231G102", "XOM", 31468114, 4302320615)]}
        cur = {"quarter": "2026Q3", "accepted_at": "2026-11-01", "holdings": [self.row("30233Q108", "XOM", 31933523, 5197180970)]}
        rows = build.with_changes(cur, prev)
        self.assertEqual([r["change"] for r in rows], ["added"])
        self.assertEqual(rows[0]["prev_cusip"], "30231G102")
        # Fisher's XOM: the trade is the share change at Q3's price (+465,409 sh x $162.75 = +$75.7M),
        # not the change in reported value ($5.20B - $4.30B = +$894.9M, mostly the price move).
        self.assertEqual(rows[0]["share_change"], 465409)
        self.assertEqual(rows[0]["prev_shares_as_filed"], 31468114)  # no split: the filed prior, equal to prev_shares
        self.assertAlmostEqual(rows[0]["value_delta"], 465409 * 5197180970 / 31933523, delta=1)

    def test_filed_split_applies_even_with_the_price_unchanged(self):
        # HON 2026Q2: 1-for-2 reverse split (8-K) on the day of a spin-off, so the price per share barely moved.
        # BlackRock 48,831,876 -> 22,778,297 is a trim of about 1.64M split-adjusted shares, not a 53% sale.
        build._LINKS["438516106"] = {"old": "438516106", "new": "438516205", "ratio": 0.5,
                                     "units_basis": "split_confirmed", "basis": "sec_13f_list"}
        build.SPLITS["438516205"] = {"2026Q2": 0.5}
        self.addCleanup(build.SPLITS.pop, "438516205")
        prev = {"quarter": "2026Q1", "holdings": [self.row("438516106", "HON", 48_831_876, 48_831_876 * 200)]}
        cur = {"quarter": "2026Q2", "holdings": [self.row("438516205", "HON", 22_778_297, 22_778_297 * 198)]}
        r = build.with_changes(cur, prev)[0]
        self.assertEqual((r["change"], r["prev_shares"], r["share_change"]), ("trimmed", 24_415_938, -1_637_641))
        # Newport Trust still reported the pre-split count under the new CUSIP: no 2x purchase, flagged instead.
        prev = {"quarter": "2026Q1", "holdings": [self.row("438516106", "HON", 6_432_598, 6_432_598 * 200)]}
        cur = {"quarter": "2026Q2", "holdings": [self.row("438516205", "HON", 6_432_598, 6_432_598 * 198)]}
        r = build.with_changes(cur, prev)[0]
        self.assertEqual((r["change"], r["suspect_units"], r["suspect_reason"], r["value_delta"]),
                         (None, True, "reissue_ratio_not_applied", 0))

    def test_reissue_links_only_through_cusip_links(self):
        # ONEOK 682680103 -> 30609A109 (SEC 13(f) list, 2026Q3), across free-text titles.
        prev = {"quarter": "2026Q2", "holdings": [self.row("682680103", "OKE", 1000, 80000, title="cs")]}
        cur = {"quarter": "2026Q3", "holdings": [self.row("30609A109", "OKE", 1000, 90000, title="COM")]}
        self.assertEqual([(r["change"], r.get("prev_cusip")) for r in build.with_changes(cur, prev)],
                         [("unchanged", "682680103")])
        # A shared ticker alone never links (a SPAC's units and shares): an exit and a new line, as filed.
        cur = {"quarter": "2026Q3", "holdings": [self.row("682680999", "OKE", 1000, 90000, title="COM")]}
        self.assertEqual(sorted(r["change"] for r in build.with_changes(cur, prev)), ["exited", "new"])
        # Both codes in one book (IFP Advisors 2026Q3 TEVA): the new code continues the old position; the stale old
        # line is suspect_duplicate with no change, never summed or sold.
        prev = {"quarter": "2026Q2", "holdings": [self.row("881624209", "TEVA", 143_000, 2.6e6)]}
        cur = {"quarter": "2026Q3", "holdings": [self.row("881624209", "TEVA", 143_891, 2.9e6),
                                                 self.row("M8769Q102", "TEVA", 143_876, 2.9e6)]}
        got = {r["cusip"]: r for r in build.with_changes(cur, prev)}
        self.assertEqual(len(got), 2)
        self.assertEqual((got["M8769Q102"]["change"], got["M8769Q102"]["prev_cusip"], got["M8769Q102"]["share_change"]),
                         ("added", "881624209", 876))
        self.assertEqual((got["881624209"]["change"], got["881624209"]["suspect_duplicate"]), (None, True))
        rows = build.with_changes(cur, prev)
        self.assertEqual(build.moves(rows)["bought_usd"], round(got["M8769Q102"]["value_delta"]))  # fund-page moves

    def test_reissue_link_needs_the_sec_13f_list_and_never_joins_units(self):
        from ingest.moves import on_list
        lists = {"2026Q3": {"30231G102": ("D", "COM"), "30233Q108": ("A", "COM SHS"),
                            "G4365S128": ("", "UNIT 01/20/2031"), "G4365S102": ("A", "ORD USD CL A"),
                            "46438R105": ("", "SHS")}}
        self.assertEqual(on_list("30231G102", "30233Q108", lists), "2026Q3")
        self.assertIsNone(on_list("G4365S128", "G4365S102", lists))  # SPAC unit and its class A both still trade
        self.assertIsNone(on_list("46438R105", "46438R204", lists))  # new CUSIP on no list
        lists["2026Q3"]["G4365S128"] = ("D", "UNIT 01/20/2031")
        self.assertIsNone(on_list("G4365S128", "G4365S102", lists))  # units never link, even when deleted

    def test_line_far_off_the_cross_filer_price_is_suspect(self):
        # AllianceBernstein 2026Q2 KLAC: $1,472 a share against a $301.71 median across filers.
        prev = {"quarter": "2026Q1", "holdings": [self.row("482480100", "KLAC", 7_000_000, 7e9)]}
        cur = {"quarter": "2026Q2", "holdings": [self.row("482480100", "KLAC", 7_472_826, 11.0e9)]}
        build.CONSENSUS.update({("2026Q1", "482480100"): 1000.0, ("2026Q2", "482480100"): 301.71})
        try:
            self.assertTrue(build.with_changes(cur, prev)[0].get("suspect_units"))
            self.assertEqual(build.with_changes(cur, prev)[0]["suspect_reason"], "cross_filer")
            # Geode SION: this line at the peer median, its prior quarter's line 3.5x off: flagged for the prior.
            odd_prev = {"quarter": "2026Q1", "holdings": [self.row("482480100", "KLAC", 2_000_000, 7e9)]}
            sion = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("482480100", "KLAC", 36_459_000, 11.0e9)]}, odd_prev)[0]
            self.assertEqual((sion["suspect_units"], sion["suspect_reason"]), (True, "cross_filer_prior"))
            cur["holdings"] = [self.row("482480100", "KLAC", 36_459_000, 11.0e9)]  # priced like its peers
            self.assertIs(build.with_changes(cur, prev)[0].get("suspect_units"), False)  # checked: false, not null
            # UBS 2026Q3: a book with no stored prior was served without any check; the cross-filer check still runs.
            only = build.with_changes(cur, None)[0]
            self.assertEqual((only["suspect_units"], only["suspect_units_basis"], only["change"]), (False, "filers", None))
            # Late-disclosed lines are share lines too.
            late = build.with_changes({"quarter": "2026Q2", "accepted_at": "2026-08-14",
                                       "holdings": [self.row("482480100", "KLAC", 7_472_826, 11.0e9) | {"late_disclosure": True}]}, prev)[0]
            self.assertEqual((late["change"], late["suspect_units"]), ("disclosed_later", True))
            # No median for the CUSIP: the filer's own prior decides (GuardCap BKNG: $188 -> $5,138 a share).
            own = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 1_304, 6.7e6)]},
                                     {"quarter": "2026Q1", "holdings": [self.row("09857L108", "BKNG", 646_216, 121.6e6)]})[0]
            self.assertEqual((own["suspect_units"], own["suspect_units_basis"], own["suspect_reason"]), (True, "own_prior", "own_prior"))
            # Neither can run (a new line with no median), or not a share line: null, and the basis says why.
            new = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("000000001", "NEW", 10, 1e3)]}, prev)
            self.assertEqual([(r["suspect_units"], r["suspect_units_basis"]) for r in new if r["change"] == "new"], [(None, "none")])
            opt = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("482480100", "KLAC", 1e5, 3e7) | {"put_call": "CALL"}]}, prev)[0]
            self.assertEqual((opt["suspect_units"], opt["suspect_units_basis"]), (None, "none"))
        finally:
            build.CONSENSUS.clear()

    def test_stale_split_field_is_not_kept(self):
        prev = {"quarter": "2026Q2", "holdings": [self.row("037833100", "AAPL", 100, 20000)]}
        stale = self.row("037833100", "AAPL", 120, 25000) | {
            "split": {"ratio": 2.0, "from_quarter": "2026Q2", "to_quarter": "2026Q3"}, "prev_shares_as_filed": 100}
        rows = build.with_changes({"quarter": "2026Q3", "holdings": [stale]}, prev)
        self.assertNotIn("split", rows[0])
        self.assertEqual((rows[0]["prev_shares"], rows[0]["change"]), (100, "added"))

    def test_holder_weights_use_the_share_book(self):
        # Amundi CMG: $410.8M over the SH book reads 0.000924; over the total with $51.4B of notes, 0.000828.
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        cols = ["ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type"]
        rows = [["CMG", "X", "COM", "169656105", None, 100, 400.0, "SH"],
                [None, "X", "NOTE 1%", "123456AB1", None, 50, 51.0, "PRN"],
                ["CMG", "X", "COM", "169656105", "Call", 10, 30.0, "SH"]]
        with tempfile.TemporaryDirectory() as d:
            old = moves.DATA
            moves.DATA = P(d)
            try:
                for q in ("2026Q2", "2026Q3"):
                    (P(d) / "fb" / q).mkdir(parents=True)
                    (P(d) / "fb" / q / "0000000001.json").write_text(json.dumps(
                        {"ok": True, "quarter": q, "columns": cols, "rows": rows}))
                moves.changes({"ok": True, "cik": "0000000001", "quarter": "2026Q3"})
                self.assertEqual(moves.EQUITY["0000000001"], 400)
            finally:
                moves.DATA = old
                moves.EQUITY.clear()

    def test_gate_refuses_a_dropped_field(self):
        """gene's cold run (Dec 4) published pages without long_value and h/ previews without change fields; every
        total gate passed, since none reads those fields."""
        import tempfile
        from pathlib import Path
        from ingest import gate
        with tempfile.TemporaryDirectory() as tmp:
            live, new = Path(tmp) / "live", Path(tmp) / "new"
            for d, extra, top in ((live, {"long_value": 5}, {"change": "new"}), (new, {}, {})):
                (d / "h" / "f").mkdir(parents=True)
                for i in range(12):
                    (d / f"f{i}.json").write_text(json.dumps({"slug": f"f{i}", "holdings": [row("A", 1, 5)], **extra}))
                (d / "h" / "f" / "index.json").write_text(json.dumps(
                    {"history": [{"top_holdings": [row(c, 1, 5) | top for c in "ABCDEFGHIJKL"]}]}))
                (d / "books.json").write_text(json.dumps({"books": {f"s{i}": {"n": i} for i in range(300)}}))
            lost = gate.lost_keys(gate.key_shares(live), gate.key_shares(new))
            self.assertEqual(sorted(lost), ["h_index .history[].top_holdings[].change 100% -> 0%", "page .long_value 100% -> 0%"])
            self.assertEqual(gate.lost_keys(gate.key_shares(new), gate.key_shares(live)), [])  # a field added is no loss

    def test_gate_does_not_judge_backfill_checked(self):
        """N1 (Dec 11): f/ backfill_checked fell from 98% to 75% (bulk refetched 2,575 shards; the backfill budget
        rechecked 1,178), a derived marker the lead ruled out of field_presence. A display_name drop still blocks."""
        import tempfile
        from pathlib import Path
        from ingest import gate
        with tempfile.TemporaryDirectory() as tmp:
            live, new = Path(tmp) / "live", Path(tmp) / "new"
            for d, checked, named in ((live, 12, True), (new, 3, False)):
                (d / "f").mkdir(parents=True)
                for i in range(12):
                    (d / "f" / f"{i:010d}.json").write_text(json.dumps(
                        {"ok": True, "cik": f"{i:010d}"} | ({"backfill_checked": "2026Q3"} if i < checked else {})))
                (d / "stock_holders.json").write_text(json.dumps({"stocks": [
                    {"issuer": f"{i:06d}", "classes": [{"cusip": f"{i:06d}101", "ticker": "X"}
                                                      | ({"display_name": "X", "sector": "Energy"} if named else {})]}
                    for i in range(12)]}))
            lost = gate.lost_keys(gate.key_shares(live), gate.key_shares(new))
        self.assertEqual(sorted(lost), ["stock_holders.json .stocks[].classes[].display_name 100% -> 0%",
                                        "stock_holders.json .stocks[].classes[].sector 100% -> 0%"])

    def test_gate_judges_events_fields_per_form(self):
        """Dec 17 07:00Z: 333 Schedule 13G events filed Nov 16 left events.json's 30-day stream at once, and
        amendment_no (a 13D/13G field Form 4 lacks) fell from 94% to 78% of all events with no field lost. Each form
        is judged on its own: a shift in the mix is no loss, a 13G that loses amendment_no or a Form 4 that loses
        display_name is."""
        import tempfile
        from pathlib import Path
        from ingest import gate
        g13 = {"form": "SCHEDULE 13G", "amendment_no": 1, "display_name": "X"}
        f4 = {"form": "4", "display_name": "X"}
        with tempfile.TemporaryDirectory() as tmp:
            live, mix, bad = Path(tmp) / "live", Path(tmp) / "mix", Path(tmp) / "bad"
            for d, events in ((live, [g13] * 47 + [f4] * 12), (mix, [g13] * 12 + [f4] * 12),
                              (bad, [{"form": "SCHEDULE 13G", "display_name": "X"}] * 12 + [{"form": "4"}] * 12)):
                d.mkdir()
                (d / "events.json").write_text(json.dumps({"window_days": 30, "events": events}))
            ref = gate.key_shares(live)
            self.assertEqual(gate.lost_keys(ref, gate.key_shares(mix)), [])
            self.assertEqual(sorted(gate.lost_keys(ref, gate.key_shares(bad))),
                             ["events.json .events[4].display_name 100% -> 0%",
                              "events.json .events[SCHEDULE 13G].amendment_no 100% -> 0%"])

    def test_gate_refuses_a_history_row_that_lost_a_field(self):
        import tempfile
        from pathlib import Path
        from ingest import gate
        with tempfile.TemporaryDirectory() as tmp:
            live, new = Path(tmp) / "live", Path(tmp) / "new"
            for d in (live, new):
                d.mkdir()
            nb = {"quarter": "2026Q2", "accession": "A2", "prev_quarter_status": "confidential_omitted"}
            (live / "norges-bank-history.json").write_text(json.dumps({"history": [nb, {"quarter": "2026Q1", "accession": "A1"}]}))
            read = lambda name: json.loads((live / name).read_text()) if (live / name).exists() else None
            (new / "norges-bank-history.json").write_text(json.dumps({"history": [{"quarter": "2026Q2", "accession": "A2"}]}))
            self.assertEqual(gate.history_keys_lost(read, new), ["norges-bank 2026Q2 prev_quarter_status"])
            # A re-filed quarter (another accession) or a row gaining a field is no loss.
            (new / "norges-bank-history.json").write_text(json.dumps({"history": [{"quarter": "2026Q2", "accession": "A3"},
                                                                                  nb | {"x": 1}]}))
            self.assertEqual(gate.history_keys_lost(read, new), [])

    def test_gate_refuses_an_h_book_whose_rows_lost_a_key(self):
        import tempfile
        from pathlib import Path
        from ingest import gate
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "h" / "nb").mkdir(parents=True)
            book = lambda rows: json.dumps({"accession": "A4", "holdings": rows})
            (d / "h" / "nb" / "2025Q4.json").write_text(book([row(c, 1, 5) | {"prev_reason": "prior_confidential"} for c in "ABC"]))
            ref = gate.h_row_keys(d)
            (d / "h" / "nb" / "2025Q4.json").write_text(book([row(c, 1, 5) for c in "ABC"]))
            self.assertEqual(gate.h_rows_lost(ref, gate.h_row_keys(d)), ["h/nb/2025Q4.json prev_reason"])
            ref["h/nb/2025Q4.json"][0] = "A3"  # another filing: a new book may differ
            self.assertEqual(gate.h_rows_lost(ref, gate.h_row_keys(d)), [])

    def test_gate_main_runs_to_the_end_with_h_row_keys(self):
        """Dec 5: the 4f87445 run crashed in main()'s field-presence summary (KeyError 'keys' on the h_rows entry)
        after every check passed; only the helpers were tested. Runs main() as the runner does, twice: the first run
        writes .gate-keys.json, the second reads it back as COPYBOOK_GATE_KEYS."""
        import contextlib, io, os, shutil, sys, tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import gate
        with tempfile.TemporaryDirectory() as tmp:
            live, new = Path(tmp) / "live", Path(tmp) / "new"
            (live / "h" / "nb").mkdir(parents=True)
            (live / "index.json").write_text(json.dumps({"managers": [{"slug": "nb", "cik": "1374170"}]}))
            (live / "nb.json").write_text(json.dumps({"slug": "nb", "holdings": [row("A", 1, 5)]}))
            (live / "h" / "nb" / "2025Q4.json").write_text(json.dumps(
                {"accession": "A4", "holdings": [row(c, 1, 5) | {"prev_reason": "prior_confidential"} for c in "ABC"]}))
            shutil.copytree(live, new)

            def run(env):
                out = io.StringIO()
                with mock.patch.object(sys, "argv", ["gate.py", str(new)]), mock.patch.dict(os.environ, env), \
                        contextlib.redirect_stdout(out):
                    gate.GATES.clear()
                    return gate.main(), out.getvalue()
            base = {"COPYBOOK_GATE_BASELINE": str(live)}
            run(base)
            keys = Path(tmp) / "gate-keys.json"
            shutil.copy(new / ".gate-keys.json", keys)
            code, out = run(base | {"COPYBOOK_GATE_KEYS": str(keys)})
            self.assertIn("field presence kept on", out)
            self.assertIn(" and 9 h/ row keys", out)  # row()'s 8 keys + prev_reason, read as h_rows, not a key_shares entry
            self.assertTrue((new / "gates.json").exists())
            self.assertNotIn("::error::gate: fields dropped", out)
            # The same filing losing a row key fails the run through main(), not only through h_rows_lost().
            (new / "h" / "nb" / "2025Q4.json").write_text(json.dumps({"accession": "A4", "holdings": [row(c, 1, 5) for c in "ABC"]}))
            code, out = run(base | {"COPYBOOK_GATE_KEYS": str(keys)})
            self.assertEqual(code, 1)
            self.assertIn("h/nb/2025Q4.json prev_reason", out)

    def test_gate_refuses_a_parent_book_merged_in(self):
        import tempfile
        from pathlib import Path as P
        from ingest import gate
        with tempfile.TemporaryDirectory() as d:
            def put(slug, q, body):
                (P(d) / slug).mkdir(exist_ok=True)
                (P(d) / slug / f"{q}.json").write_text(json.dumps(body))
            # Amundi files its own 13F; Credit Agricole (named on a 2021 notice) files its own too.
            put("amundi", "2026Q2", {"cik": "0001330387", "combined_with": {"cik": "0001191672", "accession": "0001172661-26-003711"}})
            put("amundi", "2026Q3", {"cik": "0001330387"})
            # Pershing Square Capital stopped filing; Pershing Square Inc. reports for it (a succession).
            put("psi", "2025Q4", {"cik": "0002021365", "combined_with": {"cik": "0001336528", "accession": "x"}})
            put("ackman", "2026Q1", {"cik": "0001336528", "status": "successor", "reported_by": {"cik": "0002021365"}})
            bad = gate.foreign_merges(P(d))
            self.assertEqual(len(bad), 1)
            self.assertIn("amundi 2026Q2", bad[0])

    def test_gate_refuses_unapplied_split(self):
        import tempfile
        from pathlib import Path as P
        from ingest import gate
        with tempfile.TemporaryDirectory() as d:
            (P(d) / "splits.json").write_text(json.dumps({"splits": [{"cusip": "032095101", "to_quarter": "2026Q3", "ratio": 2.0}]}))
            aph = self.row("032095101", "APH", 10708713, 902.6e6) | {"change": "added", "prev_value": 820.3e6}
            split = {"ratio": 2.0, "from_quarter": "2026Q2", "to_quarter": "2026Q3"}
            ok = aph | {"prev_shares": 9733376, "prev_shares_as_filed": 4866688, "split": split}
            unadjusted = aph | {"prev_shares": 4866688, "prev_shares_as_filed": 4866688, "split": split}
            unmarked = aph | {"prev_shares": 4866688}  # Egerton's APH as first published: +$492.5M
            book = lambda h: {"egerton": {"quarter": "2026Q3", "holdings": [h]}}
            self.assertEqual(gate.split_rows(P(d), book(ok)), [])
            self.assertEqual(len(gate.split_rows(P(d), book(unadjusted))), 1)
            self.assertEqual(len(gate.split_rows(P(d), book(unmarked))), 1)

    def test_preferred_is_not_the_common(self):
        prev = {"quarter": "2026Q2", "holdings": [self.row("060505682", "BAC", 5, 50, "7.25%CNV PFD L")]}
        cur = {"quarter": "2026Q3", "holdings": [self.row("060505104", "BAC", 4, 40)]}
        self.assertEqual(sorted(r["change"] for r in build.with_changes(cur, prev)), ["exited", "new"])

    def test_mis_scaled_share_count_is_capped(self):
        prev = {"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 646216, 121.6e6)]}
        cur = {"quarter": "2026Q3", "holdings": [self.row("09857L108", "BKNG", 1304, 6.7e6)]}
        r = build.with_changes(cur, prev)[0]
        self.assertTrue(r["suspect_units"])
        # No median or split on file to say which side is off: both, change unknown, no $ trade.
        self.assertEqual((r["unreliable"], r["change"], r["share_change"], r["value_delta"]), ("both", None, None, 0))
        self.assertNotIn("BKNG", [m["ticker"] for m in (build.moves([r]) or {}).get("trimmed", [])])

    def test_flagged_line_shows_its_reliable_side_only(self):
        build.SPLITS["09857L108"] = {"2026Q2": 25.0}
        build.CONSENSUS.update({("2026Q2", "09857L108"): 178.24, ("2026Q3", "09857L108"): 162.91,
                                ("2026Q1", "79466L302"): 186.67, ("2026Q2", "79466L302"): 156.66,
                                ("2026Q2", "M8769Q102"): 25.0, ("2026Q3", "M8769Q102"): 33.0,
                                ("2026Q2", "78462F103"): 617.0, ("2026Q3", "78462F103"): 763.0})
        try:
            # Guardcap BKNG 2026Q3: 1,304 shares at ~$5,120, the 25:1 split ratio off the median: shares unreliable.
            g = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("09857L108", "BKNG", 1304, 6676571)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 646216, 121636487)]})[0]
            self.assertEqual((g["unreliable"], g["change"], g["value_delta"], g["value_change"]), ("shares", None, 0, -114959916))
            # One line whose share count jumps 17x while its value moves 1.2x: shares unreliable, never "added".
            c = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("79466L302", "CRM", 2347970, 31001326)]},
                                   {"quarter": "2026Q1", "holdings": [self.row("79466L302", "CRM", 136035, 25393653)]})[0]
            self.assertEqual((c["unreliable"], c["change"], c["share_change"], c["value_delta"]), ("shares", None, None, 0))
            # BMO TEVA 2026Q3: ~$4,005 a share filed, a real +159,272 shares: value unreliable, the share change stands.
            b = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("M8769Q102", "TEVA", 1130855, 4528837000)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("M8769Q102", "TEVA", 971583, 24289575)]})[0]
            self.assertEqual((b["unreliable"], b["change"], b["share_change"], b["value_delta"]), ("value", "added", 159272, 0))
            # A new position keeps its label whatever the flag, with no $ trade.
            n = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("09857L108", "BKNG", 1304, 6676571)]},
                                   {"quarter": "2026Q2", "holdings": []})[0]
            self.assertEqual((n["change"], n["value_delta"]), ("new", 0))
        finally:
            build.CONSENSUS.clear()
            build.SPLITS.pop("09857L108", None)

    def test_pre_split_prior_that_reconciles_is_counted(self):
        build.SPLITS["09857L108"] = {"2026Q2": 25.0}
        build.CONSENSUS.update({("2026Q2", "09857L108"): 178.24, ("2026Q3", "09857L108"): 162.91})
        try:
            # DekaBank BKNG: 2026Q2 44,018 sh, $180.6M (pre-split, x25 = $164.1); 2026Q3 904,406 sh, $147.3M. Shares
            # -17.8%, value -18.4%: a clean trim at the current position price, not "both".
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("09857L108", "BKNG", 904406, 147337000)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 44018, 180556000)]})[0]
            self.assertEqual((r.get("unreliable"), r["change"], r["share_change"], r["prev_shares"]),
                             (None, "trimmed", -196044, 1100450))
            self.assertAlmostEqual(r["value_delta"], -196044 * 147337000 / 904406, delta=1)
            # AllianceBernstein BKNG 2026Q2 (0001109448-26-000261): 1,843,531 sh at $4,210.32 (March's price) against
            # 76,632 x 25 = 1,915,800: post-split shares, a stale value. Trimmed -72,269, value unreliable, no $.
            build.CONSENSUS[("2026Q1", "09857L108")] = 4210.32
            ab = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 1843531, 7761855440)]},
                                    {"quarter": "2026Q1", "holdings": [self.row("09857L108", "BKNG", 76632, 410389649)]})[0]
            self.assertEqual((ab["unreliable"], ab["change"], round(ab["share_change"]), ab["value_delta"]),
                             ("value", "trimmed", -72269, 0))
            # The same prior x25 at $4.10 a share is still off the band: not counted.
            b = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("09857L108", "BKNG", 904406, 147337000)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 44018, 180556)]})[0]
            self.assertEqual(b["value_delta"], 0)
        finally:
            build.CONSENSUS.clear()
            build.SPLITS.pop("09857L108", None)

    def test_shares_and_value_moving_apart_off_the_median_is_held(self):
        build.CONSENSUS.update({("2026Q2", "02079K107"): 353.33, ("2026Q3", "02079K107"): 340.74})
        try:
            # Mizuho Securities USA GOOG 2026Q3: 829,083 -> 1,734,262 sh while $294.8M -> $260.4M ($150 a share).
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("02079K107", "GOOG", 1734262, 260359285)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("02079K107", "GOOG", 829083, 294794495)]})[0]
            self.assertEqual((r["suspect_reason"], r["unreliable"], r["change"], r["value_delta"]), ("sign_mismatch", "both", None, 0))
            # A real add at the peers' price is untouched.
            ok = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("02079K107", "GOOG", 1734262, 590926000)]},
                                    {"quarter": "2026Q2", "holdings": [self.row("02079K107", "GOOG", 829083, 294794495)]})[0]
            self.assertEqual((ok.get("unreliable"), ok["change"]), (None, "added"))
        finally:
            build.CONSENSUS.clear()

    def test_option_lines_price_against_the_common_line(self):
        build.CONSENSUS.update({("2026Q3", "78462F103"): 762.63, ("2026Q3", "78462F903"): 2836.21,
                                ("2026Q2", "78462F103"): 746.77, ("2026Q3", "28176E108"): 86.32,
                                ("2026Q2", "28176E108"): 90.46, ("2026Q3", "872540109"): 101.0})
        opt = lambda c, t, sh, v, pc: self.row(c, t, sh, v) | {"put_call": pc}
        try:
            # IMC 2026Q3 (0001452861-26-000007): 78462F903 calls 41,048,800 sh, $31.3B = $762.63, the same as its own
            # SPY common line. In band, counted; never priced against option-style CUSIPs' $2,836 median.
            imc = {"quarter": "2026Q3", "holdings": [self.row("78462F103", "SPY", 1547924, 1180493280),
                                                     opt("78462F903", "SPY", 41048800, 31305046344, "Call")]}
            r = [x for x in build.with_changes(imc, {"quarter": "2026Q2", "holdings": [opt("78462F903", "SPY", 25000000, 18669250000, "Call")]})
                 if x["put_call"]][0]
            self.assertEqual((r.get("price_outlier"), r.get("unreliable"), r["change"], r["option_benchmark"], r["value_delta_basis"]),
                             (None, None, "added", "filing_common", "trade"))
            # No common line in the filing: the cross-filer median of the common CUSIP, by ticker (not the $2,836).
            alone = build.classify_options({"quarter": "2026Q3", "holdings": [opt("78462F903", "SPY", 41048800, 31305046344, "Call")]})
            self.assertEqual((alone["options_basis"], alone["holdings"][0]["option_benchmark"]), ("standard", "filers_common"))
            # BNP Paribas FM 2026Q2: contract counts (3,500 contracts x 100 x $746.77 = $261.4M filed): x100, counted.
            bnp = build.classify_options({"quarter": "2026Q2", "holdings": [
                opt("78462F103", "SPY", 3500, 261369500, "Put"), opt("78462F103", "SPY", 2000, 149354000, "Call")]})
            h = bnp["holdings"][0]
            self.assertEqual((bnp["options_basis"], h["shares"], h["shares_as_filed"], h["shares_basis"], h.get("price_outlier")),
                             ("contracts", 350000, 3500, "contracts", None))
            self.assertEqual(build.classify_options(bnp)["holdings"][0]["shares"], 350000)  # idempotent on read-back
            # Nine Masts: the filer's option lines at ~8x the common: every one held, unreliable both, not counted.
            nm = build.with_changes({"quarter": "2026Q3", "holdings": [opt("78462F103", "SPY", 10000, 61700000, "Call"),
                                                                     opt("78462F103", "SPY", 5000, 30850000, "Put")]},
                                    {"quarter": "2026Q2", "holdings": [opt("78462F103", "SPY", 20000, 120000000, "Call")]})
            self.assertEqual({(x["option_held"], x["unreliable"], x["value_delta"], x["value_delta_basis"]) for x in nm},
                             {("filer_non_standard", "both", 0, None)})
            # A filer at 1.05x (Wealth Enhancement 2026Q3) is a price-date offset, not units: standard, counted.
            we = build.classify_options({"quarter": "2026Q3", "holdings": [opt("78462F103", "SPY", 10000, 8007615, "Call")]})
            self.assertEqual((we["options_basis"], we["holdings"][0].get("option_held")), ("standard", None))
            # Mizuho Markets SPY calls 2026Q3 (0001062993-26-005826), filer at ~6x: held, not -$58.0M or -$13.3B.
            mz = build.with_changes({"quarter": "2026Q3", "holdings": [opt("78462F103", "SPY", 19152, 552460839, "Call")]},
                                    {"quarter": "2026Q2", "holdings": [opt("78462F103", "SPY", 479831, 610478402, "Call")]})[0]
            self.assertEqual((mz["unreliable"], mz["change"], mz["value_delta"]), ("both", None, 0))
            # Belvedere 2026Q3: EW puts 3,898,050 sh at $30.24B (~87x) in an otherwise compliant book: that line held.
            bel = build.classify_options({"quarter": "2026Q3", "holdings": [
                self.row("872540109", "TJX", 100000, 10100000), opt("872540109", "TJX", 50000, 5050000, "Call"),
                opt("872540109", "TJX", 40000, 4040000, "Put"), opt("28176E108", "EW", 3898050, 30243052287, "Put")]})
            got = {h["cusip"] + h["put_call"]: h.get("option_held") for h in bel["holdings"] if h.get("put_call")}
            self.assertEqual((bel["options_basis"], got), ("standard", {"872540109Call": None, "872540109Put": None,
                                                                         "28176E108Put": "isolated"}))
            rows = build.with_changes(bel, None)
            self.assertEqual(build.counted(rows)[0], 10100000 + 5050000 + 4040000)  # the EW puts are not counted
        finally:
            build.CONSENSUS.clear()

    def test_rescale_only_when_it_reconciles(self):
        from ingest.parse import consensus_factor, rescale_rejected
        # Mizuho Securities USA 2026Q3 (0001062993-26-005832) MCHP: 18,615,337 sh, $3,256,537 filed ($0.17 a share);
        # x1000 is $175, 2.25x the $77.77 median: neither reconciles, so no rescale and the line is held.
        self.assertEqual(consensus_factor(3256537 / 18615337, 77.77), 1.0)
        self.assertTrue(rescale_rejected(3256537 / 18615337, 77.77))
        self.assertEqual(consensus_factor(0.0781, 77.77), 1000.0)  # a line filed in thousands lands on the median
        self.assertFalse(rescale_rejected(0.0781, 77.77))
        m = {"slug": "mz", "history": [{"quarter": "2026Q3", "unit_fix": 1.0, "holdings": [
            self.row("595017104", "MCHP", 18615337, 3256537000) | {"value_as_filed": 3256537}]}]}
        others = [{"slug": f"o{i}", "history": [{"quarter": "2026Q3", "total_value": 7777, "holdings": [self.row("595017104", "MCHP", 100, 7777)]}]}
                  for i in range(3)]
        build.fix_with_consensus([m] + others)  # an earlier build's x1000 is judged again from the filed value
        h = m["history"][0]["holdings"][0]
        self.assertEqual((h["value"], h.get("price_outlier"), h.get("value_rescale")), (3256537, True, "rejected"))
        # AKAM in the same filing: x1000 would price at $113.6 against $106.35, but the cover ($6.30B) equals the
        # lines as filed, so the book is in dollars: held, not +$1.27B.
        akam = {"slug": "mz", "history": [{"quarter": "2026Q3", "unit_fix": 1.0, "cover_total": 1273895 + 5e9, "holdings": [
            self.row("00971T101", "AKAM", 11211728, 1273895000) | {"value_as_filed": 1273895}, self.row("X", "X", 1, 5e9)]}]}
        peers = [{"slug": f"p{i}", "history": [{"quarter": "2026Q3", "total_value": 10635, "holdings": [self.row("00971T101", "AKAM", 100, 10635)]}]}
                 for i in range(3)]
        build.fix_with_consensus([akam] + peers)
        h = next(x for x in akam["history"][0]["holdings"] if x["ticker"] == "AKAM")
        self.assertEqual((h["value"], h.get("value_rescale")), (1273895, "rejected"))
        r = build.with_changes(m["history"][0] | {"holdings": [h]}, {"quarter": "2026Q2", "holdings": []})[0]
        self.assertEqual((r["change"], r["unreliable"], r["value_delta"], r["value_delta_basis"]), ("new", "both", 0, None))

    def test_options_priced_the_same_fresh_or_cached(self):
        # A refetched book carries no suspect_units yet; its options must not be benchmarked on a line a cached book
        # has flagged, nor on a debt issue filed as SH.
        build.CONSENSUS.update({("2026Q2", "22788C105"): 763.14, ("2026Q2", "Q4982L109"): 45.73,
                                ("2026Q2", "86800U302"): 29.33, ("2026Q2", "86800U500"): 51.5381})
        try:
            def opt(cusip, issuer, shares, value, pc):
                return self.row(cusip, None, shares, value) | {"issuer": issuer, "put_call": pc}

            def put_of(holdings):
                c = build.classify_options({"quarter": "2026Q2", "holdings": holdings})
                h = next(x for x in c["holdings"] if x.get("put_call"))
                return h.get("option_held"), h["option_ratio"], h["option_benchmark"]
            # Allianz 2026Q2 (0001193125-26-379716): CRWD common 58,741 sh at $190.79 (post-split) beside puts 47,300
            # at $763.14 (the June price): the puts price at every filer's common, not 4x the filing's own line.
            self.assertEqual(put_of([self.row("22788C105", None, 58741, 11206902) | {"issuer": "CROWDSTRIKE HLDGS INC"},
                                     opt("22788C105", "CROWDSTRIKE HLDGS INC", 47300, 36096522, "Put")]),
                             (None, 1.0, "filers_common"))
            # Tudor 2026Q2 (0000902664-26-003485): an IREN convertible (46270CAB5) filed as SH, 35,803,000 at $2.89,
            # under the issuer name of its IREN options: never their common line.
            self.assertEqual(put_of([self.row("46270CAB5", None, 35803000, 103492152) | {"issuer": "IREN Ltd - US"},
                                     opt("Q4982L109", "IREN Ltd - US", 725100, 33158823, "Put")]),
                             (None, 1.0, "filers_common"))
            # Tudor 2026Q2 SMCI: the convertible 86800UAB0 and the convertible preferred 86800U500 share the name; with
            # the debt line out of the price, the name is still two classes, so the preferred doesn't price the puts.
            self.assertEqual(put_of([self.row("86800UAB0", None, 65000000, 59549750) | {"issuer": "Super Micro Computer Inc - US"},
                                     self.row("86800U500", None, 1000000, 51185000) | {"issuer": "Super Micro Computer Inc - US"},
                                     opt("86800U302", "Super Micro Computer Inc - US", 100000, 2933000, "Put")]),
                             (None, 1.0, "filers_common"))
        finally:
            build.CONSENSUS.clear()

    def test_page_totals_follow_the_consensus_rescale(self):
        # Matrix Capital 2026Q1 read as $46.3B (one line, AURA x1000): the consensus step rescales the line back to
        # $46,314,000; the page's equity_value must follow, not keep the book as loaded.
        q = build.apply_weights({"quarter": "2026Q1", "unit_fix": 1.0, "cover_total": 46_314_000_000, "holdings": [
            self.row("05153U107", "AURA", 6922870, 46_314_000_000) | {"value_as_filed": 46_314_000}]})
        m = {"slug": "matrix", **{k: v for k, v in q.items() if k != "holdings"}, "holdings": q["holdings"],
             "history": [{k: v for k, v in q.items() if k != "holdings"} | {"holdings": q["holdings"]}]}
        peers = [{"slug": f"p{i}", "history": [{"quarter": "2026Q1", "total_value": 669, "holdings": [
            self.row("05153U107", "AURA", 100, 669)]}]} for i in range(3)]
        build.fix_with_consensus([m] + peers)
        self.assertEqual((m["holdings"][0]["value"], m["total_value"], m["equity_value"]),
                         (46_314_000, 46_314_000, 46_314_000))
        page = build.manager_json(m)
        self.assertEqual((page["total_value"], page["equity_value"]), (46_314_000, 46_314_000))

    def test_filer_shard_follows_the_same_unit_rule(self):
        import tempfile
        from pathlib import Path
        from ingest import enrich
        from ingest.bulk import COLUMNS, FB_COLUMNS
        old = enrich.DATA
        with tempfile.TemporaryDirectory() as d:
            enrich.DATA = data = Path(d)
            try:
                for i in range(3):  # peers: AKAM at $106.35, MCHP at $77.77
                    (data / "h" / f"p{i}").mkdir(parents=True)
                    (data / "h" / f"p{i}" / "2026Q3.json").write_text(json.dumps({"quarter": "2026Q3", "holdings": [
                        {"cusip": "00971T101", "value": 10635, "shares": 100, "put_call": None},
                        {"cusip": "595017104", "value": 7777, "shares": 100, "put_call": None}]}))
                # Mizuho Securities USA 2026Q3: its lines as filed sum to the cover; an earlier run left AKAM x1000.
                akam = ["AKAM", "AKAMAI", "COM", "00971T101", None, 11211728, 1273895, "SH"]
                mchp = ["MCHP", "MICROCHIP", "COM", "595017104", None, 18615337, 3256537, "SH"]
                big = ["X", "X", "COM", "X", None, 1, 6_000_000_000, "SH"]
                meta = {"ok": True, "cik": "0000812291", "quarter": "2026Q3", "accession": "0001062993-26-005832"}
                (data / "f").mkdir()
                (data / "f" / "0000812291.json").write_text(json.dumps(meta | {
                    "columns": list(COLUMNS), "rows": [big, akam[:6] + [1273895000, "SH"], mchp], "total_value": 7_277_151_537,
                    "cover_total": 6_000_000_000 + 1273895 + 3256537, "truncated": False}))
                (data / "fb" / "2026Q3").mkdir(parents=True)
                fb = lambda r: r + [None, None, r[6], 1.0, False]
                (data / "fb" / "2026Q3" / "0000812291.json").write_text(json.dumps(meta | {
                    "columns": list(FB_COLUMNS), "rows": [fb(big), fb(akam), fb(mchp)]}))
                self.assertEqual(enrich.fix_shards(), 1)
                s = json.loads((data / "f" / "0000812291.json").read_text())
                self.assertEqual(s["total_value"], 6_000_000_000 + 1273895 + 3256537)
                self.assertEqual(s["value_rescale_rejected"], ["00971T101", "595017104"])
                self.assertEqual(enrich.fix_shards(), 0)  # idempotent
            finally:
                enrich.DATA = old

    def test_split_applies_by_its_date_not_the_cusip_change(self):
        # Bowen Hanes DD: 2026Q2 7,000 x 26614N102 at $45.80 (pre-split, after the 1-for-3 of that quarter); 2026Q3
        # 2,731 x 26614N102 at $129.89. The prior is 2,333 post-split shares: added ~+398, not trimmed -4,269.
        build._LINKS = {"26614N102": {"old": "26614N102", "new": "26614N201", "ratio": 0.333333, "units_basis": "split",
                                      "basis": "sec_13f_list"}}
        build.SPLITS["26614N201"] = {"2026Q2": 1 / 3}
        try:
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("26614N102", "DD", 2731, 354_729)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("26614N102", "DD", 7000, 320_600)]})[0]
            self.assertEqual((r["change"], round(r["share_change"]), r["split"]["ratio"]), ("added", 398, 1 / 3))
            self.assertAlmostEqual(r["value_delta"], (2731 - 7000 / 3) * 354_729 / 2731, delta=1)
            # A filer already in post-split units both quarters is left alone.
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("26614N102", "DD", 2731, 354_729)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("26614N102", "DD", 2333, 320_600)]})[0]
            self.assertEqual((r["change"], r["share_change"], r.get("split")), ("added", 398, None))
        finally:
            build.SPLITS.pop("26614N201", None)

    def test_prior_note_line_priced_like_the_stock_counts_as_shares(self):
        build.CONSENSUS.update({("2026Q2", "30231G102"): 150.0})
        try:
            # Sprott XOM: 2026Q2 157,390 of 30231G102 filed PRN at $136.6 a unit, 2026Q3 266,599 SH: added +109,209.
            prn = self.row("30231G102", "XOM", 0, 21_500_000) | {"shares_type": "PRN", "principal_amount": 157390}
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("30231G102", "XOM", 266599, 43_389_065)]},
                                   {"quarter": "2026Q2", "holdings": [prn]})
            self.assertEqual([(x["change"], x["prev_shares"], x["share_change"]) for x in r], [("added", 157390, 109209)])
            # A note priced like a note (par $100 against a $150 stock... at $1 a unit) is a different security:
            # the share line is new and the note exited, consistently.
            note = prn | {"value": 157_390}
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("30231G102", "XOM", 266599, 43_389_065)]},
                                   {"quarter": "2026Q2", "holdings": [note]})
            self.assertEqual(sorted((x["change"], x["prev_shares"]) for x in r), [("exited", 0), ("new", 0)])
        finally:
            build.CONSENSUS.clear()

    def test_mistyped_class_is_one_position_and_real_classes_switch(self):
        build.CONSENSUS.update({("2026Q2", "68389X105"): 146.55, ("2026Q2", "68389X204"): 44.95,
                                ("2026Q3", "68389X105"): 137.3, ("2026Q3", "68389X204"): 44.24,
                                ("2026Q2", "02079K305"): 357.37, ("2026Q2", "02079K107"): 353.33,
                                ("2026Q3", "02079K305"): 344.08, ("2026Q3", "02079K107"): 340.74})
        try:
            # Mizuho Securities USA: Q2/A 68389X204 132,845 sh $19.5M ($146.8, ORCL common's price); Q3 68389X105
            # 165,927 sh $21.0M. One Oracle position, added ~33K shares, not NEW plus an exit.
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("68389X105", "ORCL", 165927, 21_000_000)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("68389X204", "ORCL", 132845, 19_500_000)]})
            self.assertEqual([(x["change"], x["share_change"], x["prev_cusip"], x["cusip_mismatch"]["mistyped"],
                               x.get("unreliable")) for x in r], [("added", 33082, "68389X204", "68389X204", None)])
            # The merge is shown, never silent (lead, Nov 11): the misfiled CUSIP, its filed price and the matched one.
            self.assertEqual([(x["cusip_pair"], x["filed_cusip"], x["filed_price"], x["matched_cusip"]) for x in r],
                             [("merged_misfiled", "68389X204", round(19_500_000 / 132845, 4), "68389X105")])
            self.assertEqual(r[0]["shares_basis"], "as_filed")
            # Priced 1.3x common (outside the 0.8-1.25 band): never compared, both lines held as different securities.
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("68389X105", "ORCL", 165927, 21_000_000)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("68389X204", "ORCL", 132845, 132845 * 190.5)]})
            self.assertEqual(sorted((x["change"], x["cusip_pair"], x["suspect_reason"], x["value_delta"]) for x in r),
                             [("exited", "different_security", "different_security", 0),
                              ("new", "different_security", "different_security", 0)])
            # GOOGL -> GOOG, each priced at its own median: exit plus new, both class_switch.
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("02079K107", "GOOG", 1000, 340_740)]},
                                   {"quarter": "2026Q2", "holdings": [self.row("02079K305", "GOOGL", 1000, 357_370)]})
            self.assertEqual(sorted((x["change"], x.get("class_switch")) for x in r), [("exited", True), ("new", True)])
        finally:
            build.CONSENSUS.clear()

    def test_held_line_names_its_reason(self):
        # Aware Super XOM 2026Q3 (0002012816-26-000017): new 42,807 sh for $79,377,569 ($1,854, 11.4x the median).
        build.CONSENSUS.update({("2026Q3", "30233Q108"): 162.75})
        try:
            r = build.with_changes({"quarter": "2026Q3", "holdings": [self.row("30233Q108", "XOM", 42807, 79_377_569)]},
                                   {"quarter": "2026Q2", "holdings": []})[0]
            self.assertEqual((r["change"], r["suspect_reason"], r["unreliable"], r["value_delta"], r["value_delta_basis"]),
                             ("new", "cross_filer", "both", 0, None))
        finally:
            build.CONSENSUS.clear()

    def test_lines_are_price_checked_before_they_are_summed(self):
        build.SPLITS["09857L108"] = {"2026Q2": 25.0}
        build.CONSENSUS.update({("2026Q1", "79466L302"): 186.67, ("2026Q2", "79466L302"): 156.66,
                                ("2026Q1", "09857L108"): 4210.32, ("2026Q2", "09857L108"): 178.24})
        try:
            # Crosslink 2026Q2 (0001104329-26-000015): two CRM-CUSIP lines; the $4.44 one isn't CRM. It is held on its
            # own and the position is the clean line: 136,035 -> 135,175 sh, trimmed -860, not "added" 2.2M shares.
            got = build.check_lines([(135175, 21176516), (2212795, 9824810)], "79466L302", "2026Q2")
            self.assertEqual((got["shares"], got["value"], [x["shares"] for x in got["held_lines"]]),
                             (135175, 21176516, [2212795]))
            cur = self.row("79466L302", "CRM", got["shares"], got["value"]) | {"held_lines": got["held_lines"], "lines": 2}
            r = build.with_changes({"quarter": "2026Q2", "holdings": [cur]},
                                   {"quarter": "2026Q1", "holdings": [self.row("79466L302", "CRM", 136035, 25393653)]})[0]
            self.assertEqual((r["change"], r["share_change"], r.get("unreliable")), ("trimmed", -860, None))
            # The held line stays in the filed total, out of the counted one.
            self.assertEqual(build.apply_weights({"holdings": [cur]})["total_value"], 21176516 + 9824810)
            self.assertEqual(build.counted([r])[0], 21176516)
            self.assertAlmostEqual(r["value_delta"], -860 * 21176516 / 135175, delta=1)
            # Summed before the check (a stored quarter not refetched yet): priced between scales, so both, not shares.
            summed = self.row("79466L302", "CRM", 2347970, 31001326) | {"lines": 2}
            r = build.with_changes({"quarter": "2026Q2", "holdings": [summed]},
                                   {"quarter": "2026Q1", "holdings": [self.row("79466L302", "CRM", 136035, 25393653)]})[0]
            self.assertEqual((r["unreliable"], r["change"], r["value_delta"]), ("both", None, 0))
            # Allianz 2026Q1 (0001193125-26-216255): 15,736 sh at $4,210 (pre-split) beside 45,199 + 20 sh at $168
            # (post-split): units mixed, so x25 on the sum is wrong: both, never "added +637,092".
            self.assertEqual(build.check_lines([(15736, 66250000), (45199, 7593432), (20, 3360)], "09857L108", "2026Q1"),
                             {"mixed_scale": True})
            prior = self.row("09857L108", "BKNG", 60955, 74056328) | {"mixed_scale": True, "lines": 3}
            a = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 2188767, 390125830)]},
                                   {"quarter": "2026Q1", "holdings": [prior]})[0]
            self.assertEqual((a["suspect_reason"], a["unreliable"], a["change"], a["value_delta"]), ("mixed_scale", "both", None, 0))
            # The same prior read back without the flag (summed, priced between the scales) is both too.
            a = build.with_changes({"quarter": "2026Q2", "holdings": [self.row("09857L108", "BKNG", 2188767, 390125830)]},
                                   {"quarter": "2026Q1", "holdings": [self.row("09857L108", "BKNG", 60955, 74056328)]})[0]
            self.assertEqual((a["unreliable"], a["change"]), ("both", None))
            # A stored quarter summed before the check is refetched once; a checked one is not.
            q = {"quarter": "2026Q2", "holdings": [summed]}
            self.assertTrue(build.needs_line_check(q))
            self.assertFalse(build.needs_line_check(q | {"lines_checked": True}))
        finally:
            build.CONSENSUS.clear()
            build.SPLITS.pop("09857L108", None)

    def test_linked_prior_under_one_share_is_kept(self):
        # DZ Bank DD 2026Q1: 1 share, 1-for-3 into 26614N201: the prior is 0.3333, never 0 (which read as new).
        self.assertEqual(build.compact_row({"prev_shares": 1 / 3, "shares": 2.0})["prev_shares"], 0.3333)
        self.assertEqual(build.compact_row({"prev_shares": 22778297.4})["prev_shares"], 22778297)


class HedgeFlowTest(unittest.TestCase):
    def test_hedge_fund_flow_counts_only_hedge_funds_that_filed_both_quarters(self):
        import json, tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        row = lambda sh, ps, v, pv, ch: {"cusip": "123456101", "ticker": "XYZ", "title": "COM", "put_call": None,
                                         "shares_type": "SH", "shares": sh, "prev_shares": ps, "value": v,
                                         "prev_value": pv, "change": ch, "value_delta": v - pv, "share_change": sh - ps}
        latest = {"A": [row(100, 0, 1000, 0, "new")],          # hedge fund, filed Q3: new
                  "B": [row(20, 50, 200, 500, "trimmed")],     # hedge fund, filed Q3: trimmed
                  "C": [row(30, 30, 300, 300, "unchanged")],   # hedge fund, Q3 not filed yet (latest is Q2)
                  "D": [row(900, 0, 9000, 0, "new")]}          # long-only: not in the lens
        types = {k: {"type": "hedge_fund"} for k in "ABC"} | {"D": {"type": "long_only"}}
        shards = [{"cik": k, "quarter": "2026Q2" if k == "C" else "2026Q3", "name": k} for k in "ABCD"]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.multiple(moves, DATA=Path(d), LATEST=latest, PERIOD={}, FILING={}, SECS={},
                                    EQUITY={"A": 2000, "B": 1000, "C": 600, "D": 10_000}):
            moves.write_hedge_flow(shards, types, {})
            doc = json.loads((Path(d) / "hedge_flow.json").read_text())
        q3 = doc["periods"][0]
        x = q3["stocks"]["XYZ"]
        self.assertEqual((q3["quarter"], q3["funds_filed"]), ("2026Q3", 2))
        self.assertEqual((x["buyers"], x["sellers"], x["breadth"], x["new_count"], x["exited_count"]), (1, 1, 0, 1, 0))
        self.assertEqual((x["holders"], x["holders_prev"], x["holder_change"]), (2, 1, 1))
        self.assertEqual(x["filed_of_prev_holders"], [1, 2])  # B filed; C held it in Q2 and has not filed Q3
        self.assertEqual((x["bought_usd"], x["sold_usd"], x["net_usd"], x["gross_usd"]), (1000, -300, 700, 1300))
        self.assertEqual(x["median_pct_of_book"], 0.35)  # A 1000/2000, B 200/1000
        self.assertIn("XYZ", q3["lists"]["holder_change_up"])


class OlderQuarterChangesTest(unittest.TestCase):
    def test_earlier_quarters_get_changes_and_the_oldest_uses_the_prior_store(self):
        # LSV-like: books for 2026Q1 and 2026Q2 stored, latest 13F is 2026Q3; 2025Q4 only in the prior store.
        import gzip, tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        cols = ["ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type"]
        bk = lambda q, acc, rows: {"ok": True, "cik": "0000000001", "quarter": q, "accession": acc, "columns": cols,
                                   "rows": [[None, c, "COM", c, None, sh, v, "SH"] for c, sh, v in rows]}
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            for q, acc, rows in (("2026Q1", "q1", [("624756102", 150, 1500), ("BBBBBB101", 10, 100)]),
                                 ("2026Q2", "q2", [("624756102", 120, 1200)])):
                (data / "fb" / q).mkdir(parents=True)
                (data / "fb" / q / "0000000001.json").write_text(json.dumps(bk(q, acc, rows)))
            (data / "fb" / "_prior").mkdir()
            (data / "fb" / "_prior" / "2025Q4.json.gz").write_bytes(gzip.compress(json.dumps(
                {"0000000001": bk("2025Q4", "q0", [("624756102", 100, 1000), ("CCCCCC101", 5, 50)])}).encode()))
            per = {}
            with mock.patch.multiple(moves, DATA=data, PRIOR=data / "fb" / "_prior", CONS={}, SECS={}, ACCEPTED={},
                                     HQ_MIN_BOOKS=1):
                n = moves.older_changes([{"cik": "0000000001", "quarter": "2026Q3"}], {}, per, lambda c, rec, r: r["change"])
                q1 = json.loads((data / "fq" / "2026Q1" / "0000000001.json").read_text())
                q2 = json.loads((data / "fq" / "2026Q2" / "0000000001.json").read_text())
                self.assertFalse((data / "fq" / "2025Q4").exists())  # the prior is never a served book
        rows = lambda b: {r[b["columns"].index("cusip")]: dict(zip(b["columns"], r)) for r in b["rows"]}
        self.assertEqual(n, 2)
        self.assertEqual((q1["prev_quarter"], q2["prev_quarter"]), ("2025Q4", "2026Q1"))
        r1 = rows(q1)
        self.assertEqual((r1["624756102"]["change"], r1["624756102"]["prev_shares"]), ("added", 100))
        self.assertEqual((r1["BBBBBB101"]["change"], r1["CCCCCC101"]["change"]), ("new", "exited"))
        self.assertEqual(rows(q2)["BBBBBB101"]["change"], "exited")  # Q2 against stored Q1, not the prior store
        self.assertEqual(sorted(per), ["2026Q1", "2026Q2"])


class MovesMemoryTest(unittest.TestCase):
    """Dec 6: N1's moves.py passed the 18 GB guard. A 7-book straggler folder (fb/2024Q1) was taken as the oldest
    quarter, which loaded SEC's whole 2023Q4 set as its prior and left 2024Q4 without one; and every quarter's change
    rows sat in RAM."""

    def test_a_straggler_folder_is_not_the_oldest_quarter(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        cols = ["ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type"]
        bk = lambda cik, q, rows: {"ok": True, "cik": cik, "quarter": q, "accession": f"{cik}-{q}", "columns": cols,
                                   "rows": [[None, c, "COM", c, None, sh, v, "SH"] for c, sh, v in rows]}
        x = "0000000001"
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            for q, n in (("2024Q1", 7), ("2024Q4", 12), ("2025Q1", 12)):
                (data / "fb" / q).mkdir(parents=True)
                for i in range(2, n + 1):  # other filers, each with its latest book here
                    cik = f"{i:010d}" if q != "2024Q1" else f"9{i:09d}"
                    (data / "fb" / q / f"{cik}.json").write_text(json.dumps(bk(cik, q, [("AAAAAA101", 1, 10)])))
            # X files every quarter (2024Q1 too, so the old rule needed a prior for that straggler); latest is 2025Q2.
            for q, sh in (("2024Q1", 50), ("2024Q4", 120), ("2025Q1", 150)):
                (data / "fb" / q / f"{x}.json").write_text(json.dumps(bk(x, q, [("624756102", sh, sh * 10)])))
            asked = []

            def prior(q):
                asked.append(q)
                return {x: bk(x, q, [("624756102", 100, 1000)])} if q == "2024Q3" else {}
            shards = [{"cik": x, "quarter": "2025Q2"}] + [{"cik": f"{i:010d}", "quarter": "2025Q1"} for i in range(2, 13)]
            with mock.patch.multiple(moves, DATA=data, PRIOR=data / "fb" / "_prior", CONS={}, SECS={}, ACCEPTED={},
                                     HQ_MIN_BOOKS=10, prior_books=prior):
                moves.older_changes(shards, {}, {}, lambda c, rec, r: r["change"])
                q4 = json.loads((data / "fq" / "2024Q4" / f"{x}.json").read_text())
                self.assertFalse((data / "fq" / "2024Q1").exists())
        self.assertEqual(asked, ["2024Q3"])  # never 2023Q4
        self.assertEqual(q4["prev_quarter"], "2024Q3")
        row = dict(zip(q4["columns"], q4["rows"][0]))
        self.assertEqual((row["change"], row["prev_shares"]), ("added", 100))

    def test_spilled_rows_write_the_same_changes_and_parity(self):
        import contextlib, io, tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        n = len(moves.CHANGE_COLUMNS)

        def row(i, q):
            r = [None] * n
            r[0], r[5], r[8], r[9] = f"{i % 7:010d}", f"{['037833', '594918', '30233Q'][i % 3]}10{i % 2}", None, \
                ["new", "added", "trimmed", "exited"][i % 4]
            r[13], r[14], r[17] = i * 1000, (i - 40) * 137.5 if i % 5 else None, {"q": q, "i": i} if i % 9 == 0 else "x"
            r[19], r[21] = (["A", 1, None, 2.5] if i % 11 == 0 else None), 1 / (i + 3)
            return r
        rows = [(q, row(i, q)) for i in range(90) for q in ("2025Q4", "2026Q2", "2026Q3")]
        hlq = {f"{i:010d}": q for i, q in zip(range(7), ["2026Q3", "2026Q2"] * 4)}
        counted = {(f"{i % 7:010d}", f"{c}10{j}"): (1, "x", "y") for i in range(7) for c in ("037833", "594918", "30233Q")
                   for j in (0, 1)}
        outs = []
        with tempfile.TemporaryDirectory() as d:
            for kind in ("memory", "disk"):
                data = Path(d) / kind
                with mock.patch.multiple(moves, DATA=data, HLQ=hlq, COUNTED=counted, REPRICED={},
                                         NETQ={"037833": {"2026Q3": 5.0}, "594918": {"2026Q2": 1.0}},
                                         NETS={"037833": ("2026Q3", 5.0), "30233Q": ("2026Q2", 7.0)}), \
                        mock.patch.object(moves.SpillRows, "FLUSH", 7):
                    per = {} if kind == "memory" else moves.SpillRows(data / ".spill" / "changes")
                    for q, r in rows[:200]:
                        per.setdefault(q, []).append(list(r))
                    for q in per:  # main()'s redo: a filer's rows replaced after hl/
                        moves.keep_rows(per, q, lambda r: r[0] != "0000000003")
                    for q, r in rows[200:]:
                        per.setdefault(q, []).append(list(r))
                    gate = moves.parity_gate(per)
                    moves.write_changes(per)
                    log = io.StringIO()
                    with contextlib.redirect_stdout(log):
                        moves.net_parity(per)
                    files = {p.name: p.read_bytes() for p in sorted((data / "changes").glob("*.json"))}
                    outs.append((gate, files, log.getvalue()))
                    if kind == "disk":
                        self.assertGreater(len(list((data / ".spill" / "changes").glob("*.gz"))), 0)
        self.assertEqual(sorted(outs[0][1]), ["2025Q4.json", "2026Q2.json", "2026Q3.json"])
        self.assertTrue(outs[0][0])  # the fixture's gate has issuers off, so a wrong sum would show
        self.assertEqual(outs[1], outs[0])

    def test_changes_keep_the_full_sort_on_ties(self):
        """write_changes keeps the CHANGES_MAX largest rows with a running top-k (lead, Dec 7): it must write exactly what
        the old stable full sort wrote, ties included. Equal |value_delta| in two quarters, across the cutoff, in an
        input order unlike any field's order, so a heap that breaks ties another way writes other rows."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        n = len(moves.CHANGE_COLUMNS)
        deltas = [500, -300, 300, 300, -300, 300, 100, -300, 300, 50, None, -300]  # five tie at 300 around the cutoff of 4

        def row(i, q, d):
            r = [None] * n
            r[0], r[5], r[9], r[13], r[14] = f"{(7 * i) % 12:010d}", f"{i:06d}100", "added", 300 if d is None else 9, d
            r[15] = f"{q}-{i}"
            return r
        rows = {q: [row(i, q, d) for i, d in enumerate(deltas if q == "2026Q3" else deltas[::-1])] for q in ("2026Q2", "2026Q3")}
        key = lambda r: -abs(r[14] if r[14] is not None else (r[13] or 0))
        expected = {q: sorted(rs, key=key)[:4] for q, rs in rows.items()}  # the old write_changes: stable sort, then cut
        for q in expected:
            self.assertEqual(sum(abs(r[14] or r[13]) == 300 for r in expected[q]), 3)  # the cut falls inside the tie
        with tempfile.TemporaryDirectory() as d:
            for kind in ("memory", "disk"):
                data = Path(d) / kind
                with mock.patch.multiple(moves, DATA=data, CHANGES_MAX=4), mock.patch.object(moves.SpillRows, "FLUSH", 3):
                    per = {} if kind == "memory" else moves.SpillRows(data / ".spill" / "changes")
                    for q, rs in rows.items():
                        for r in rs:
                            per.setdefault(q, []).append(list(r))
                    moves.write_changes(per)
                for q in rows:
                    got = json.loads((data / "changes" / f"{q}.json").read_text())
                    self.assertEqual((got["rows"], got["rows_total"], got["rows_kept"]), (expected[q], 12, 4), (kind, q))

    def test_staged_holder_files_match_the_in_memory_path(self):
        """Dec 6 measurement: write_holders held every hl/ and hlf/ body in RAM until its gate passed (8 GB to past
        16 GB). Staged on disk, hl/, hlf/ and hlc/ must be byte-identical to holding them in memory, with filers whose
        latest books are three different quarters and issuers held across them (share classes, so hlc/ is written)."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        line = lambda cusip, t, sh, ps, v, pv, ch: {"cusip": cusip, "ticker": t, "title": "CL A" if t.endswith("A") else "COM",
                                                    "put_call": None, "shares_type": "SH", "shares": sh, "prev_shares": ps,
                                                    "value": v, "prev_value": pv, "change": ch, "value_delta_basis": "trade",
                                                    "value_delta": (sh - ps) * v / sh if sh else -pv}
        brk = lambda a, b: [line("084670108", "BRK.A", a, a - 10, a * 747005, (a - 10) * 700000, "added"),
                            line("084670702", "BRK.B", b, b + 100, b * 497.95, (b + 100) * 466.0, "trimmed")
                            | {"title": "CL B"}]
        books = {  # cik: (latest quarter, lines)
            "0000000001": ("2026Q3", brk(700, 9000) + [line("02079K305", "GOOGL", 1000, 900, 344080, 300000, "added")]),
            "0000000002": ("2026Q2", brk(300, 4000) + [line("02079K107", "GOOG", 500, 800, 170370, 270000, "trimmed")]),
            "0000000003": ("2026Q1", brk(50, 0) + [line("02079K305", "GOOGL", 0, 200, 0, 60000, "exited"),
                                                    line("594918104", "MSFT", 1200, 1000, 1200 * 517.0, 1000 * 495.0, "added")]),
        }

        class InMemory:  # the old path: every body held until the gate, then written
            def __init__(self, folder):
                self.files = []

            def add(self, path, body):
                self.files.append((path, body))

            def commit(self):
                for path, body in self.files:
                    moves.write(path, body)

            def discard(self):
                self.files = []

        outs = []
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING))
        try:
            for staged in (None, InMemory):
                with tempfile.TemporaryDirectory() as d:
                    moves.DATA = Path(d)
                    moves.LATEST.clear()
                    moves.LATEST.update({c: rows for c, (_, rows) in books.items()})
                    moves.PERIOD.update({c: q for c, (q, _) in books.items()})
                    shards = [{"cik": c, "name": c, "quarter": q, "accession": f"x-{c}", "filing_date": "2026-11-10"}
                              for c, (q, _) in books.items()]
                    with mock.patch.object(moves, "StagedFiles", staged) if staged else mock.patch.object(moves, "DATA", Path(d)), \
                            mock.patch.object(moves, "sec_mf_tickers", lambda: set()):  # no SEC request from a test
                        moves.write_holders(shards, {}, {}, {})
                    files = {str(p.relative_to(d)): p.read_bytes() for t in ("hl", "hlf", "hlc")
                             for p in sorted((Path(d) / t).rglob("*.json"))}
                    self.assertFalse((Path(d) / ".spill" / "holders").exists())  # staging cleaned up
                    outs.append(files)
        finally:
            moves.DATA = saved[0]
            for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING), saved[1:]):
                g.clear()
                g.update(v)
        staged_files, memory_files = outs
        self.assertTrue(any(k.startswith("hlc/") for k in staged_files))
        # The rows each holder file must carry, counted from the fixture: a dropped row fails here as well as below.
        brk_rows = json.loads(staged_files["hlf/084670.json"])
        self.assertEqual(sorted(r[0] for r in brk_rows["rows"]), sorted(books))
        self.assertEqual({dict(zip(brk_rows["columns"], r))["period"] for r in brk_rows["rows"]}, {"2026Q1", "2026Q2", "2026Q3"})
        self.assertEqual(len(json.loads(staged_files["hlf/02079K.json"])["rows"]), 3)
        self.assertEqual(staged_files, memory_files)

    def test_released_holder_tables_leave_the_later_steps_unchanged(self):
        """Dec 6 measurement: write_holders' tables stayed in memory through parity_gate. release_holder_tables frees
        only what the later steps don't read: parity_gate, write_changes and net_parity give the same output after it."""
        import contextlib, io, tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import moves
        line = lambda cusip, t, sh, ps, v, pv, ch: {"cusip": cusip, "ticker": t, "title": "CL A" if t.endswith("A") else "COM",
                                                    "put_call": None, "shares_type": "SH", "shares": sh, "prev_shares": ps,
                                                    "value": v, "prev_value": pv, "change": ch, "value_delta_basis": "trade",
                                                    "value_delta": (sh - ps) * v / sh if sh else -pv}
        books = {
            "0000000001": ("2026Q3", [line("084670108", "BRK.A", 700, 690, 700 * 747005, 690 * 700000, "added"),
                                      line("084670702", "BRK.B", 9000, 9100, 9000 * 497.95, 9100 * 466.0, "trimmed") | {"title": "CL B"},
                                      line("02079K305", "GOOGL", 1000, 900, 344080, 300000, "added")]),
            "0000000002": ("2026Q2", [line("084670702", "BRK.B", 4000, 4100, 4000 * 497.95, 4100 * 466.0, "trimmed") | {"title": "CL B"},
                                      line("02079K107", "GOOG", 500, 800, 170370, 270000, "trimmed")]),
            "0000000003": ("2026Q1", [line("594918104", "MSFT", 1200, 1000, 1200 * 517.0, 1000 * 495.0, "added")]),
        }
        n = len(moves.CHANGE_COLUMNS)

        def change_row(cik, r):
            row = [None] * n
            row[0], row[5], row[8], row[9], row[13], row[14] = cik, r["cusip"], None, r["change"], round(r["value"]), \
                round(r["value_delta"])
            return row

        def later_steps(data):
            per = {}
            for cik, (q, rows) in books.items():
                for r in rows:
                    per.setdefault(q, []).append(change_row(cik, r))
            per["2026Q3"][-1][14] += 1000  # one issuer off, so the gate's result depends on NETQ, HLQ and COUNTED
            gate = moves.parity_gate(per)
            moves.write_changes(per)
            log = io.StringIO()
            with contextlib.redirect_stdout(log):
                moves.net_parity(per)
            return gate, {p.name: p.read_bytes() for p in sorted((data / "changes").glob("*.json"))}, log.getvalue()

        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING))
        try:
            with tempfile.TemporaryDirectory() as d:
                data = Path(d)
                moves.DATA = data
                moves.LATEST.clear()
                moves.LATEST.update({c: rows for c, (_, rows) in books.items()})
                moves.PERIOD.update({c: q for c, (q, _) in books.items()})
                shards = [{"cik": c, "name": c, "quarter": q, "accession": f"x-{c}", "filing_date": "2026-11-10"}
                          for c, (q, _) in books.items()]
                with mock.patch.object(moves, "sec_mf_tickers", lambda: set()):
                    moves.write_holders(shards, {}, {}, {})
                self.assertTrue(moves.CLS and moves.COUNTED and moves.NETQ)
                before = later_steps(data)
                with mock.patch.object(moves, "COUNTED", {}):  # the comparison sees a table these steps do read
                    self.assertNotEqual(later_steps(data)[0], before[0])
                moves.release_holder_tables()
                self.assertFalse(moves.CLS or moves.LINES or moves.BASIS or moves.SPLIT or moves.PAIRS or moves.FUNDS_NOW)
                after = later_steps(data)
        finally:
            moves.DATA = saved[0]
            for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING), saved[1:]):
                g.clear()
                g.update(v)
        self.assertEqual(sorted(before[1]), ["2026Q1.json", "2026Q2.json", "2026Q3.json"])
        self.assertEqual([g[0] for g in before[0]], ["02079K"])
        self.assertEqual(after, before)


class BulkExportTest(unittest.TestCase):
    def test_bulk_rows_are_the_rows_v1_serves(self):
        # Nov 11: bulk read the plain fb/ book; /v1 serves fq/ (Regions 78468R622 filed $1, served $1,000; exited lines).
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import export
        with tempfile.TemporaryDirectory() as d:
            data = Path(d)
            cols = ["cusip", "shares", "value", "change", "source_accession", "value_as_filed", "value_scale",
                    "value_adjusted", "suspect_units", "suspect_units_basis"]
            for folder, rows in (("fb", [["78468R622", 10, 1, None, None, 1, None, None, None, None]]),
                                 ("fq", [["78468R622", 10, 1000, "added", "0001281761-26-000010", 1, 1000.0, True,
                                          False, "filers"],
                                         ["111111111", 0, 0, "exited", "0001281761-26-000010", None, None, None,
                                          None, None]])):
                (data / folder / "2026Q3").mkdir(parents=True)
                (data / folder / "2026Q3" / "0001281761.json").write_text(json.dumps(
                    {"ok": True, "cik": "0001281761", "accession": "0001281761-26-000010", "columns": cols, "rows": rows}))
            with mock.patch.object(export, "DATA", data):
                got = [(r[6], r[13], r[17], r[18]) + tuple(r[21:28]) for r in export.rows("2026Q3")]
                self.assertEqual({r[29] for r in export.rows("2026Q3")}, {"0001281761-26-000010"})
        self.assertEqual(got, [("78468R622", 1000, "added", "holding", 1000, 1, "true", "false", "false", "filers", ""),
                               ("111111111", 0, "exited", "exited", "", "", "", "false", "", "", "")])
        self.assertEqual(export.HEADER[17:], ("change", "row_type", "prev_shares", "prev_value", "value_scale",
                                              "value_as_filed", "value_adjusted", "zero_value", "suspect_units",
                                              "suspect_units_basis", "suspect_reason", "prev_cusip",
                                              "original_accession"))

    def test_exited_rows_are_typed_and_hold_the_old_position_in_prev(self):
        prev = {"quarter": "2026Q2", "holdings": [{"cusip": "111111111", "issuer": "A", "title": "COM", "ticker": "A",
                                                    "value": 5e6, "shares": 1e5, "put_call": None, "shares_type": "SH"}]}
        rows = build.with_changes({"quarter": "2026Q3", "holdings": []}, prev)
        self.assertEqual([(r["row_type"], r["shares"], r["value"], r["prev_shares"], r["prev_value"]) for r in rows],
                         [("exited", 0, 0, 1e5, 5e6)])


class ShareClassHoldersTest(unittest.TestCase):
    def test_each_class_trades_at_its_own_price(self):
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        line = lambda cusip, t, sh, ps, v, pv, ch: {"cusip": cusip, "ticker": t, "title": "CL A" if t.endswith("A") else "COM",
                                                    "put_call": None, "shares_type": "SH", "shares": sh, "prev_shares": ps,
                                                    "value": v, "prev_value": pv, "change": ch,
                                                    "value_delta": (sh - ps) * v / sh if sh else -pv, "value_delta_basis": "trade"}
        # FMR 2026Q3 BRK: A 6,959 sh at $747,005 (prior 14,533), B 9,597,287 at $497.95 (prior 10,400,007).
        brk = [line("084670108", "BRK.A", 6959, 14533, 6959 * 747005, 14533 * 700000, "trimmed"),
               line("084670702", "BRK.B", 9597287, 10400007, 9597287 * 497.95, 10400007 * 466.0, "trimmed")]
        goog = [line("02079K305", "GOOGL", 1000, 900, 344080, 300000, "added"),
                line("02079K107", "GOOG", 500, 800, 170370, 270000, "trimmed")]
        xom = [line("99999X102", "XOM", 0, 1000, 0, 110000, "exited"), line("99999X201", "XOM", 1100, 0, 125000, 0, "new")]
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING))
        with tempfile.TemporaryDirectory() as d:
            moves.DATA = P(d)
            try:
                moves.LATEST.clear()
                moves.LATEST.update({"0000315066": brk + goog, "0000000002": xom})
                moves.PERIOD.update({"0000315066": "2026Q3", "0000000002": "2026Q3"})
                shards = [{"cik": c, "name": c, "quarter": "2026Q3", "accession": "x", "filing_date": "2026-11-10"}
                          for c in ("0000315066", "0000000002")]
                moves.write_holders(shards, {}, {}, {})
                row = lambda code, cik: (lambda b: dict(zip(b["columns"], next(r for r in b["rows"] if r[0] == cik))))(
                    json.loads((P(d) / "hlf" / f"{code}.json").read_text()))
                b = row("084670", "0000315066")
                self.assertAlmostEqual(b["value_delta"], -7574 * 747005 - 802720 * 497.95, delta=2)  # ~-$6.06B
                self.assertEqual((b["change"], b["shares_unit"], b["shares"], b["cusip"], b["issuer_cusip6"], b["net_direction"]),
                                 ("trimmed", "BRK.B", 6959 * 1500 + 9597287, None, "084670", "sell"))
                self.assertEqual([(c["ticker"], c["change"]) for c in b["classes"]], [("BRK.A", "trimmed"), ("BRK.B", "trimmed")])
                self.assertEqual(b["shares_ratio"], {"084670108": 1500.0, "084670702": 1.0})
                self.assertEqual(b["shares_basis"], "converted")
                g = row("02079K", "0000315066")  # no conversion ratio: shares null, the classes carry the counts
                # GOOGL bought, GOOG sold: mixed, the dollar sum's sign in net_direction; no summed share counts
                self.assertEqual((g["shares"], g["prev_shares"], g["shares_unit"], g["change"], g["net_direction"]),
                                 (None, None, None, "mixed", "sell"))
                self.assertIsNone(g["shares_basis"])
                self.assertAlmostEqual(g["value_delta"], 100 * 344.08 - 300 * 340.74, delta=2)
                # An unchanged class whose line still carries a value_delta (gene's fb/ copy of an older build): no trade.
                moves.LATEST["0000000003"] = [line("46429B101", "AAA", 100, 100, 1000, 900, "unchanged") | {"value_delta": 55},
                                              line("46429B200", "BBB", 50, 40, 600, 400, "added")]
                moves.PERIOD["0000000003"] = "2026Q3"
                moves.write_holders(shards + [{"cik": "0000000003", "name": "z", "quarter": "2026Q3"}], {}, {}, {})
                z = row("46429B", "0000000003")
                self.assertEqual((z["change"], z["value_delta"], z["unreliable"]), ("added", 120, None))
                x = row("99999X", "0000000002")  # an unlinked exit beside a new line: one position, net shares
                # Over the class-sum ceiling the index is not rewritten: the live hl/ stays, gate.py fails the run.
                before = (P(d) / "hlf" / "084670.json").read_text()
                moves.CLASS_SUM_MAX, saved_max = -1, moves.CLASS_SUM_MAX
                try:
                    moves.LATEST.pop("0000000003")
                    moves.LATEST["0000315066"] = brk[:1] + goog
                    moves.write_holders(shards, {}, {}, {})
                finally:
                    moves.CLASS_SUM_MAX = saved_max
                self.assertEqual((P(d) / "hlf" / "084670.json").read_text(), before)
                self.assertTrue((P(d) / "holders_refused.json").exists())
                self.assertEqual((x["change"], x["classes"], x["shares"], x["value_delta_basis"]), ("added", None, 1100, "net_shares_repriced"))
                self.assertAlmostEqual(x["value_delta"], 100 * 125000 / 1100, delta=1)
            finally:
                moves.DATA = saved[0]
                for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING), saved[1:]):
                    g.clear()
                    g.update(v)


    def test_held_classes_never_reach_net(self):
        import tempfile
        from pathlib import Path as P
        from ingest import moves
        line = lambda cusip, t, sh, ps, v, pv, ch: {"cusip": cusip, "ticker": t, "title": "COM", "put_call": None,
                                                    "shares_type": "SH", "shares": sh, "prev_shares": ps, "value": v,
                                                    "prev_value": pv, "change": ch, "value_delta_basis": "trade",
                                                    "value_delta": (sh - ps) * v / sh if sh else -pv}
        books = {
            # McMill Wealth: Q2 13F-HR/A swapped BRK's CUSIPs (A 6,522 sh at $500, B 3 sh at $748K); Q3 is right.
            # Titles as filed (0002056447-26-000004): "Equity", the class only in the issuer name.
            "0002056447": [line("084670108", "BRK.A", 3, 6522, 3 * 747005, 3263544, "trimmed")
                           | {"title": "Equity", "issuer": "BERKSHIRE HATHAWAY INC DCLASS A"},
                           line("084670702", "BRK.B", 6672, 3, 6672 * 497.95, 2246550, "added")
                           | {"title": "Equity", "issuer": "BERKSHIRE HATHAWAY CLASS B"}],
            # Trivest MSFT: common plus a call-style CUSIP filed with no putCall: the option line is held, not a class.
            "0000929638": [line("594918104", "MSFT", 1200, 1000, 1200 * 517.0, 1000 * 495.0, "added"),
                           line("594918904", "MSFT", 98000, 0, 50264200, 0, "new")],
            # Boreal Capital: sleeves filed at 0 shares with value beside a priced class, both quarters.
            "0002080094": [line("46429B689", "A", 160, 160, 14034, 13000, "unchanged"),
                           line("46429B747", "B", 0, 0, 20432, 19000, "exited") | {"value_delta": 20432}],
            # Morgan Stanley 2026Q3: two VanEck ETF Trust funds under one CUSIP6, separate securities, not classes.
            "0000895421": [line("92189F676", "SMH", 2926265, 4074538, 1782096922, 2672449897, "trimmed")
                           | {"title": "SEMICONDUCTR ETF", "issuer": "VANECK ETF TRUST"},
                           line("92189F106", "GDX", 13849572, 16420795, 1215992538, 1238949068, "trimmed")
                           | {"title": "GOLD MINERS ETF", "issuer": "VANECK ETF TRUST"}],
        }
        saved = (moves.DATA, dict(moves.LATEST), dict(moves.PERIOD), dict(moves.FILING))
        with tempfile.TemporaryDirectory() as d:
            moves.DATA = P(d)
            try:
                moves.LATEST.clear()
                moves.LATEST.update(books)
                moves.PERIOD.update({c: "2026Q3" for c in books})
                shards = [{"cik": c, "name": c, "quarter": "2026Q3", "accession": "x", "filing_date": "2026-11-10"}
                          for c in books]
                moves.write_holders(shards, {}, {}, {})
                self.assertFalse((P(d) / "holders_refused.json").exists())
                read = lambda code: json.loads((P(d) / "hlf" / f"{code}.json").read_text())
                row = lambda code, cik: (lambda b: dict(zip(b["columns"], next(r for r in b["rows"] if r[0] == cik))))(read(code))
                m = row("084670", "0002056447")
                self.assertEqual((m["change"], m["value_delta"], m["unreliable"], m["held_reason"]),
                                 ("unknown", None, "both", "class_swap"))
                self.assertEqual(read("084670")["counts"]["net"], 0)
                # hl/index.json funds: the VanEck funds, each on its own; Berkshire's share classes aren't funds.
                self.assertEqual(json.loads((P(d) / "hl" / "index.json").read_text())["funds"],
                                 {"92189F": [{"cusip": "92189F106", "ticker": "GDX"}, {"cusip": "92189F676", "ticker": "SMH"}]})
                # The units guard holding one class (B at $748,850) must not leave the other counted at -$4.87B.
                moves.LATEST["0002056447"] = [books["0002056447"][0],
                                              books["0002056447"][1] | {"unreliable": "shares", "suspect_units": True}]
                moves.write_holders(shards, {}, {}, {})
                self.assertEqual((row("084670", "0002056447")["held_reason"], read("084670")["counts"]["net"]), ("class_swap", 0))
                t = row("594918", "0000929638")
                self.assertEqual((t["change"], t["classes_held"]), ("added", 1))
                self.assertAlmostEqual(t["value_delta"], 200 * 517.0, delta=1)
                self.assertEqual({c["cusip"]: c["unreliable"] for c in t["classes"]}, {"594918104": None, "594918904": "both"})
                self.assertEqual(read("594918")["counts"]["net"], round(200 * 517.0))
                b = row("46429B", "0002080094")
                self.assertEqual((b["change"], b["value_delta"]), ("unchanged", 0))
                # changes/ carries hl/'s holds: Trivest's option-style line held, the common counted at hl/'s trade.
                t_lines = {r["cusip"]: r for r in moves.align("0000929638", books["0000929638"])}
                self.assertEqual((t_lines["594918904"]["unreliable"], t_lines["594918904"]["held_reason"]),
                                 ("both", "option_cusip_no_putcall"))
                self.assertEqual(t_lines["594918104"]["value_delta"], round(200 * 517.0))
                # The parity gate: per issuer, hl/ net = the sum of the counted changes/ rows (col 14) it reads.
                cols = moves.CHANGE_COLUMNS
                rows_q = [[cik if f == "cik" else r["cusip"] if f == "cusip" else r.get("put_call") if f == "put_call"
                           else (None if r.get("unreliable") else r["value_delta"]) if f == "value_delta" else None
                           for f in cols] for cik in books for r in moves.align(cik, books[cik])]
                self.assertEqual(moves.parity_gate({"2026Q3": rows_q}), [])
                msft = next(r for r in rows_q if r[5] == "594918104")
                msft[14] += 5  # a counted row a few dollars off fails it
                self.assertEqual([x[0] for x in moves.parity_gate({"2026Q3": rows_q})], ["594918"])
                self.assertEqual(moves.CLASS_SUM_OFF, [])
            finally:
                moves.DATA = saved[0]
                for g, v in zip((moves.LATEST, moves.PERIOD, moves.FILING), saved[1:]):
                    g.clear()
                    g.update(v)


class DebtPairTest(unittest.TestCase):
    def test_misfiled_sibling_cusips_merge_on_the_cross_filer_median(self):
        # Mizuho Securities 2026Q2 13F-HR/A 0001062993-26-003864 filed six commons under a sibling note or preferred
        # CUSIP, with no common line beside them (EDGAR). Reference: the common's same-quarter cross-filer median.
        from ingest import build
        med = {"68389X105": (146.55, 137.3), "86800U302": (29.33, 41.07), "842587107": (95.71, 82.89),
               "00971T101": (118.21, 106.35), "92939U106": (116.77, 100.78), "682189105": (94.54, 76.87)}
        for c, (q2, q3) in med.items():
            build.CONSENSUS.update({("2026Q2", c): q2, ("2026Q3", c): q3})
        try:
            r = lambda c, t, sh, v: {"issuer": c, "title": t, "cusip": c, "ticker": None, "value": v, "shares": sh,
                                     "put_call": None, "shares_type": "SH", "weight": 0}
            q2 = [r("68389X204", "6.5 DEP CUM SR D", 132845, 19468435), r("86800UAD6", "NOTE 2.250% 7/1", 44001, 1290549),
                  r("842587DZ7", "NOTE 4.500% 6/1", 88255, 8446886), r("00971TAN1", "NOTE 1.125% 2/1", 11382, 1345466),
                  r("92939UAP1", "NOTE 4.375% 6/0", 25501, 2977752), r("682189AU9", "NOTE 0.500% 3/0", 30682, 2900676)]
            q3 = [r("68389X105", "COM", 165927, 21041266), r("86800U302", "COM NEW", 45941, 1712680),
                  r("842587107", "COM", 343938, 8262174), r("00971T101", "COM", 11211728, 1273895),
                  r("92939U106", "COM", 3523607, 2824865), r("682189105", "COM", 21388779, 2354506)]
            rows = {x["cusip"]: x for x in build.with_changes({"quarter": "2026Q3", "holdings": q3},
                                                              {"quarter": "2026Q2", "holdings": q2})}
            # Every pair merged visibly: no exit row for the misfiled code, the marker and the code as filed on the row.
            self.assertEqual(sorted(rows), sorted(med))
            self.assertEqual({c: (x["cusip_pair"], x["prev_cusip"], x["filed_cusip"]) for c, x in rows.items()},
                             {c: ("merged_misfiled", x["prev_cusip"], x["prev_cusip"]) for c, x in rows.items()})
            self.assertEqual({c: x["reference_price"] for c, x in rows.items()}, {c: v[0] for c, v in med.items()})
            # ON merges (lead, Nov 18): the rule reads the operative Q2/A, not the superseded original -003820. There
            # ON SEMICONDUCTOR CORP 682189AU9 is $2,900,676 for 30,682 shares, $94.54 a share, 1.00x the common
            # 682189105's $94.54 cross-filer median.
            on = rows["682189105"]
            self.assertEqual((on["cusip_pair"], on["prev_cusip"], on["filed_cusip"], on["filed_price"]),
                             ("merged_misfiled", "682189AU9", "682189AU9", round(2_900_676 / 30_682, 4)))
            # ORCL and SMCI reconcile in Q3 and count; SO, AKAM, WEC and ON are mis-scaled in Q3, so the units
            # guard still holds them (merged, no trade).
            self.assertEqual((rows["68389X105"]["change"], rows["68389X105"]["value_delta"]), ("added", 4195141))
            self.assertEqual((rows["86800U302"]["change"], rows["86800U302"]["value_delta"]), ("added", 72323))
            self.assertEqual({c for c, x in rows.items() if x.get("unreliable")},
                             {"842587107", "00971T101", "92939U106", "682189105"})
        finally:
            build.CONSENSUS.clear()

    def test_misfiled_merge_keeps_its_marker_through_the_cached_book(self):
        # Mizuho Securities USA (EDGAR): Q1 0001062993-26-002466 holds the commons; Q2/A 0001062993-26-003864 files them
        # under sibling codes (ORCL 68389X204 ...); Q3 0001062993-26-006147 under the commons again. Each run reads the
        # previous run's h/{slug}/{q}.json back as the book. The Q2 merge is stored under the common with cusip_as_filed;
        # before as_filed a re-diff dropped it, so Q3 matched a plain common and lost the marker (live Nov 19: ORCL, SO,
        # SMCI, AKAM null; WEC and ON, whose Q1 also held the note, kept it).
        import tempfile
        from pathlib import Path
        from ingest import build
        med = {"68389X105": (147.1, 146.55, 137.3), "86800U302": (22.77, 29.33, 41.07), "842587107": (96.52, 95.71, 82.89),
               "00971T101": (114.85, 118.21, 106.35), "92939U106": (115.77, 116.77, 100.78),
               "682189105": (61.92, 94.54, 76.87)}
        for c, px in med.items():
            build.CONSENSUS.update({(q, c): v for q, v in zip(("2026Q1", "2026Q2", "2026Q3"), px)})
        r = lambda c, sh, v, st="SH": {"issuer": c, "title": "COM", "cusip": c, "ticker": None, "value": v, "shares": sh,
                                       "put_call": None, "shares_type": st, "weight": 0}
        q1 = [r("00971T101", 8697, 998850), r("682189AU9", 4323000, 4193310, "PRN"), r("682189105", 23820, 1474934),
              r("68389X105", 102513, 15080687), r("842587107", 66567, 6425047), r("86800U302", 30418, 692618),
              r("92939UAP1", 32754000, 39261761, "PRN"), r("92939U106", 19676, 2277891)]
        q2 = [r("68389X204", 132845, 19468435), r("86800UAD6", 44001, 1290549), r("842587DZ7", 88255, 8446886),
              r("00971TAN1", 11382, 1345466), r("92939UAP1", 25501, 2977752), r("682189AU9", 30682, 2900676)]
        q3 = [r("68389X105", 141127, 21041266), r("86800U302", 45941, 1712680), r("842587107", 93938, 8262174),
              r("00971T101", 11728, 1273895), r("92939U106", 26607, 2824865), r("682189105", 31779, 2354506)]
        book = lambda q, rd, acc, hs: {"quarter": q, "report_date": rd, "accession": acc, "filing_key": acc,
                                       "format": build.CACHE_FORMAT, "form": "13F-HR", "filing_date": rd,
                                       "total_value": sum(h["value"] for h in hs), "holdings": hs,
                                       "filings": [{"accession": acc, "role": "base", "form": "13F-HR",
                                                    "filing_date": rd, "accepted_at": rd + "T12:00:00Z"}]}
        keys = ("0001062993-26-006147", "0001062993-26-003864", "0001062993-26-002466")
        m = {"slug": "mizuho-securities-usa-llc", "manager": "Mizuho Securities USA", "cik": "0000812291", "ok": True,
             "history": [book("2026Q3", "2026-09-30", keys[0], q3), book("2026Q2", "2026-06-30", keys[1], q2),
                         book("2026Q1", "2026-03-31", keys[2], q1)]}
        data, hist = build.DATA, build.HIST
        try:
            with tempfile.TemporaryDirectory() as d:
                build.DATA, build.HIST = Path(d), Path(d) / "h"
                for _ in range(3):  # three runs, each on the books the run before stored
                    build.write_history(m | {"holdings": m["history"][0]["holdings"]})
                    cache = build.cached_quarters()
                    m["history"] = [build.fix_cached(cache[k]) for k in keys]
                    rows = {x["cusip"]: x for x in build.manager_json(m | {"holdings": m["history"][0]["holdings"]})
                            ["holdings"] if x["change"] != "exited"}
                    self.assertEqual({c: (x.get("cusip_pair"), x.get("prev_cusip")) for c, x in rows.items()},
                                     {"68389X105": ("merged_misfiled", "68389X204"),
                                      "86800U302": ("merged_misfiled", "86800UAD6"),
                                      "842587107": ("merged_misfiled", "842587DZ7"),
                                      "00971T101": ("merged_misfiled", "00971TAN1"),
                                      "92939U106": ("merged_misfiled", "92939UAP1"),
                                      "682189105": ("merged_misfiled", "682189AU9")})
                    self.assertEqual(rows["68389X105"]["prev_shares"], 132845)
        finally:
            build.DATA, build.HIST = data, hist
            build.CONSENSUS.clear()

    def test_note_beside_common_is_not_a_cusip_change(self):
        from ingest import build
        build.CONSENSUS.update({("2026Q2", "92939UAP1"): 1.02, ("2026Q3", "92939U106"): 95.0})
        try:
            r = lambda c, t, sh, v: {"issuer": "WEC", "title": t, "cusip": c, "ticker": None, "value": v, "shares": sh,
                                     "put_call": None, "shares_type": "SH", "weight": 0}
            # Mizuho Securities WEC: Q2 a note 92939UAP1 (25,501 units), Q3 common 92939U106: new common, note exited.
            rows = build.with_changes({"quarter": "2026Q3", "holdings": [r("92939U106", "COM", 3523607, 334742665)]},
                                      {"quarter": "2026Q2", "holdings": [r("92939UAP1", "NOTE", 25501, 26011)]})
            got = {x["cusip"]: (x["change"], x.get("cusip_pair"), x.get("cusip_mismatch")) for x in rows}
            self.assertEqual(got, {"92939U106": ("new", "different_security", None),
                                   "92939UAP1": ("exited", "different_security", None)})
        finally:
            build.CONSENSUS.clear()


class CusipRepairTest(unittest.TestCase):
    """One-character CUSIP repair (build.repair_cusips): a share line whose CUSIP fails its check digit is read as the one
    known, held CUSIP exactly one character away whose issuer the filed name matches; otherwise it stays as filed."""

    SECS = {"37045V100": {"ticker": "GM", "name": "General Motors"},
            "370334104": {"ticker": "GIS", "name": "General Mills"},
            "46090E103": {"ticker": "QQQ", "name": "Invesco QQQ Trust"},
            "72345A100": {"ticker": "AWA", "name": "Acme Widgets"},
            "G2345A100": {"ticker": "AWB", "name": "Acme Widgets"}}

    def setUp(self):
        build._SECURITIES, build._HELD = dict(self.SECS), None
        build.CONSENSUS.clear()
        build.CONSENSUS.update({("2026Q3", c): 10.0 for c in self.SECS})

    def tearDown(self):
        build._SECURITIES, build._HELD = None, None
        build.CONSENSUS.clear()

    def line(self, cusip, issuer):
        return {"issuer": issuer, "title": "COM", "cusip": cusip, "ticker": None, "value": 1000, "shares": 10,
                "put_call": None, "shares_type": "SH", "weight": 0}

    def repaired(self, cusip, issuer):
        return build.repair_cusips({"holdings": [self.line(cusip, issuer)]})["holdings"][0]

    def test_greenhaven_gm_typo_is_repaired(self):
        # Greenhaven Associates 2026Q3: "General Motors Co (GM)" filed as 35045V100 (fails its check digit).
        h = self.repaired("35045V100", "GENERAL MTRS CO")
        self.assertEqual((h["cusip"], h.get("cusip_repaired"), h.get("filed_cusip"), h["ticker"]),
                         ("37045V100", True, "35045V100", "GM"))

    def test_name_must_match_the_candidate(self):
        # Same one-character neighbour, but the filed name is another issuer's: held as filed.
        h = self.repaired("35045V100", "GENERAL MLS INC")
        self.assertEqual((h["cusip"], h.get("cusip_repaired")), ("35045V100", None))

    def test_qqq_more_than_one_character_away_stays_held(self):
        h = self.repaired("04609E107", "INVESCO QQQ TR")
        self.assertEqual((h["cusip"], h.get("cusip_repaired")), ("04609E107", None))

    def test_two_candidates_stay_held(self):
        # 12345A100 fails its check digit; 72345A100 and G2345A100 are both one character away, known, held, same name.
        self.assertEqual(build.repair_candidates(self.line("12345A100", "ACME WIDGETS INC")), ["72345A100", "G2345A100"])
        h = self.repaired("12345A100", "ACME WIDGETS INC")
        self.assertEqual((h["cusip"], h.get("cusip_repaired")), ("12345A100", None))

    def test_valid_cusip_options_and_isin_fragments_are_never_repaired(self):
        self.assertEqual(self.repaired("37045V100", "GENERAL MTRS CO")["cusip"], "37045V100")
        opt = build.repair_cusips({"holdings": [self.line("35045V100", "GENERAL MTRS CO") | {"put_call": "CALL"}]})
        self.assertEqual(opt["holdings"][0]["cusip"], "35045V100")
        self.assertEqual(build.repair_candidates(self.line("US5128073", "LAM RESEARCH")), [])

    def test_candidate_no_other_filer_holds_is_not_used(self):
        build.CONSENSUS.pop(("2026Q3", "37045V100"))
        build._HELD = None
        self.assertEqual(self.repaired("35045V100", "GENERAL MTRS CO")["cusip"], "35045V100")


class RefetchDiffTest(unittest.TestCase):
    def test_a_refetch_may_change_only_the_merge_markers(self):
        from ingest import gate
        row = lambda **k: {"cusip": "68389X105", "put_call": None, "change": "added", "value": 21041266,
                           "value_delta": 1234801, "prev_shares": 132845} | k
        live = {"format": 5, "filing_key": "A|B", "total_value": 6_257_653_324, "holdings": [row()]}
        marked = live | {"format": 6, "holdings": [row(cusip_pair="merged_misfiled", prev_cusip="68389X204")]}
        self.assertEqual(gate.refetch_diff([("mizuho", live, marked)]), ([], []))
        # The same book with a different trade is held; a book whose filing changed, or that wasn't refetched, isn't.
        traded = marked | {"holdings": [row(value_delta=9_000_000, cusip_pair="merged_misfiled")]}
        changed, held = gate.refetch_diff([("mizuho", live, traded)])
        self.assertEqual(([n for _, n, _ in changed], len(held)), (["mizuho"], 1))
        self.assertEqual(gate.refetch_diff([("mizuho", live, traded | {"filing_key": "A|C"}),
                                            ("mizuho", live, traded | {"format": 5})]), ([], []))


class CuratedLagTest(unittest.TestCase):
    def q(self, acc, reason="unreadable"):
        return {"slug": "robert-olstein", "behind": "2026Q1", "quarter": "2026Q2", "report_date": "2026-06-30",
                "reason": reason, "accession": acc, "error": "TimeoutError: timed out"}

    def test_one_unreadable_filing_warns_and_counts_its_runs(self):
        from ingest.gate import lag_check
        blocking, warned, streaks = lag_check([self.q("0000894189-26-021028")], {})
        self.assertEqual((blocking, len(warned), streaks), ([], 1, {"0000894189-26-021028": 1}))
        self.assertIn("TimeoutError", warned[0])
        # The second run in a row still warns; a filing read fine since drops out of the streaks.
        blocking, warned, streaks = lag_check([self.q("0000894189-26-021028")], {"0000894189-26-021028": 1, "x": 2})
        self.assertEqual((blocking, len(warned), streaks), ([], 1, {"0000894189-26-021028": 2}))

    def test_the_third_unreadable_run_in_a_row_blocks(self):
        from ingest.gate import lag_check
        blocking, warned, _ = lag_check([self.q("0000894189-26-021028")], {"0000894189-26-021028": 2})
        self.assertEqual((len(blocking), warned), (1, []))

    def test_more_than_three_unreadable_in_one_run_block(self):
        from ingest.gate import lag_check
        self.assertEqual(len(lag_check([self.q(f"a-{i}") for i in range(3)], {})[0]), 0)
        blocking, warned, _ = lag_check([self.q(f"a-{i}") for i in range(4)], {})
        self.assertEqual((len(blocking), warned), (4, []))

    def test_a_filing_never_loaded_for_another_reason_still_blocks(self):
        from ingest.gate import lag_check
        blocking, warned, _ = lag_check([self.q("b-1", reason="missing"), self.q("b-2")], {})
        self.assertEqual((len(blocking), len(warned)), (1, 1))
        self.assertIn("missing", blocking[0])


class StableStampsTest(unittest.TestCase):
    """Dec 5: every sweep moved the run stamps of events/, events.json, alerts.json, status.json and splits.json with
    nothing else changed, so each uploaded again. A rerun on the same input must leave those byte-identical and a real
    change must move the stamp. index.json and books.json are liveness (the API's curated_stale_since, /status/,
    holdterm's "updated" and its books.json-not-older-than-index.json rule): their stamps move on every run."""

    STAMPS = ("2026-12-05T07:00:00+00:00", "2026-12-05T09:00:00+00:00", "2026-12-05T11:00:00+00:00")

    @staticmethod
    def clock(stamp: str):
        from datetime import datetime as real
        return type("Clock", (real,), {"now": classmethod(lambda cls, tz=None: real.fromisoformat(stamp))})

    def three_runs(self, module, run, change):
        """Bytes written by a run, a rerun on the same input with a later clock, and a run after change()."""
        from unittest import mock
        out = []
        for i, stamp in enumerate(self.STAMPS):
            if i == 2:
                change()
            with mock.patch.object(module, "datetime", self.clock(stamp)):
                out.append(run())
        return out

    def payload(self, **kw):
        at = build.datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"generated_at": at, "build": {"data_built_at": at, "build_id": f"local-{at}"}, "source": "SEC EDGAR",
                "disclaimer": "d", "filed_count": 0, "manager_count": 0, "managers": [],
                "copycat": {"total_value": 0, "holdings": [], "num_positions": 0, "num_investors": 0}} | kw

    def test_status_and_alerts(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        extra = {}
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)

            def run():
                p = self.payload(**extra)
                build.write_status(p)
                build.write_alerts(p)
                return (data / "status.json").read_bytes(), (data / "alerts.json").read_bytes()
            with mock.patch.object(build, "DATA", data), mock.patch.object(build, "send_email", lambda *a: "sent"):
                first, rerun, changed = self.three_runs(build, run, lambda: extra.update(
                    managers=[{"ok": False, "slug": "nb", "manager": "Norges Bank", "error": "x"}]))
        self.assertEqual(rerun, first)
        self.assertIn(b'"generated_at": "2026-12-05T11:00:00Z"', changed[0])  # status.json: the failed fund
        self.assertIn(b'"generated_at": "2026-12-05T07:00:00Z"', changed[1])  # alerts.json: nothing new for it

    def test_status_names_what_an_empty_quarter_s_cover_declares(self):
        """Norges Bank's 2026Q3 13F-HR 0001374170-26-000090 has a placeholder table, but its cover declares 1,490
        entries, $1,011,453,007,122 and confidential treatment: status.json says so, as filed. A cover with no
        entries (Thomas Bancroft) or one $0 placeholder entry (Two Sigma) is left out, and a cover in thousands is read in
        dollars."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        def fund(slug, *skipped):
            return {"ok": True, "slug": slug, "manager": slug.title(), "cik": "1", "status": "empty_latest",
                    "status_note": "", "quarter": "2026Q2", "report_date": "2026-06-30",
                    "skipped_quarters": [{"quarter": q, "accession": a, "reason": r, "filing_date": "2026-11-13"}
                                         for q, a, r in skipped]}
        covers = {"NB3": {"entry_total": 1490, "value_total": 1_011_453_007_122.0, "confidential_omitted": True},
                  "NB1": {"entry_total": 1507, "value_total": 864_690_921_985.0, "confidential_omitted": True},
                  "TS": {"entry_total": 1, "value_total": 0.0, "confidential_omitted": False},
                  "TB": {"entry_total": 0, "value_total": 0.0, "confidential_omitted": False},
                  "OLD": {"entry_total": 120, "value_total": 2_500_000.0, "confidential_omitted": False}}
        managers = [fund("norges-bank", ("2026Q3", "NB3", "empty"), ("2026Q1", "NB1", "empty")),
                    fund("two-sigma", ("2026Q3", "TS", "empty"), ("2026Q2", "NT", "notice")),
                    fund("thomas-bancroft", ("2026Q1", "TB", "empty")), fund("older", ("2016Q1", "OLD", "empty"))]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build, "DATA", Path(tmp)), \
                mock.patch.object(build, "_AMEND", covers):
            build.write_status(self.payload(managers=managers))
            got = json.loads((Path(tmp) / "status.json").read_text())["empty_with_cover"]
        self.assertEqual([(e["slug"], e["quarter"], e["cover_entry_total"], e["cover_value_total"], e["confidential_omitted"])
                          for e in got],
                         [("norges-bank", "2026Q1", 1507, 864_690_921_985.0, True),
                          ("norges-bank", "2026Q3", 1490, 1_011_453_007_122.0, True),
                          ("older", "2016Q1", 120, 2_500_000_000.0, False)])
        self.assertEqual((got[1]["accession"], got[1]["filing_date"]), ("NB3", "2026-11-13"))

    def test_splits_json(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import splits
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "splits.json"
            path.write_text(json.dumps({"splits": [], "checked": {}, "links": {}}, indent=1) + "\n")

            def run():
                splits.update({}, {}, {})
                return path.read_bytes()

            def change():
                doc = json.loads(path.read_text())
                doc["rule"] = "an older rule"  # update() writes today's rule: the content changed
                path.write_text(json.dumps(doc, indent=1) + "\n")
            with mock.patch.multiple(splits, PATH=path, DATA=Path(tmp)):
                first, rerun, changed = self.three_runs(splits, run, change)
        self.assertEqual(rerun, first)
        self.assertIn(b'"generated_at": "2026-12-05T11:00:00+00:00"', changed)

    def test_events_and_stream(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import events
        ev = {"id": "e1", "kind": "13d", "filing_date": "2099-12-01"}
        rows = [dict(ev)]
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "index.json").write_text(json.dumps({"managers": [{"slug": "nb", "cik": "1", "quarter": "2026Q3"}]}))

            def run():
                events.main()
                return (data / "events" / "nb.json").read_bytes(), (data / "events.json").read_bytes()
            with mock.patch.multiple(events, DATA=data, EVENTS=data / "events", fetch_submissions=lambda cik: {},
                                     manager_events=lambda *a: ([dict(r) for r in rows], "2026-09-30", False),
                                     load_securities=lambda: ({}, {}), enrich=lambda *a: True):
                first, rerun, changed = self.three_runs(events, run, lambda: rows.append(ev | {"id": "e2"}))
        self.assertEqual(rerun, first)
        for b in changed:
            self.assertIn(b'"updated_at":"2026-12-05T11:00:00+00:00"', b)

    def test_index_and_books_move_every_run(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import books
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "roster.json").write_text(json.dumps({"funds": [{"slug": "nb"}]}))
            (data / "nb.json").write_text('{"slug":"nb"}\n')

            def run():
                build.write_json(self.payload())
                idx = json.loads((data / "index.json").read_text())
                (data / "index.json").write_text(json.dumps(idx | {"managers": [{"slug": "nb"}]}))
                with mock.patch.object(books, "datetime", build.datetime):  # the same clock
                    books.main()
                return json.loads((data / "index.json").read_text())["generated_at"], \
                    json.loads((data / "books.json").read_text())["generated_at"]
            with mock.patch.object(build, "DATA", data), mock.patch.multiple(books, DATA=data, ROSTER=data / "roster.json"):
                first, rerun, _ = self.three_runs(build, run, lambda: None)
        self.assertEqual(rerun, ("2026-12-05T09:00:00Z", "2026-12-05T09:00:00Z"))

    def test_index_content_changed_at(self):
        """index.json's content_changed_at (the keepalive's rebuild signal) holds on a stamp-only rerun, while
        generated_at moves; it moves with a real change."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        extra = {}
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)

            def run():
                build.write_json(self.payload(**extra))
                idx = json.loads((data / "index.json").read_text())
                return idx["generated_at"], idx["content_changed_at"]
            with mock.patch.object(build, "DATA", data):
                first, rerun, changed = self.three_runs(build, run, lambda: extra.update(filed_count=1))
        self.assertEqual(first, ("2026-12-05T07:00:00Z", "2026-12-05T07:00:00Z"))
        self.assertEqual(rerun, ("2026-12-05T09:00:00Z", "2026-12-05T07:00:00Z"))
        self.assertEqual(changed, ("2026-12-05T11:00:00Z", "2026-12-05T11:00:00Z"))

    def rerun_with_enrich(self, modules, run):
        """run() twice, as two sweeps an hour apart on the same input, with every module on the same clock."""
        from contextlib import ExitStack
        from unittest import mock
        out = []
        for stamp in self.STAMPS[:2]:
            with ExitStack() as stack:
                for module in modules:
                    stack.enter_context(mock.patch.object(module, "datetime", self.clock(stamp), create=True))
                out.append(run())
        return out

    def test_index_and_splits_rerun_through_enrich(self):
        """Dec 6: a sweep runs build.py (index.json, splits.json), then enrich.py, which adds ticker, display_name and
        sector to their rows. The next run compared its un-enriched document with that file, so content_changed_at and
        splits.json's generated_at moved every sweep. A rerun on the same input keeps both; index.json's and books.json's
        generated_at still move."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import books, enrich, splits
        held = {"issuer": "NVIDIA CORPORATION", "title": "COM", "cusip": "67066G104", "ticker": "NVDA", "value": 10,
                "total_value": 10, "weight": 1.0, "put_call": None, "num_investors": 0, "held_by": []}
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "securities.json").write_text(json.dumps(
                {"67066G104": {"ticker": "NVDA", "name": "NVIDIA", "sector": "Information Technology"}}))
            (data / "roster.json").write_text(json.dumps({"funds": []}))

            def run():
                p = self.payload(copycat={"total_value": 10, "holdings": [held], "num_positions": 1, "num_investors": 1})
                build.write_json(p)
                splits.update({}, {}, {})  # build.py's split step: FILED's rows carry a cusip and a ticker
                enrich.main()
                books.main()
                idx = json.loads((data / "index.json").read_text())
                return (idx["generated_at"], idx["content_changed_at"], idx["copycat_top"][0].get("sector"),
                        json.loads((data / "splits.json").read_text())["generated_at"],
                        json.loads((data / "books.json").read_text())["generated_at"])
            with mock.patch.object(build, "DATA", data), mock.patch.multiple(splits, PATH=data / "splits.json", DATA=data), \
                    mock.patch.multiple(enrich, DATA=data, load_cache=lambda: {}), \
                    mock.patch.multiple(books, DATA=data, ROSTER=data / "roster.json"):
                first, rerun = self.rerun_with_enrich((build, splits, enrich, books), run)
        self.assertEqual(first[2], "Information Technology")  # the enriched row is what is published
        self.assertEqual(rerun[:4], ("2026-12-05T09:00:00Z", "2026-12-05T07:00:00Z", "Information Technology",
                                     "2026-12-05T07:00:00+00:00"))
        self.assertEqual(rerun[4], "2026-12-05T09:00:00Z")

    def test_events_json_rerun_through_enrich(self):
        """Dec 6: enrich.py runs before events.py and rewrote the last events.json (class names and sectors, tickers),
        so events.py compared its stream with a different file and moved updated_at every sweep."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import enrich, events
        ev = {"id": "e1", "kind": "13d", "filing_date": "2099-12-01", "cusip": "67066G104", "ticker": "NVDA",
              "issuer": "NVIDIA CORP", "classes": [{"cusip": "67066G104", "ticker": "NVDA"}]}
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "index.json").write_text(json.dumps({"managers": [{"slug": "nb", "cik": "1", "quarter": "2026Q3"}]}))
            (data / "securities.json").write_text(json.dumps(
                {"67066G104": {"ticker": "NVDA", "name": "NVIDIA", "sector": "Information Technology"}}))

            def run():
                enrich.main()  # the sweep's order: enrich.py, then events.py
                events.main()
                return (data / "events.json").read_bytes(), (data / "events" / "nb.json").read_bytes()
            with mock.patch.multiple(events, DATA=data, EVENTS=data / "events", fetch_submissions=lambda cik: {},
                                     manager_events=lambda *a: ([json.loads(json.dumps(ev))], "2026-09-30", False),
                                     load_securities=lambda: ({}, {}), enrich=lambda *a: True), \
                    mock.patch.multiple(enrich, DATA=data, load_cache=lambda: {}):
                first, rerun = self.rerun_with_enrich((events, enrich), run)
        self.assertEqual(rerun, first)

    def events_then_index(self, extra_runs):
        """Sweeps on one index content: each run restamps index.json as build.py does for unchanged content (generated_at
        moves, content_changed_at kept), then runs events.py. Returns (generated_at, content_changed_at) per run."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import events
        ev = {"id": "e1", "kind": "13d", "filing_date": "2099-12-01"}
        rows = [dict(ev)]
        out = []
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            managers = [{"slug": "nb", "cik": "1", "quarter": "2026Q3"}]
            with mock.patch.multiple(events, DATA=data, EVENTS=data / "events", fetch_submissions=lambda cik: {},
                                     manager_events=lambda *a: ([dict(r) for r in rows], "2026-09-30", False),
                                     load_securities=lambda: ({}, {}), enrich=lambda *a: True):
                for i, stamp in enumerate(self.STAMPS):
                    at = stamp[:19] + "Z"
                    old = json.loads((data / "index.json").read_text()) if (data / "index.json").exists() else {}
                    (data / "index.json").write_text(json.dumps(
                        {"generated_at": at, "content_changed_at": old.get("content_changed_at") or at, "managers": managers},
                        separators=(",", ":")) + "\n")
                    if i in extra_runs:
                        rows.append(ev | {"id": f"e{i + 2}"})
                    with mock.patch.object(events, "datetime", self.clock(stamp)):
                        events.main()
                    idx = json.loads((data / "index.json").read_text())
                    self.assertEqual(idx["managers"], managers)  # only the stamp changes
                    out.append((idx["generated_at"], idx["content_changed_at"]))
        return out

    def test_unchanged_events_keep_content_changed_at(self):
        """Dec 7: an events stream that only gets a new updated_at never moves index.json's content_changed_at, so the
        site keepalive still skips quiet sweeps."""
        self.assertEqual(self.events_then_index(extra_runs=()), [
            ("2026-12-05T07:00:00Z", "2026-12-05T07:00:00Z"),
            ("2026-12-05T09:00:00Z", "2026-12-05T07:00:00Z"),
            ("2026-12-05T11:00:00Z", "2026-12-05T07:00:00Z")])

    def test_a_new_event_moves_content_changed_at(self):
        """Dec 7: stock pages bake each stock's "since the 13F" list from the events, so a sweep that adds one moves
        index.json's content_changed_at to its run, while the rest of index.json stays as it was."""
        self.assertEqual(self.events_then_index(extra_runs=(2,)), [
            ("2026-12-05T07:00:00Z", "2026-12-05T07:00:00Z"),
            ("2026-12-05T09:00:00Z", "2026-12-05T07:00:00Z"),
            ("2026-12-05T11:00:00Z", "2026-12-05T11:00:00Z")])


class LateWritersEnrichedTest(unittest.TestCase):
    def test_stock_holders_and_quality_rows_carry_labels(self):
        """Dec 11 N1: a full run runs enrich.py before stocks.py and moves.py, so stock_holders.json's classes[] and
        quality.json's largest[] went out with no display_name or sector, and gate.py held the run. Both writers now
        label their rows as enrich.py would, so enrich.py run after them has nothing left to change."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import enrich, filer_types, moves, splits, stocks
        cols = ["cusip", "ticker", "issuer", "title", "put_call", "shares", "value", "shares_type"]
        book = lambda cik: {"ok": True, "cik": cik, "quarter": "2026Q3", "columns": cols,
                            "rows": [["67066G104", "NVDA", "NVIDIA CORP", "COM", None, 100, 1000, "SH"]]}
        held = {"cusip": "67066G104", "ticker": "NVDA", "put_call": None, "unreliable": "value", "shares": 100,
                "prev_shares": 50, "value": 1_000_000_000, "prev_value": 500, "change": "added"}
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data / "f").mkdir()
            (data / "securities.json").write_text(json.dumps(
                {"67066G104": {"ticker": "NVDA", "name": "NVIDIA", "sector": "Information Technology"}}))
            for cik in ("0000000001", "0000000002"):
                (data / "f" / f"{cik}.json").write_text(json.dumps(book(cik)))
            with mock.patch.object(stocks, "DATA", data), mock.patch.object(filer_types, "DATA", data), \
                    mock.patch.multiple(splits, PATH=data / "splits.json", DATA=data), \
                    mock.patch.multiple(enrich, DATA=data, load_cache=lambda: {}), \
                    mock.patch.multiple(moves, DATA=data, LATEST={"0000000001": [held]}, PERIOD={}, FILING={},
                                        PARITY={}, UNCLASSED={}):
                stocks.main()
                moves.write_quality([{"cik": "0000000001", "quarter": "2026Q3"}], {}, {})
                written = {n: (data / n).read_text() for n in ("stock_holders.json", "quality.json")}
                enrich.main()
                rerun = {n: (data / n).read_text() for n in written}
        cls = json.loads(written["stock_holders.json"])["stocks"][0]["classes"][0]
        largest = json.loads(written["quality.json"])["largest"][0]
        for row in (cls, largest):
            self.assertEqual((row.get("display_name"), row.get("sector")), ("NVIDIA", "Information Technology"))
        self.assertEqual(rerun, written)  # enrich.py after them leaves both files as written


class BackfillCheckedShareTest(unittest.TestCase):
    def test_share_counts_only_shards_checked_against_the_current_set(self):
        """Lead, Dec 11: the run reports how many ok shards carry the current fb/ quarter set, not mere presence (N1:
        75% had a key, 14% the current one)."""
        import tempfile
        from pathlib import Path
        from unittest import mock
        from ingest import bulk
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name, rec in {"a": {"ok": True, "backfill_checked": "2026Q2,2026Q3"},
                              "b": {"ok": True, "backfill_checked": "2026Q3"},  # an older set: present, not checked
                              "c": {"ok": True},
                              "d": {"ok": False, "backfill_checked": "2026Q2,2026Q3"}}.items():  # not ok: not counted
                (out / f"{name}.json").write_text(json.dumps(rec))
            with mock.patch.object(bulk, "OUT", out):
                self.assertEqual(bulk.checked_share("2026Q2,2026Q3"),
                                 "1/3 ok shards (33%) checked against the current fb/ set 2026Q2,2026Q3")
