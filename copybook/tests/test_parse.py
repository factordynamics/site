"""Parser tests. Values must stay as-filed; split CUSIP lines must sum."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import unittest

from ingest.parse import (
    aggregate_holdings,
    looks_like_thousands,
    parse_info_table,
    scale_if_thousands,
)


SAMPLE = """\
<?xml version="1.0" encoding="UTF-8"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
  <infoTable>
    <nameOfIssuer>ALLY FINL INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>02005N100</cusip>
    <value>577211815</value>
    <shrsOrPrnAmt>
      <sshPrnamt>12561737</sshPrnamt>
      <sshPrnamtType>SH</sshPrnamtType>
    </shrsOrPrnAmt>
    <investmentDiscretion>DFND</investmentDiscretion>
  </infoTable>
  <infoTable>
    <nameOfIssuer>ALLY FINL INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>02005N100</cusip>
    <value>128838056</value>
    <shrsOrPrnAmt>
      <sshPrnamt>2803875</sshPrnamt>
      <sshPrnamtType>SH</sshPrnamtType>
    </shrsOrPrnAmt>
    <investmentDiscretion>DFND</investmentDiscretion>
  </infoTable>
  <infoTable>
    <nameOfIssuer>APPLE INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>037833100</cusip>
    <value>1000000</value>
    <shrsOrPrnAmt>
      <sshPrnamt>5000</sshPrnamt>
      <sshPrnamtType>SH</sshPrnamtType>
    </shrsOrPrnAmt>
    <putCall>Call</putCall>
  </infoTable>
</informationTable>
"""


class ParseTests(unittest.TestCase):
    def test_adrs_are_common_and_depositary_preferreds_are_not(self):
        from ingest.parse import not_common
        # ADR holders (QFIN 88557W "AMERICAN DEP") once fell out of hl/ and s/ as "preferreds".
        for t in ("AMERICAN DEP", "DEPOSITARY RECEI", "DEPOSITARY UNIT", "SPONSORED ADS", "COM"):
            self.assertFalse(not_common(t), t)
        for t in ("DEP SHS RP1/20 A", "6.5 DEP CUM SR D", "7.25%CNV PFD L", "MTNF 0.600% 5/2"):
            self.assertTrue(not_common(t), t)

    def test_parse_keeps_as_filed_dollars_and_split_lines(self):
        rows = parse_info_table(SAMPLE)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].value, 577_211_815.0)
        self.assertEqual(rows[1].value, 128_838_056.0)
        self.assertEqual(rows[2].put_call, "CALL")
        # Competing mistake: treat <value> as thousands of USD.
        self.assertNotEqual(rows[0].value, 577_211_815.0 * 1000)

    def test_aggregate_sums_same_cusip_keeps_calls_apart(self):
        holdings = aggregate_holdings(parse_info_table(SAMPLE))
        by_key = {(h.cusip, h.put_call): h for h in holdings}
        ally = by_key[("02005N100", None)]
        call = by_key[("037833100", "CALL")]
        self.assertEqual(ally.value, 577_211_815.0 + 128_838_056.0)
        self.assertEqual(ally.shares, 12_561_737.0 + 2_803_875.0)
        self.assertEqual(call.value, 1_000_000.0)
        self.assertEqual(holdings[0].cusip, "02005N100")

    def test_known_managers_are_forty_one_unique_ciks(self):
        from ingest.managers import MANAGERS

        ciks = [m[0] for m in MANAGERS]
        slugs = [m[3] for m in MANAGERS]
        self.assertEqual(len(MANAGERS), 41)
        self.assertEqual(len(set(ciks)), 41)
        self.assertEqual(len(set(slugs)), 41)
        self.assertIn("0001067983", ciks)
        self.assertIn("0001336528", ciks)

    def test_unit_fix_by_implied_price(self):
        from ingest.parse import unit_fix

        # Acadian-style: values in $000s but the total sits above the old $50M cutoff.
        self.assertEqual(unit_fix([(3_289_929, 17_633_622)] + [(1_000, 5_000)] * 4), 1000.0)
        # Davidson Kempner-style: dollars x1000 (Amedisys at ~$98k/share).
        self.assertEqual(unit_fix([(48_505_483_000, 492_992)] * 5), 0.001)
        # Caxton-style: all x1000 but a cheap name pulls the median to ~$5.7k.
        self.assertEqual(unit_fix([(430_000 * 7_623, 7_623), (8_630 * 100, 100)] * 3), 0.001)
        # Normal book with one BRK.A line stays put.
        self.assertEqual(unit_fix([(700_000 * 10, 10)] + [(150 * 1_000, 1_000)] * 4), 1.0)
        # Too few priced rows: trust the filing.
        self.assertEqual(unit_fix([(1, 100)]), 1.0)

    def test_consensus_unit_check(self):
        from ingest.parse import consensus_factor, consensus_prices

        q = "2024Q4"
        filers = [(q, [("HTZ", 5_000_000, 1_000_000, None)])] * 3 + [(q, [("HTZ", 46_533_100_000, 12_713_963, None)])]
        cons = consensus_prices(filers)
        self.assertAlmostEqual(cons[(q, "HTZ")], 5.0)
        self.assertEqual(consensus_factor(46_533_100_000 / 12_713_963, cons[(q, "HTZ")]), 0.001)  # Ackman's Hertz line
        self.assertEqual(consensus_factor(0.005, 5.0), 1000.0)
        self.assertEqual(consensus_factor(9.0, 5.0), 1.0)  # different trade dates, same units
        self.assertNotIn((q, "X"), consensus_prices([(q, [("X", 10, 1, None)])] * 2))  # too few filers

    def test_row_overstated(self):
        from ingest.parse import row_overstated

        self.assertTrue(row_overstated("02209S103", 48_505_483_000, 492_992))  # $98k/share
        self.assertFalse(row_overstated("084670108", 735_000 * 10, 10))  # BRK.A is real
        self.assertFalse(row_overstated("H49983176", 1_471_346, 15))  # Lindt registered, ~$98k/share, is real
        self.assertFalse(row_overstated("67066G104", 186 * 1_000, 1_000))

    def test_thousands_scale_baupost_not_berkshire(self):
        # Baupost-style: tableValueTotal matches summed lines and is small.
        self.assertTrue(looks_like_thousands(5_415_853.0, 5_415_853.0))
        # Berkshire-style: already dollars, huge tableValueTotal.
        self.assertFalse(looks_like_thousands(299_253_556_246.0, 299_253_556_246.0))
        holdings = aggregate_holdings(parse_info_table(SAMPLE))
        scale_if_thousands(holdings, True)
        ally = next(h for h in holdings if h.cusip == "02005N100")
        self.assertEqual(ally.value, (577_211_815.0 + 128_838_056.0) * 1000)


class DebtCusipTest(unittest.TestCase):
    def test_debt_issue_numbers_are_not_common(self):
        from ingest.parse import debt_cusip, not_common
        # Triglav 2026Q2: Booking notes filed as SH "Common" at ~$1.05 a unit; BKNG's common is 09857L108.
        self.assertTrue(debt_cusip("09857LAW8") and not_common("Common", "09857LAV0"))
        self.assertFalse(debt_cusip("09857L108") or not_common("Common", "09857L108"))
        self.assertFalse(debt_cusip("G6476A102"))  # a foreign issuer's numeric issue number is a share class


class SmallDollarBooksTest(unittest.TestCase):
    """Three small 13F-HRs filed in dollars, each one share line equal to its cover total. The size rule read them as
    thousands (lines = cover, under $50M), so a refetch made them x1000 (format-6 refetch held, Nov 20)."""

    def test_load_filing_reads_them_in_dollars(self):
        import json
        from unittest import mock
        from ingest import build
        from ingest.edgar import FilingMeta

        fixtures = json.loads((Path(__file__).parent / "fixtures_x1000_2026.json").read_text())["filings"]
        want = {"0001172661-26-001967": ("05153U107", 46_314_000), "0001172661-26-005407": ("G5279N105", 14_231_055),
                "0000919574-26-008127": ("26142V105", 276_887)}
        for f in fixtures:
            meta = FilingMeta(cik=f["cik"], accession=f["accession"], form="13F-HR", filing_date=f["filing_date"],
                              report_date=f["report_date"], primary_document="")
            with mock.patch.object(build, "fetch_info_table", return_value=f["info_table"]), \
                    mock.patch.object(build, "fetch_primary_doc", return_value=f["primary_doc"]):
                q = build.load_filing(f["cik"], meta)
            cusip, dollars = want[f["accession"]]
            line = next(h for h in q["holdings"] if h["cusip"] == cusip)
            self.assertEqual((f["name"], q["total_value"], line["value"], line["value_as_filed"], q["cover_total"],
                              q["values_in_thousands"]), (f["name"], dollars, dollars, dollars, dollars, False))

    def test_thousands_still_read_where_prices_say_so(self):
        from ingest.parse import priced_as_dollars

        aura = [("05153U107", 46_314_000, 6_922_870)]  # $6.69 a share as filed, $6,690 x1000
        self.assertTrue(priced_as_dollars(aura, "2026-05-14"))
        self.assertFalse(priced_as_dollars(aura, "2022-11-14"))  # before 2023 values were $000s: x1000 stands
        # A 2023+ filer still in $000s (cover in $000s too): 10,000 sh at $150 filed as 1,500.
        self.assertFalse(priced_as_dollars([("594918104", 1_500, 10_000)], "2026-11-14"))
        self.assertFalse(priced_as_dollars([("084670108", 7_350, 10)], "2026-11-14"))  # BRK.A is not a price signal
        self.assertFalse(priced_as_dollars([], "2026-11-14"))  # no priced share line: the size rule stands


class DollarsAsFiledTest(unittest.TestCase):
    """Books in dollars as filed whose cheap lines made unit_fix (or the size rule) read them as thousands: their
    lines price at the other filers' median and sum to the cover. A filer still in $000s keeps its reading."""

    @classmethod
    def setUpClass(cls):
        import json
        fx = json.loads((Path(__file__).parent / "fixtures_units_a_2026.json").read_text())
        cls.cons = {(q, c): px for q, prices in fx["consensus"].items() for c, px in prices.items()}
        cls.filings = {f["name"]: f for f in fx["filings"]}

    def read(self, name, cover=True):
        from unittest import mock
        from ingest import build
        from ingest.edgar import FilingMeta
        f = self.filings[name]
        meta = FilingMeta(cik=f["cik"], accession=f["accession"], form="13F-HR", filing_date=f["filing_date"],
                          report_date=f["report_date"], primary_document="")
        with mock.patch.object(build, "fetch_info_table", return_value=f["info_table"]), \
                mock.patch.object(build, "fetch_primary_doc", return_value=f["primary_doc"] if cover else None), \
                mock.patch.dict(build.CONSENSUS, self.cons, clear=True):
            return build.load_filing(f["cik"], meta)

    def test_live_read_keeps_dollars(self):
        # (total, one line's cusip and value): the cover page's tableValueTotal and the line as filed
        want = {"Decagon Asset Management 2026Q3": (651_245_103, "918090101", 51_268_793),  # UTZ, read $51.3B
                "HG Vora Capital Management 2026Q3": (41_005_253, "34988V106", 1_524_253),  # FOSL, read $1.52B
                "Lennar 2026Q3": (32_252_140, "683712103", 32_077_493)}  # OPEN at $2.37, read $32.1B
        for name, (total, cusip, value) in want.items():
            q = self.read(name)
            line = next(h for h in q["holdings"] if h["cusip"] == cusip and not h["put_call"])
            self.assertEqual((name, q["total_value"], line["value"], q["cover_total"], q["values_in_thousands"],
                              q["unit_fix"]), (name, total, value, total, False, 1.0))

    def test_no_cover_falls_back_to_consensus(self):
        q = self.read("WAFRA 2026Q3", cover=False)  # one line, $1.25 a share as filed = its peers'; no cover page
        self.assertEqual((q["total_value"], q["cover_total"], q["values_in_thousands"]), (3_125_000, None, False))

    def test_thousands_filer_keeps_its_reading(self):
        q = self.read("Baupost Group 2026Q3")  # lines = cover in $000s, AMZN filed at $0.25 a share
        amzn = next(h for h in q["holdings"] if h["cusip"] == "023135106")
        self.assertEqual((q["total_value"], q["values_in_thousands"], amzn["value"]), (5_045_853_000, True, 932_781_000))
        self.cons, cons = {}, self.cons  # no peer prices for the quarter (2025Q1): lines = cover decides nothing
        try:
            self.assertEqual(self.read("Baupost Group 2026Q3")["total_value"], 5_045_853_000)
        finally:
            self.cons = cons

    def test_data_set_book_keeps_dollars(self):
        from unittest import mock
        from ingest import build, datasets
        from ingest.parse import parse_info_table
        f = self.filings["Lepercq De Neuflize 2026Q2"]
        rows: dict = {}
        for r in parse_info_table(f["info_table"]):
            typ = "PRN" if r.shares_type == "PRN" else "SH"
            row = rows.setdefault((r.cusip, r.put_call or "", typ), [r.issuer, r.title, r.cusip, r.put_call, 0.0, 0.0, typ])
            row[4] += r.shares
            row[5] += r.value
        base = {"cik": f["cik"], "name": "Lepercq", "form": "13F-HR", "accession": f["accession"],
                "filing_date": f["filing_date"]}
        with mock.patch.dict(build.CONSENSUS, self.cons, clear=True):
            b = datasets.book("2026Q2", base, [], {f["accession"]: rows}, {})
        self.assertEqual((b["total_value"], b["unit_fix"], b["values_in_thousands"]), (157_528_431, 1.0, False))

    def stored(self, name, quarter, cover):
        """The book as stored before the rule: every line x1000, the cover scaled with it."""
        from ingest.parse import parse_info_table
        f = self.filings[name]
        cols = ["cusip", "put_call", "shares", "shares_type", "value", "value_as_filed", "value_scale", "value_adjusted"]
        rows = [[r.cusip, r.put_call, r.shares, r.shares_type or "SH", r.value * 1000, r.value, 1000.0, True]
                for r in parse_info_table(f["info_table"])]
        return {"ok": True, "quarter": quarter, "accession": f["accession"], "filing_date": f["filing_date"],
                "cover_total": cover, "values_in_thousands": True, "unit_fix": 1.0, "columns": cols, "rows": rows,
                "total_value": sum(r[4] for r in rows)}

    def test_stored_x1000_books_are_rewritten_as_filed_once(self):
        from unittest import mock
        from ingest import build, bulk
        lennar = self.stored("Lennar 2026Q3", "2026Q3", 32_252_140_000.0)
        baupost = self.stored("Baupost Group 2026Q3", "2026Q3", 5_045_853_000.0)  # in $000s: x1000 is right
        with mock.patch.dict(build.CONSENSUS, self.cons, clear=True):
            self.assertTrue(bulk.read_x1000_in_dollars(lennar))
            self.assertFalse(bulk.read_x1000_in_dollars(baupost))
            new = bulk.as_filed_in_dollars(lennar)
            self.assertEqual((new["total_value"], new["cover_total"], new["values_in_thousands"], new["unit_fix"]),
                             (32_252_140, 32_252_140.0, False, 1.0))
            self.assertFalse(bulk.read_x1000_in_dollars(new))  # rewritten once: not flagged again

    def test_too_few_priced_lines_decide_nothing(self):
        from unittest import mock
        from ingest import build, bulk
        from ingest.parse import dollars_as_filed
        # One share line the peers price decides (WAFRA); none decides nothing, whatever the cover says.
        self.assertTrue(dollars_as_filed([("18270D106", 3_125_000, 2_500_000)], "2026Q3", {("2026Q3", "18270D106"): 1.25},
                                         "2026-11-10"))
        unpriced = [("18270D106", 3_125_000, 2_500_000), ("084670108", 7_350_000, 10)]  # no consensus; BRK.A never counts
        self.assertFalse(dollars_as_filed(unpriced, "2026Q3", {("2026Q3", "084670108"): 735_000.0}, "2026-11-10"))
        lennar = self.stored("Lennar 2026Q3", "2026Q3", 32_252_140_000.0)
        with mock.patch.dict(build.CONSENSUS, {}, clear=True):  # stored x1000, no line priced: stays as stored
            self.assertFalse(bulk.read_x1000_in_dollars(lennar))


class DryRunFormatTest(unittest.TestCase):
    def test_cache_format_is_5_unless_a_dry_run_sets_it(self):
        import os
        import subprocess
        code = "from ingest import build; print(build.CACHE_FORMAT)"
        env = {k: v for k, v in os.environ.items() if k != "COPYBOOK_DRYRUN_CACHE_FORMAT"}
        run = lambda e: subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=e, capture_output=True, text=True,
                                       check=True).stdout.strip()
        self.assertEqual(run(env), "5")  # the data workflow never sets it: the refetch is a format bump of its own
        self.assertEqual(run(env | {"COPYBOOK_DRYRUN_CACHE_FORMAT": ""}), "5")
        self.assertEqual(run(env | {"COPYBOOK_DRYRUN_CACHE_FORMAT": "6"}), "6")  # read-only refetch dry run only
