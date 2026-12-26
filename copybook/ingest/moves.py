#!/usr/bin/env python3
"""Quarter-over-quarter changes for every 13F filer's latest book (data/f shards).

Each filer shard f/{cik}.json holds its latest quarter q. Its full book (fb/{q}/{cik}.json,
or the shard itself when complete) is compared with the previous quarter's full book
fb/{q-1}/{cik}.json by the curated ingest's rules: split-adjusted prior shares, exited
positions as value-0 rows, value_delta at this quarter's price. fb/ keeps every quarter,
so when a filer's next 13F replaces its shard the quarter before stays the baseline.

Free (Pages, in the shard): prev_quarter, change counts and the top TOP buys and sells.
Paid (data/fq/{q}/{cik}.json, uploaded as R2 fb/{q}/{cik}.json and served by the Copy API
as /v1/filers/{cik}/holdings/{q}): the full book in the shard's columnar layout plus change
columns for every position, exited rows included.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ingest import build
from ingest import splits as sp
from ingest.datasets import prev_quarter
from ingest.enrich import enrich_doc
from ingest.filer_types import signature
from ingest.bulk import FB_COLUMNS
from ingest.parse import (_ADR, _DEP_PREFERRED, ABOVE_20K, DOLLARS_FROM, consensus_prices, cusip_check_ok, debt_cusip,
                          dollars_as_filed, not_common, thousands_as_filed, unit_verdict)

WEB = Path(os.environ.get("COPYBOOK_WEB_DIR") or (ROOT / "web"))
DATA = WEB / "data"
TOP = 10
MOVE_COLUMNS = ("ticker", "issuer", "cusip", "put_call", "shares", "prev_shares", "value", "value_delta", "change")
FULL_COLUMNS = ("row_type", "ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type", "prev_shares", "prev_value",
                "change", "share_change", "value_delta", "pct_of_book", "delta_pct_of_book", "prev_shares_as_filed",
                "split_ratio", "value_as_filed", "price_outlier", "suspect_units", "suspect_units_basis", "suspect_reason", "prev_cusip",
                "source_accession", "first_disclosed_at", "value_scale", "value_adjusted", "value_delta_basis", "unreliable",
                "value_change", "shares_basis", "shares_as_filed", "option_held", "option_ratio", "cusip_pair", "filed_cusip", "filed_price", "matched_cusip", "held_reason")


SECS: dict[str, dict] = {}
NO_PRIOR: dict[str, dict] = {}  # cik -> latest full book with no prior quarter (served with its unit check, no changes)
PERIOD: dict[str, str] = {}  # cik -> quarter of the book in LATEST when it is not the shard's own
NETS: dict[str, tuple] = {}  # issuer6 -> (net_quarter, hl/ counts.net), for the parity check against changes/
BASIS: dict[tuple, set] = {}  # (issuer6, cik) -> value_delta_basis of its lines in the issuer
LINES: dict[tuple, list] = {}  # (issuer6, cik) -> [lines, value_delta of lines priced by the value difference]
REPRICED: dict[str, list] = {}  # issuer6 -> rows whose trade from the row's own fields differs from value_delta
LATEST: dict[str, list[dict]] = {}  # cik -> rows of its latest full book (with changes when the prior is on file)
EQUITY: dict[str, float] = {}  # cik -> value of its share positions (SH, no options, no PRN): the weight denominator
FILING: dict[str, dict] = {}  # cik -> the filing behind its LATEST book (accession, filing_date, accepted_at)
ACCEPTED: dict[str, str] = {}  # accession -> EDGAR acceptance time (accepted.py)


def filing(b: dict) -> dict:
    from ingest.export import original  # the quarter's original 13F-HR, as in bulk's original_accession
    acc = b.get("accession")
    return {"accession": acc, "filing_date": b.get("filing_date"),
            "accepted_at": b.get("accepted_at") or ACCEPTED.get(acc or ""), "original_accession": original(b) or acc}
# Count blocks next to `counts` in hl/: smart = hedge funds and long-only managers, hedge_fund alone.
LENSES = {"smart": {"hedge_fund", "long_only", "active"}, "hedge_fund": {"hedge_fund"}}
HL_SCHEMA = 6  # bump when hl/ rows change shape or rules: a curated run then rebuilds hl/ (--schema-stale). 4: Nov 11 P1
# rules (options band, split sides, sign_mismatch, debt CUSIPs out of holder rows). 5: per-class trades, classes[],
# shares_unit, shares null across classes with no conversion ratio. 6: hl/ rows unchanged; per-class hlc/{cusip9}.json
# on Pages and in R2 and hl/index.json classes are complete (payments serves per class on schema >= 6)
HOLDERS_TOP = 25  # public rows per stock in hl/; the full list (hlf/, R2 hl/) is paid
SITE_TOP = 500  # hlr/: rows per stock for the site's d/h pages (as before, now from full books), plus every
SITE_PARTS = 4  # hedge-fund and long-only holder, so the lens lists and counts are complete
CONS: dict[tuple[str, str], float] = {}  # (quarter, cusip) -> median implied price over every filer
# (cik, quarter, cusip): lines a curated book refused to rescale x1000 (build.fix_with_consensus: its cover total equals
# the lines as filed). The fb/ copy has no cover total, so it follows that verdict (Mizuho Securities USA 2026Q3 ON, AKAM).
REJECTED: set[tuple[str, str, str]] = set()
DEBT_LINES: set[tuple[str, str]] = set()  # (issuer6, cik): a debt CUSIP filed as shares, once summed by prefix
UNCLASSED: dict[str, int] = {}
FB_KEEP = set(FB_COLUMNS) | {"display_name", "sector"}  # plain full-book columns (bulk.FB_COLUMNS, enrich's labels)
CLASS_SUM_MAX = 10  # more held class_sum_mismatch rows than this fail the run (lead, Nov 11)
CLASS_SUM_OFF: list[dict] = []  # (issuer6, cik, row value_delta, classes' sum): rows held because the two differ
PAIRS: dict[tuple, dict] = {}  # (issuer6, cik) -> cusip_pair, filed_cusip, filed_price, matched_cusip (ORCL Mizuho)
COUNTED: dict[tuple, tuple] = {}  # (cik, cusip) -> (counted $ or None if held, side, reason): what changes/ carries
HLQ: dict[str, str] = {}  # cik -> the period of its hl/ row
NETQ: dict[str, dict] = {}  # issuer6 -> hl/ counts.net_by_period, for the hard parity gate against changes/
TRADES = ("new", "added", "trimmed", "exited")
CHECK_HELD: list[tuple] = []  # (value, cik, filed CUSIP, issuer): lines held cusip_check_digit this run
GATE_OFF: list[dict] = []  # issuers whose counts or net differ from their own rows: hl/ is then not rewritten
CLS: dict[tuple, dict] = {}  # (issuer6, cik) -> {cusip: that share class's shares, prior, value, value_delta, changes}
# A filed conversion ratio between share classes: shares in that class's unit (Berkshire's charter: one Class A share
# converts into 1,500 Class B). Classes without one (GOOG/GOOGL) have no common share unit.
CLASS_UNITS = {"084670108": ("BRK.B", 1500.0), "084670702": ("BRK.B", 1.0)}
# The filing that states each conversion right: Berkshire Hathaway's 10-K (Class A convertible into 1,500 Class B).
CLASS_RATIO_SOURCE = {"BRK.B": "0001193125-26-083899"}


def both_listed(cusips: list[str]) -> bool:
    """Every CUSIP is on the same quarter's SEC 13(f) list and not deleted there: distinct live securities (GOOG and
    GOOGL), never one position re-coded. With no list read this run, two CUSIPs that each have a ticker count as live."""
    for rows in LISTS.values():
        if all(c in rows and rows[c][0] != "D" for c in cusips):
            return True
    return not LISTS and all((SECS.get(c) or {}).get("ticker") for c in cusips)


def class_change(k: dict, known: bool) -> str | None:
    """One share class's change in a multi-class row."""
    if k["side"] in ("shares", "both") and not ({"new", "exited"} & k["changes"]):
        return "unknown"
    if not known:
        return None
    sh, ps = k["shares"], k["prev_shares"]
    return ("exited" if sh <= 0 else "new" if ps <= 0 else "added" if sh > ps + 0.5 else "trimmed" if sh < ps - 0.5
            else "unchanged")


def issuer_change(clean: list[dict], known: bool) -> str | None:
    """A multi-class row's change from its counted classes' own changes (class_change), so an "unchanged" row never
    has a class with a trade: one word when they agree (all new: new; all exited: exited), "mixed" when they move
    opposite ways (net_direction then gives the dollar sign)."""
    if not known:
        return None
    ch = [k["change"] for k in clean]
    if all(c == "new" for c in ch):
        return "new"
    if all(c == "exited" for c in ch):
        return "exited"
    dirs = {+1 if c in ("new", "added") else -1 if c in ("exited", "trimmed") else 0 for c in ch} - {0}
    return "unchanged" if not dirs else "mixed" if len(dirs) > 1 else "added" if dirs == {1} else "trimmed"


BAND = (0.8, 1.25)  # the options band: a price "matches" another within it


# Separate funds under one CUSIP6 (VanEck ETF Trust 92189F: SMH, GDX, MOAT; Direxion 25460G; Roundhill 77926X) are not
# share classes, read from SEC data only: the filed title of class or issuer name names an ETF, ETN, fund, trust
# series or shares of beneficial interest.
_FUND = re.compile(r"\b(ETFS?|ETNS?|FUNDS?|FDS?|SH(ARE)?S? BEN(EFICIAL)? INT(EREST)?|BENEFICIAL INT|SER(IES)? TR(UST)?|"
                   r"ETF TR(UST)?|SHS TR(UST)?|EXCHANGE TRADED|ISHARES|SPDR|PROSHARES|INVESCO QQQ)\b")
# A line that reads as one company's share class: CL A, CLASS B, CAP STK CL C, COM SER A (tracking stocks), in its
# title, its issuer name (McMill 2026Q2/A files both Berkshire lines as title "Equity", issuer "BERKSHIRE HATHAWAY
# CLASS B" and "BERKSHIRE HATHAWAY INC DCLASS A") or SEC's 13(f) list description for the CUSIP ("CL B NEW").
_SHARE_CLASS = re.compile(r"(\bCL|CLASS|\bSER|\bSERIES)\s+[A-K]\b")  # a space: "CLI" and "CLE" in fund names aren't classes


def _class_text(k: dict) -> str:
    listed = next((rows[k["cusip"]][1] for _, rows in sorted(LISTS.items(), reverse=True) if k["cusip"] in rows), "")
    return f"{k.get('title') or ''} | {k.get('issuer') or ''} | {listed}".upper()


def _listed(cusip: str) -> tuple[str, str] | None:
    """(description, issuer name) on the newest SEC 13(f) list read this run that carries the CUSIP."""
    for _, rows in sorted(LISTS.items(), reverse=True):
        r = rows.get(cusip)
        if r:
            return r[1].upper(), (r[2] if len(r) > 2 else "").upper()
    return None


# How SEC's 13(f) list describes a company's own securities: common, a share class, ordinary shares, ADRs, a REIT's or
# closed-end fund's shares of beneficial interest, and the warrants, rights and units beside them.
_COMPANY = re.compile(r"^(COM\b|COMMON|CL\s*[A-K]\b|CLASS\s+[A-K]\b|CAP STK|SHS\b|ORD\b|ADR\b|"
                      r"SH(S)? BEN INT|COM SH|UNIT\b|\*W EXP|RIGHT\b|WTS?\b|PFD|DEP SHS|PERP PFD|CONV PFD|"
                      # foreign issuers (Nov 20: 4babefa put TSM, BABA, SONY and ~100 more ADRs beside their puts in
                      # funds): SPONSORED ADS, SPONSORD ADS, SPON ADS, SP ADR NON VTG, ADS, AMERICAN DEPOSIT,
                      # NY REGISTRY, NAMEN AKT, REGISTERED SHS, ORDINARY SHARES, SUB VTG SHS, LP INT UNIT
                      r"SP(ON(S|SORE?D)?)? (ADR|ADS|GDS)|ADS\b|AMERICAN DEP|N ?Y REGISTRY|NAMEN AKT|REGISTERED SH|"
                      r"ORDINARY|USD ORD|SUB VTG|LP INT|LTD PARTNR)")


_PUTCALL = re.compile(r"^(PUT|CALL)\b")


def fund_series(lines) -> bool:
    """An issuer code whose lines are separate funds (VanEck ETF Trust 92189F), never one company's securities.
    Judged per code over every filer's lines, SEC's 13(f) list first (Nov 20: one filer's fund-like line put Alphabet
    02079K, Berkshire 084670, Fox 35137L, Amazon 023135 and 33 more in funds):
    - any listed CUSIP described as a share class (CL A, CAP STK CL C, CL B NEW): not funds;
    - else funds when a listed CUSIP is described as something other than a company's own securities (COM, ORD,
      ADR, warrants, rights, units, preferreds, options): a fund (CORE S&P500 ETF, SEMICONDUCTR ETF). When the code
      also lists a company security, two such fund listings are needed: never a company's common beside its
      warrants, or a single trust's units beside its options (SPY 78462F);
    - with no CUSIP listed: funds when a ticker under the code is on SEC's mutual fund ticker list, else when most
      filers' lines read as a fund by title and issuer name."""
    lines = list(lines)
    listed = {k["cusip"]: x for k in lines if k.get("cusip") and (x := _listed(k["cusip"]))}
    if listed:
        if any(_SHARE_CLASS.search(d) for d, _ in listed.values()):
            return False
        fundlike = sum(not (_COMPANY.search(d) or _PUTCALL.search(d)) for d, _ in listed.values())
        company = any(_COMPANY.search(d) for d, _ in listed.values())
        return fundlike >= (2 if company else 1)
    if any((k.get("ticker") or "").upper() in MF_TICKERS for k in lines):
        return True  # SEC's mutual fund ticker list (company_tickers_mf.json) names one of its classes
    votes = [bool(_FUND.search(f"{k.get('title') or ''} | {k.get('issuer') or ''}".upper())) for k in lines]
    return 2 * sum(votes) > len(votes)


def fund_codes() -> set[str]:
    """Issuer codes that are fund series, from every filer's lines in CLS."""
    by: dict[str, list] = {}
    for (code, _), cl in CLS.items():
        by.setdefault(code, []).extend(cl.values())
    return {code for code, ls in by.items() if fund_series(ls)}


def share_class(k: dict) -> bool:
    return bool(_SHARE_CLASS.search(_class_text(k)))


def class_holds(cls: dict, known: bool, fund: bool | None = None) -> str | None:
    """Hold share classes that can't be traded as filed (lead and quant, Nov 11), each on its class (side, reason):
    a class with value and no shares (Boreal Capital files ETF sleeves as 0 SH,
    $1.3M; the single-line rule's zero_shares). Returns "class_swap" when two of the filer's share classes trade places
    between quarters (McMill Wealth 2026Q2 13F-HR/A 0002056447-26-000004: 084670108 at $500 a share, 084670702 at
    $748K): each one's prior price matches the other's current price and not its own. Only that pair is held (lead,
    Nov 20); the issuer's other classes stay counted. Only pairs whose titles both read as share classes are compared,
    and never in an issuer whose lines are separate funds: with 20+ ETFs in one CUSIP6 some pair crosses in the band by
    chance (Morgan Stanley 2026Q3 92189F held $4.6B of SMH, GDX, MOAT and others as class_swap)."""
    for k in cls.values():  # option-style and check-digit CUSIPs are held per line (write_holders)
        if (k["shares"] <= 0 < k["value"]) or (known and k["prev_shares"] <= 0 < k["prev_value"]):
            k["side"], k["reason"] = "both", k["reason"] if k["side"] else "zero_shares"
    if fund_series(cls.values()) if fund is None else fund:
        return None
    price = lambda v, s: v / s if s > 0 and v > 0 else None
    near = lambda a, b: a is not None and b is not None and BAND[0] <= a / b <= BAND[1]
    ks = [k for k in cls.values() if share_class(k)]  # held or not: a line the units guard held still shows the swap
    swapped = False
    for i, a in enumerate(ks):
        for b in ks[i + 1:]:
            pa, pb = price(a["prev_value"], a["prev_shares"]), price(b["prev_value"], b["prev_shares"])
            ca, cb = price(a["value"], a["shares"]), price(b["value"], b["shares"])
            if near(pa, cb) and near(pb, ca) and not near(pa, ca) and not near(pb, cb):
                for k in (a, b):
                    k["side"], k["reason"] = "both", "class_swap"
                swapped = True
    return "class_swap" if swapped else None


PARITY: dict = {}  # quality.json parity: hl/ net = the sum of counted changes/ rows (the hard gate's result)
HL_REASONS = ("class_swap", "zero_shares", "option_cusip_no_putcall", "cusip_check_digit", "possible_cusip_change",
              "class_sum_mismatch")
DEFER: list[tuple] = []  # (base, prev_quarter, rows): latest-book fq/ files, written after hl/'s holds
FIXED = [0]  # quarter -> suspect_units rows that reached write_full with no unreliable class


def books_of(q: str, b: dict):
    cols = b["columns"]
    ci, vi, si, pi = (cols.index(k) for k in ("cusip", "value", "shares", "put_call"))
    ti = cols.index("shares_type") if "shares_type" in cols else None
    yield q, [(r[ci], r[vi] or 0, r[si] or 0, r[pi]) for r in b["rows"] if ti is None or r[ti] != "PRN"]


def outlier(price: float, cusip: str, consensus: float | None) -> bool:
    """A line priced far from every other filer's (or absurdly high with nothing to compare): kept as filed,
    flagged, and left out of cross-filer rankings."""
    if consensus:
        return not (1 / 50 <= price / consensus <= 50)
    return price > 20_000 and cusip not in ABOVE_20K


def load_consensus(quarters: set[str]) -> None:
    """Median implied price per CUSIP from every filer's full book, for the cross-filer unit check."""
    def books():
        for q in sorted(quarters):
            have = set()
            for p in (DATA / "fb" / q).glob("*.json"):
                have.add(p.stem)
                b = read(p)
                if not b or not b.get("ok"):
                    continue
                cols = b["columns"]
                ci, vi, si, pi = (cols.index(k) for k in ("cusip", "value", "shares", "put_call"))
                ti = cols.index("shares_type") if "shares_type" in cols else None
                yield q, [(r[ci], r[vi] or 0, r[si] or 0, r[pi]) for r in b["rows"]
                          if ti is None or r[ti] != "PRN"]
            for p in (DATA / "f").glob("*.json"):  # filers of q with no full book yet (data set not out)
                if p.stem in have:
                    continue
                b = read(p)
                if b and b.get("ok") and b.get("quarter") == q:
                    yield from books_of(q, b)
    CONS.update(consensus_prices(books()))


def book(rec: dict | None) -> dict | None:
    if not rec or not rec.get("ok"):
        return None
    cols = rec["columns"]
    # The book's own columns only: a change-column copy (fq/, as gene stores a filer's latest quarter under fb/) must
    # not carry last build's change, value_delta or unreliable into this one.
    keep = [i for i, c in enumerate(cols) if c in FB_KEEP]
    rows = [{cols[i]: r[i] for i in keep} for r in rec.get("rows") or []]
    # In dollars as filed by the book's own prices (parse.dollars_as_filed), for every quarter: REJECTED holds only the
    # newest quarter's verdicts (enrich's f/ shards, curated books), so a past quarter's dollar book had a line priced
    # ~1/1000 of the peers rescaled x1000 and served (hq/2026Q1, Dec 1: Diamant COST $6.73B filed $6.73M with shares =
    # its value, Clear Point BRK.B $709M filed $709K). Such a line is held, as enrich holds it in the newest quarter.
    # A book whose prices decide neither way (Diamant 2026Q1: most lines filed with shares = value) holds such a line
    # too: x1000 only when the book itself prices as a $000s filer, never on one line's price alone.
    lines = [(h.get("cusip"), h["value_as_filed"] if h.get("value_as_filed") is not None else h.get("value") or 0,
              h.get("shares") or 0) for h in rows if not h.get("put_call") and (h.get("shares_type") or "SH") == "SH"]
    q0 = rec.get("quarter") or ""
    dollars = dollars_as_filed(lines, q0, CONS, rec.get("filing_date") or "") or not (
        (rec.get("filing_date") or "") < DOLLARS_FROM or thousands_as_filed(lines, q0, CONS))
    # The book's own unit factor (median value / value as filed): a line ingest divided by 1000 on top of it
    # (parse.row_overstated, a share line over $20k) sits at ~1/1000 of it.
    sc = sorted(h["value"] / h["value_as_filed"] for h in rows
                if (h.get("value") or 0) > 0 and (h.get("value_as_filed") or 0) > 0)
    book_scale = sc[len(sc) // 2] if sc else None
    for h in rows:
        h.setdefault("put_call", None)
        h["shares_type"] = h.get("shares_type") or "SH"
        if h["shares_type"] == "PRN":  # notes: principal amount, never shares
            h["principal_amount"], h["shares"] = h.get("shares") or 0, 0
        h["ticker"] = h.get("ticker") or (SECS.get(h.get("cusip") or "") or {}).get("ticker")
        if not h["put_call"] and h["shares_type"] == "SH" and h.get("shares") and h.get("value"):
            # The same rule as curated books (parse.unit_verdict); this copy has no cover total, so REJECTED carries
            # the in-dollars verdict that build.py (curated) or enrich.py (f/ shards) reached for the filing.
            f, rejected = unit_verdict(h["value"] / h["shares"], CONS.get((rec.get("quarter"), h.get("cusip"))),
                                       dollars or (rec.get("cik"), rec.get("quarter"), h.get("cusip")) in REJECTED)
            if rejected:
                h["price_outlier"], h["value_rescale"] = True, "rejected"
            if f != 1.0:  # a line filed in thousands (or 1000x too large) against every other filer's price
                if h.get("value_as_filed") is None:  # the book's own as-filed value wins when it has one
                    h["value_as_filed"] = h["value"]
                h["value"], h["value_adjusted"] = h["value"] * f, True
                h["value_scale"] = float(f"{h['value'] / h['value_as_filed']:.6g}") if h["value_as_filed"] else None
                FIXED[0] += 1
            q = rec.get("quarter") or ""
            near = CONS.get((q, h.get("cusip"))) or CONS.get((prev_quarter(q) if q else "", h.get("cusip")))
            if book_scale and (h.get("value_as_filed") or 0) > 0 and h["value"] / h["value_as_filed"] <= 0.002 * book_scale \
                    and not (near and 0.5 <= h["value"] / h["shares"] / near <= 2):
                # divided by 1000 at ingest and not at the peers' price (or none to check): held at no value, never
                # served 1000x too low (hq/2026Q1, Dec 1: BMO ESLT $1.05M served, $1.05B filed; First Merchants'
                # unlisted lines). At the peers' price the division was right and the line stands. price_outlier alone
                # (no value_rescale) holds its value side: build.unreliable_side "value", hq/ value 0, even when the
                # cross-filer guard also marks it suspect_units (dry run 46687065151: 20 such rows kept their value).
                h["price_outlier"], h["value_divided"] = True, True
            if outlier(h["value"] / h["shares"], h.get("cusip") or "", near):
                h["price_outlier"] = True
    q = {k: v for k, v in rec.items() if k not in ("rows", "columns")} | {"holdings": rows}
    return build.apply_weights(q)


def read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


def write(path: Path, body: dict) -> bool:
    return write_text(path, json.dumps(body, separators=(",", ":")) + "\n")


def write_text(path: Path, text: str) -> bool:
    if path.exists() and path.read_text() == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return True


def changes(shard: dict, prior_rec: dict | None = None, cur_rec: dict | None = None) -> tuple[dict, list[dict]] | None:
    """(public summary, full change rows) for one shard, or None without a prior quarter. write_quarters passes the
    book it already read (cur_rec) and, when fb/ has no quarter before, the SEC data set's book (prior_rec)."""
    q = shard.get("quarter")
    if not (shard.get("ok") and q):
        return None
    pq = prev_quarter(q)
    cur = book(cur_rec or read(DATA / "fb" / q / f"{shard['cik']}.json") or (None if shard.get("truncated") else shard))
    if cur is not None and cur.get("equity_value"):
        EQUITY[shard["cik"]] = round(cur["equity_value"])
    prev = book(read(DATA / "fb" / pq / f"{shard['cik']}.json") or prior_rec)
    if cur is None:  # latest book only as a truncated public shard: its newest full book stands in
        if prev is not None:
            LATEST[shard["cik"]] = build.with_changes(prev, None)  # the units guard runs here too
            PERIOD[shard["cik"]] = pq
            FILING[shard["cik"]] = filing(prev)
        return None
    if prev is None:  # holdings only: still counted as holders, with no change
        LATEST[shard["cik"]] = build.with_changes(cur, None)  # no change, but the cross-filer units guard runs
        NO_PRIOR[shard["cik"]] = cur
        FILING[shard["cik"]] = filing(cur | {k: shard[k] for k in ("accession", "filing_date", "accepted_at") if shard.get(k)})
        return None
    rows = build.with_changes(cur, prev)
    odd = {(h["cusip"], h["put_call"] or "") for h in cur["holdings"] + prev["holdings"] if h.get("price_outlier")}
    for r in rows:
        # A trade bigger than 5x both the old and the new position can only come from a mis-filed line.
        big = 5 * max(r.get("value") or 0, r.get("prev_value") or 0)
        if (r["cusip"], r.get("put_call") or "") in odd or abs(r.get("value_delta") or 0) > big:
            r["price_outlier"] = True
    rows = [build.hold(r, q) if r.get("price_outlier") else r for r in rows]  # only the reliable side, no $
    EQUITY[shard["cik"]] = build.counted(rows)[1] or EQUITY.get(shard["cik"])  # weights without held lines' value
    moved = [r for r in rows if r["change"] not in ("unchanged", None) and not r.get("put_call")
             and not r.get("price_outlier") and not r.get("suspect_units")]
    counts = {c: sum(1 for r in rows if r["change"] == c and not r.get("put_call"))
              for c in ("new", "added", "trimmed", "exited", "unchanged")}
    pick = lambda r: [r.get(k) if k not in ("shares", "prev_shares", "value", "value_delta") else int(round(r.get(k) or 0))
                      for k in MOVE_COLUMNS]
    buys = sorted((r for r in moved if r["change"] in ("new", "added")), key=lambda r: -r["value_delta"])[:TOP]
    sells = sorted((r for r in moved if r["change"] in ("trimmed", "exited")), key=lambda r: r["value_delta"])[:TOP]
    LATEST[shard["cik"]] = rows
    FILING[shard["cik"]] = filing(cur | {k: shard[k] for k in ("accession", "filing_date", "accepted_at") if shard.get(k)})
    summary = {
        "prev_quarter": pq,
        "changes": counts,
        "moves": {"columns": list(MOVE_COLUMNS), "bought": [pick(r) for r in buys], "sold": [pick(r) for r in sells]},
    }
    return summary, rows


CHANGE_COLUMNS = ("cik", "slug", "filer_name", "curated", "type", "cusip", "ticker", "issuer", "put_call", "change",
                  "shares", "prev_shares", "share_change", "value", "value_delta", "accession", "accepted_at", "value_delta_basis",
                  "shares_basis", "cusip_pair", "filed_cusip", "filed_price", "matched_cusip", "unreliable",
                  "held_reason")  # "contracts": an option line filed in contracts, shares x100 (BNP Paribas FM)
CHANGES_MAX = 20_000  # largest |value_delta| per quarter; the Worker parses the whole file


class StagedFiles:
    """write_holders' output files, serialized to a staging folder as they are built and written into place only
    once its gates pass (commit), or dropped (discard). Holding every hl/ and hlf/ body in RAM until the gate took a
    full run's moves.py from 8 GB to past 16 GB (measurement, Dec 6)."""

    def __init__(self, folder: Path):
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        self.dir, self.files = folder, []

    def add(self, path: Path, body: dict) -> None:
        staged = self.dir / f"{len(self.files)}.json"
        staged.write_text(json.dumps(body, separators=(",", ":")) + "\n")
        self.files.append((path, staged))

    def commit(self) -> None:
        for path, staged in self.files:
            write_text(path, staged.read_text())
        self.discard()

    def discard(self) -> None:
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)
        self.files = []


class SpillRows:
    """per_quarter on disk: {quarter: [change row]} kept as one gzipped JSON-lines file per quarter, read back one
    quarter at a time. A full run's ~1M change rows a quarter for 8 quarters held in RAM took N1's moves.py past
    18 GB (Dec 6). Rows are JSON values, so a row read back writes the same bytes as the row appended."""
    FLUSH = 20_000

    class _Appender:
        def __init__(self, owner, q):
            self.owner, self.q = owner, q

        def append(self, row):
            self.owner._append(self.q, row)

    def __init__(self, folder: Path):
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True)
        self.dir, self.buf, self.n = folder, {}, {}

    def _path(self, q: str) -> Path:
        return self.dir / f"{q}.jsonl.gz"

    def _append(self, q: str, row: list) -> None:
        self.n[q] = self.n.get(q, 0) + 1
        b = self.buf.setdefault(q, [])
        b.append(row)
        if len(b) >= self.FLUSH:
            self._flush(q)

    def _flush(self, q: str) -> None:
        import gzip
        rows = self.buf.pop(q, [])
        if rows:
            with gzip.open(self._path(q), "at", compresslevel=1) as f:
                f.writelines(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)

    def setdefault(self, q: str, _default=None) -> "SpillRows._Appender":
        self.n.setdefault(q, 0)
        return self._Appender(self, q)

    def __getitem__(self, q: str) -> list:
        import gzip
        if q not in self.n:
            raise KeyError(q)
        self._flush(q)
        if not self._path(q).exists():
            return []
        with gzip.open(self._path(q), "rt") as f:
            return [json.loads(line) for line in f]

    def __setitem__(self, q: str, rows: list) -> None:
        self.buf.pop(q, None)
        self._path(q).unlink(missing_ok=True)
        self.n[q] = 0
        for r in rows:
            self._append(q, r)

    def get(self, q: str, default=None):
        return self[q] if q in self.n else default

    def rows(self, q: str):
        """A quarter's rows one at a time, so a reader never holds the whole quarter (Dec 6: parity_gate's whole-quarter
        lists took moves.py past 18 GB)."""
        import gzip
        if q not in self.n:
            return
        self._flush(q)
        if self._path(q).exists():
            with gzip.open(self._path(q), "rt") as f:
                for line in f:
                    yield json.loads(line)

    def keep(self, q: str, pred) -> None:
        """Drops a quarter's rows that fail pred, line by line through a temporary file."""
        import gzip
        self._flush(q)
        src = self._path(q)
        if not src.exists():
            return
        tmp, n = self.dir / f"{q}.keep.gz", 0
        with gzip.open(src, "rt") as f, gzip.open(tmp, "wt", compresslevel=1) as out:
            for line in f:
                if pred(json.loads(line)):
                    out.write(line)
                    n += 1
        tmp.replace(src)
        self.n[q] = n

    def __contains__(self, q) -> bool:
        return q in self.n

    def __iter__(self):
        return iter(list(self.n))

    def __len__(self) -> int:
        return len(self.n)

    def items(self):
        for q in list(self.n):
            yield q, self[q]

    def clear(self) -> None:
        import shutil
        self.buf.clear()
        self.n.clear()
        shutil.rmtree(self.dir, ignore_errors=True)
        self.dir.mkdir(parents=True)


def quarter_rows(per_quarter, q: str):
    """A quarter's change rows: streamed from disk in a full run (SpillRows), the in-memory list in a curated run."""
    return per_quarter.rows(q) if isinstance(per_quarter, SpillRows) else iter(per_quarter.get(q, []))


def keep_rows(per_quarter, q: str, pred) -> None:
    """Keeps a quarter's change rows that pass pred (main's redo), without loading a spilled quarter whole."""
    if isinstance(per_quarter, SpillRows):
        per_quarter.keep(q, pred)
    else:
        per_quarter[q] = [r for r in per_quarter[q] if pred(r)]


def net_parity(per_quarter: dict[str, list[list]]) -> None:
    """hl/ counts.net (canonical) against the sum of the same quarter's changes/ rows per issuer (no options), so the
    two can't drift unseen. Logs the gap and its largest issuers; changes/ rows carry no title, so a preferred's
    trades count there and not in hl/."""
    sums: dict[str, float] = {}
    split: dict[str, list] = {}  # issuer6 -> [in-HLQ counted, in-HLQ held, outside HLQ, in-HLQ not_common, other]
    titles: dict[str, dict] = {}
    for q in {nq for nq, _ in NETS.values() if nq}:
        for r in quarter_rows(per_quarter, q):
            c = linked(r[5])
            if not r[8] and len(c) >= 6 and NETS.get(c[:6], (None,))[0] == q and not debt_cusip(c):
                v = r[14] or 0
                sums[c[:6]] = sums.get(c[:6], 0) + v
                s = split.setdefault(c[:6], [0, 0, 0, 0, 0])
                got = COUNTED.get((r[0], c))
                if HLQ.get(r[0]) != q:
                    s[2] += v
                elif got:
                    s[0 if got[0] is not None else 1] += v
                elif v:
                    if r[0] not in titles:
                        titles[r[0]] = {linked(x.get("cusip")): x.get("title") for x in LATEST.get(r[0]) or []}
                    s[3 if not_common_line(titles[r[0]].get(c), c) else 4] += v
    net_parity_proof(sums, split)
    off = sorted(((code, net, round(sums.get(code, 0))) for code, (nq, net) in NETS.items()
                  if abs(net - sums.get(code, 0)) > max(1e6, 0.001 * abs(net))), key=lambda x: -abs(x[1] - x[2]))
    print(f"moves: net parity: {len(NETS) - len(off)}/{len(NETS)} issuers' hl/ net equal their changes/ sum; "
          f"largest gaps (issuer, hl net, changes sum): {off[:8]}; " + "; ".join(
              f"{c} {NETS[c][1]} vs {round(sums.get(c, 0))}" for c in ("037833", "30233Q", "438516", "M8769Q") if c in NETS),
          flush=True)
    for c in ("037833", "30233Q", "26614N", "438516", "M8769Q"):
        nq = NETS.get(c, (None,))[0]
        rs = sorted((r for r in REPRICED.get(c, []) if r[2] == nq), key=lambda r: -abs(r[5] - r[4]))
        print(f"moves: net parity {c} {nq}: {len(rs)} rows where (shares - prev_shares) x value/shares != value_delta, "
              f"sum {sum(r[5] - r[4] for r in rs):+,}; " + "; ".join(
                  f"{r[0]} {r[1]} {r[3]} value_delta {r[4]:+,} row-priced {r[5]:+,} ({r[6]})" for r in rs[:12]), flush=True)


def net_parity_proof(sums: dict[str, float], split: dict[str, list]) -> list:
    """Report only (lead, Dec 12): every issuer net_parity shows a gap for must be explained, to the dollar, by the
    rows hl/ never counts by rule: filers whose hl/ row is another period, held lines, and not_common lines
    (preferreds, notes, units under the common's issuer code; the rule in write_holders). An issuer whose hl/ net
    differs from its in-period counted rows, or with other uncounted rows, is logged as unexplained."""
    gaps, bad = 0, []
    for code, (nq, net) in sorted(NETS.items()):
        if abs(net - sums.get(code, 0)) <= max(1e6, 0.001 * abs(net)):
            continue
        gaps += 1
        inq, held, out, nc, other = split.get(code, [0, 0, 0, 0, 0])
        if abs(net - inq) > 1 or abs(other) > 1:
            bad.append((code, nq, net, round(inq), round(out), round(held), round(nc), round(other)))
    print(f"moves: net parity proof (report only): {gaps} gap issuers; explained by outside-period, held and not_common "
          f"rows {gaps - len(bad)}; unexplained {len(bad)} (issuer, quarter, hl net, counted, outside, held, not_common, "
          f"other): {bad[:20]}", flush=True)
    return bad


def align(cik: str, rows: list[dict]) -> list[dict]:
    """A filer's latest-book lines as hl/ counts them (COUNTED): a line hl/ holds is held here too (unreliable, held_reason,
    no $), a counted line carries hl/'s trade. Lines hl/ never reads (options, notes, preferreds) are unchanged."""
    out, seen = list(rows), set()
    order = sorted(range(len(rows)), key=lambda i: (rows[i].get("change") not in TRADES, -abs(rows[i].get("value_delta") or 0)))
    for i in order:
        r = rows[i]
        if r.get("put_call") or r.get("shares_type") == "PRN":
            continue
        key = (cik, linked(r.get("cusip") or ""))
        got = COUNTED.get(key)
        if got is None:
            continue
        val, side, reason = got
        if val is None:
            out[i] = r | {"unreliable": r.get("unreliable") or side, "held_reason": r.get("held_reason") or reason,
                          "value_delta": 0, "value_delta_basis": None, "delta_pct_of_book": 0.0}
        else:
            out[i] = r | {"value_delta": 0 if key in seen else val}
            seen.add(key)
    return out


def parity_gate(per_quarter: dict[str, list[list]]) -> list:
    """Hard gate (lead, Nov 11): per issuer and period, hl/ net equals the sum of the counted changes/ rows of the
    lines hl/ reads. Returns the issuers where it doesn't."""
    sums: dict[str, dict] = {}
    for q in per_quarter:
        for r in quarter_rows(per_quarter, q):
            k = (r[0], linked(r[5]))
            if r[14] is not None and not r[8] and HLQ.get(r[0]) == q and (COUNTED.get(k) or (None,))[0] is not None:
                d = sums.setdefault(k[1][:6], {})
                d[q] = d.get(q, 0) + r[14]
    return [(code, byq, {q: v for q, v in sums.get(code, {}).items() if v}) for code, byq in NETQ.items()
            if byq != {q: v for q, v in sums.get(code, {}).items() if v}]


def write_changes(per_quarter: dict[str, list[list]]) -> None:
    """changes/{quarter}.json: every filer's moves in a report period (paid; R2 for /v1/changes)."""
    import heapq
    for q in per_quarter:
        total = [0]

        def counted(rows):
            for r in rows:
                total[0] += 1
                yield r
        # The CHANGES_MAX largest, held rows by position size. heapq.nsmallest is sorted(...)[:n] holding n rows: equal
        # keys keep their input order, as the stable full sort did (lead, Dec 7).
        rows = heapq.nsmallest(CHANGES_MAX, counted(quarter_rows(per_quarter, q)),
                               key=lambda r: -abs(r[14] if r[14] is not None else (r[13] or 0)))
        write(DATA / "changes" / f"{q}.json", {
            "quarter": q, "rows_total": total[0], "rows_kept": min(total[0], CHANGES_MAX),
            "note": "new, added, trimmed and exited positions of every 13F filer against its previous quarter, "
                    "split-adjusted, whole USD; the largest by |value_delta| when rows_total exceeds rows_kept",
            "columns": list(CHANGE_COLUMNS), "rows": rows[:CHANGES_MAX]})


HF_TOP = 100  # tickers per ranking in hedge_flow.json
RECENT_HOURS = 72  # recent_filings.json: hedge-fund 13F filings accepted in this window
RECENT_MOVES = 10  # largest moves per filing


def median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def linked(cusip: str) -> str:
    """A reissued CUSIP's new one (cusip_links.json), so a filer still on the old CUSIP counts under the stock."""
    c = (cusip or "").upper()
    return (build.cusip_links().get(c) or {}).get("new") or c


PAIRS: dict[tuple[str, str], set] = {}  # (old, new) -> filers whose rows show the reissue
MIN_LINK_FILERS = 10


def collect_reissues(cik: str, rows: list[dict]) -> None:
    """Evidence for a reissue in one filer's changes: a row linked by ticker (prev_cusip), or an exited line and a
    new line with the same shares and the same ticker or issuer name."""
    for r in rows:
        if r.get("prev_cusip") and not r.get("put_call"):
            PAIRS.setdefault((r["prev_cusip"], r["cusip"]), set()).add(cik)
    word = lambda r: (r.get("ticker") or "", ((r.get("issuer") or "").upper().split() or [""])[0])
    gone = [r for r in rows if r.get("change") == "exited" and not r.get("put_call") and (r.get("prev_shares") or 0) > 0]
    if not gone:
        return
    new = {}
    for r in rows:
        if r.get("change") == "new" and not r.get("put_call") and (r.get("shares") or 0) > 0:
            new.setdefault(round(r["shares"]), []).append(r)
    by_ticker = {}
    for ns in new.values():
        for n in ns:
            if word(n)[0]:
                by_ticker.setdefault(word(n)[0], []).append(n)
    for g in gone:
        tg, wg = word(g)
        # the same shares and ticker or issuer word, or the same ticker at any share count (a reverse split that
        # came with a new CUSIP); same class only: SPAC units or rights becoming ordinary shares are not one position.
        # Evidence only: write_links links a pair when the SEC's 13(f) list confirms it, and its units are checked.
        cands = [n for n in new.get(round(g["prev_shares"]), []) if (tg and tg == word(n)[0]) or (wg and wg == word(n)[1])]
        cands += by_ticker.get(tg, []) if tg else []
        for n in cands:
            if n["cusip"] != g["cusip"] and build.same_class(g, n):
                PAIRS.setdefault((g["cusip"], n["cusip"]), set()).add(cik)


LIST_PAGE = ("https://www.sec.gov/rules-regulations/staff-guidance/division-investment-management-frequently-asked-"
             "questions/official-list-section-13f-securities")
NOT_SHARE = re.compile(r"\bUNITS?\b|\bRIGHTS?\b|\bRTS?\b|\*W\b|\bWTS?\b|WARRANT")


LIST_URLS: dict[str, str] = {}  # quarter -> the SEC 13(f) list file read
MF_TICKERS: set[str] = set()  # SEC company_tickers_mf.json symbols, read once per run (sec_mf_tickers)
MF_URL = "https://www.sec.gov/files/company_tickers_mf.json"


def sec_mf_tickers() -> set[str]:
    """SEC's list of mutual fund and ETF class tickers. Unreadable: empty, and unlisted codes go by filers' lines."""
    from ingest.edgar import get
    try:
        data = json.loads(get(MF_URL))
        i = data["fields"].index("symbol")
        MF_TICKERS.clear()
        MF_TICKERS.update(str(r[i]).upper() for r in data["data"] if r[i])
    except Exception as e:  # noqa: BLE001
        print(f"::warning::moves: SEC mutual fund tickers: {e}", flush=True)
    return MF_TICKERS


FUNDS_NOW: set[str] = set()  # this run's fund-series issuer codes (fund_codes), set once CLS is built
SPLIT: dict[str, dict[str, str | None]] = {}  # schema 6: issuer code -> {cusip9: ticker} served per CUSIP from hlc/
CLASS_DROP = ("classes", "classes_held", "shares_unit", "shares_ratio", "ratio_source", "net_direction")
CLASS_PARITY_OFF: list[tuple] = []  # (issuer6, cik, field, hl/ row, sum of hlc/ rows)


def class_rows(row: list, cls: dict, cols: list, known: bool, many: bool, cik: str, kind, q, book, top10c,
               per_class: dict) -> None:
    """One filer's hlc/ rows, one per CUSIP it holds under a SPLIT issuer: the hl/ row's fields at that CUSIP's own
    shares, values and change. value_delta and the hold are COUNTED's per-CUSIP split, the one changes/ uses, so the
    filer's hlc/ value, prev_value and value_delta sum to its hl/ row (checked here: CLASS_PARITY_OFF)."""
    at = {c: i for i, c in enumerate(cols)}
    sums = {"value": 0, "prev_value": 0, "value_delta": 0}
    any_delta = False
    for k in cls.values():
        got = COUNTED.get((cik, k["cusip"]))
        vd, side, reason = got if got else (None, k["side"] or row[at["unreliable"]],
                                            k["reason"] or row[at["held_reason"]])
        if vd is not None:
            side = reason = None
        if many:
            change = k.get("change") or class_change(k, known)
            if known and side in ("shares", "both") and change not in ("new", "exited"):
                change = "unknown"
            change = change or ("unknown" if known else None)
        else:
            change = row[at["change"]]
        r = dict(zip(cols, row)) | {
            "cusip": k["cusip"], "shares": round(k["shares"]),
            "prev_shares": build.shares_out(float(k["prev_shares"])) if known else None,
            "value": round(k["value"]), "prev_value": round(k["prev_value"]) if known else None, "change": change,
            "weight": round(k["value"] / book, 6) if book else None, "unreliable": side, "value_delta": vd,
            "value_delta_basis": (row[at["value_delta_basis"]] or "trade") if vd is not None else None,
            "held_reason": reason if side else None, "prev_cusip": k["prev_cusip"],
            "price_outlier": k["price_outlier"], "shares_basis": "as_filed"}
        # a list in hlc/ column order, not a dict: full runs hold one per fund holder line (moves.py peaks near 16 GB)
        per_class.setdefault(k["cusip"], []).append(([r.get(c) for c in cols if c not in CLASS_DROP], kind, q,
                                                     k["cusip"] in top10c, known))
        sums["value"] += r["value"]
        sums["prev_value"] += r["prev_value"] or 0
        sums["value_delta"] += vd or 0
        any_delta = any_delta or vd is not None
    for f in sums:
        want = row[at[f]]
        if (want is None and f == "value_delta" and any_delta) or (want is not None and abs(sums[f] - want) > 1):
            CLASS_PARITY_OFF.append((row[at["issuer_cusip6"]], cik, f, want, sums[f]))


def write_classes(per_class: dict, cols: list, site: dict) -> set[str]:
    """hlc/{cusip9}.json (public: counts and the HOLDERS_TOP largest rows) and hlcf/{cusip9}.json (every holder, R2
    hlc/) for each CUSIP of a SPLIT issuer, with counts and lenses over that CUSIP alone, as hl/ per issuer. hlr/ gets
    the same rows under the 9-character key. Returns the hlc/ file names written."""
    ccols = [c for c in cols if c not in CLASS_DROP]
    blank = lambda: {"holders": 0, "new": 0, "added": 0, "trimmed": 0, "exited": 0, "unchanged": 0, "mixed": 0,
                     "unknown": 0, "no_prior": 0, "top10": 0, "over5pct": 0, "net": 0, "net_by_period": {},
                     "by_period": {}}
    names = set()
    for cusip, entries in list(per_class.items()):
        entries = [(dict(zip(ccols, r)), *rest) for r, *rest in per_class.pop(cusip)]
        counts, lenses = blank(), {n: blank() for n in LENSES}
        for r, kind, q, top, known in entries:
            for c in [counts] + [lenses[n] for n, kinds in LENSES.items() if kind in kinds]:
                if r["shares"] > 0:
                    c["holders"] += 1
                    c["by_period"][q] = c["by_period"].get(q, 0) + 1
                    c["top10"] += top
                    c["over5pct"] += bool(r["weight"] and r["weight"] > 0.05)
                c[r["change"] or ("unknown" if known else "no_prior")] += 1
                if r["value_delta"] is not None:
                    c["net_by_period"][q] = c["net_by_period"].get(q, 0) + r["value_delta"]
        nq = max((q or "" for _, _, q, _, _ in entries), default=None)
        for c in [counts] + list(lenses.values()):
            c["net_quarter"], c["net"] = nq, c["net_by_period"].get(nq, 0)
        rows = sorted((r for r, *_ in entries), key=lambda r: -(r["value"] or r["prev_value"] or 0))
        code, ticker = cusip[:6], SPLIT[cusip[:6]].get(cusip)
        body = {"cusip": cusip, "ticker": ticker, "issuer": code, "fund": code in FUNDS_NOW, "counts": counts,
                **lenses, "columns": ccols, "rows_total": len(rows)}
        name = f"{cusip}.json"
        names.add(name)
        write(DATA / "hlcf" / name, body | {"rows": [[r[c] for c in ccols] for r in rows]})
        write(DATA / "hlc" / name, body | {"rows": [[r[c] for c in ccols] for r in rows[:HOLDERS_TOP]]})
        if ticker:
            live = [r for r in rows if r["shares"] > 0][:SITE_TOP]
            top = {r["cik"] for r in live}
            site[cusip] = [[r["cik"], r["period"], r["shares"], r["value"], r["weight"], r["change"], r["value_delta"],
                            int(next(t for x, _, _, t, _ in entries if x is r))]
                           for r in rows if r["cik"] in top or r["type"] in LENSES["smart"]]
    for folder in ("hlc", "hlcf"):
        for p in (DATA / folder).glob("*.json"):
            if p.name not in names:
                p.unlink()
    return names

LISTS: dict[str, dict] = {}  # quarter -> SEC 13(f) list rows read this run (write_links), for live share classes


def sec_13f_lists(quarters: list[str]) -> dict[str, dict[str, tuple[str, str]]]:
    """SEC's Official List of Section 13(f) Securities per quarter: {cusip: (status A/D/'', description)}. Lists that
    can't be read are left out."""
    from ingest.edgar import ARCHIVE_BASE, get
    try:
        page = get(LIST_PAGE).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        print(f"::warning::moves: SEC 13(f) list page: {e}", flush=True)
        return {}
    out = {}
    for q in quarters:
        name = f"13flist{q.lower()}"
        href = next((h for h in re.findall(r'href="([^"]*' + name + r'[^"]*\.txt)"', page)), None)
        if not href:
            continue
        try:
            text = get(href if href.startswith("http") else ARCHIVE_BASE + href).decode("latin-1")
        except Exception as e:  # noqa: BLE001
            print(f"::warning::moves: SEC 13(f) list {q}: {e}", flush=True)
            continue
        rows = {}
        for line in text.splitlines():
            if len(line) > 40 and re.match(r"^[0-9A-Z]{9}", line):
                rest = line[40:]
                rows[line[:9]] = ("A" if "*A*" in rest else "D" if "*D*" in rest else "",
                                  re.split(r"\s{2,}|\*[AD]\*", rest.strip())[0], line[10:40].strip())
        out[q] = rows
        LISTS[q] = rows
        LIST_URLS[q] = href if href.startswith("http") else ARCHIVE_BASE + href
    return out


def on_list(old: str, new: str, lists: dict) -> str | None:
    """The list quarter in which SEC deleted old and added new, neither a unit, right or warrant; else None."""
    for q, rows in sorted(lists.items(), reverse=True):
        a, b = rows.get(old), rows.get(new)
        if a and b and a[0] == "D" and b[0] == "A" and not NOT_SHARE.search(a[1]) and not NOT_SHARE.search(b[1]):
            return q
    return None


def write_links(quarter: str | None) -> list[str]:
    """cusip_links.json: reissues seen in at least MIN_LINK_FILERS filers' books that the SEC's Official 13(f) List
    confirms (old CUSIP deleted in the list that adds the new one, the link's quarter or the one before; no units,
    rights or warrants). A detected pair without that confirmation is never linked (SPAC units became their class A
    shares in 23 filers' books on Nov 11, but both still trade). Earlier confirmed links stay."""
    quarters = [quarter, prev_quarter(quarter)] if quarter else []
    lists = sec_13f_lists(quarters)
    links = {o: v for o, v in (build.cusip_links() | build.HELD_LINKS).items() if v.get("basis") == "sec_13f_list"}
    for o, v in build.SEED_LINKS.items():  # seeds are kept only when the list confirms them (or no list was readable)
        if o not in links and (not lists or on_list(o, v["new"], lists)):
            links[o] = v | {"basis": "sec_13f_list", "list_quarter": on_list(o, v["new"], lists) if lists else None}
    added, refused = [], []
    for (old, new), ciks in sorted(PAIRS.items(), key=lambda kv: -len(kv[1])):
        if len(ciks) < MIN_LINK_FILERS or old in links or old == new:
            continue
        lq = on_list(old, new, lists) if lists else None
        if not lq:
            refused.append(f"{old}->{new}")
            continue
        links[old] = {"new": new, "ticker": (SECS.get(new) or {}).get("ticker"), "quarter": quarter,
                      "basis": "sec_13f_list", "list_quarter": lq}
        added.append(old)
    print(f"moves: CUSIP reissues not on the SEC 13(f) list (not linked): {len(refused)}: {', '.join(refused[:40])}",
          flush=True)
    for old, v in links.items():
        if (old, v["new"]) in PAIRS:
            v["filers"] = len(PAIRS[(old, v["new"])])
        v["name"] = v.get("name") or (SECS.get(v["new"]) or SECS.get(old) or {}).get("name")
        v["ticker"] = v.get("ticker") or (SECS.get(v["new"]) or {}).get("ticker")
    for o, v in links.items():
        v["old"] = o
        v["list_url"] = LIST_URLS.get(v.get("list_quarter") or "") or v.get("list_url")
    # Found this run, so not yet unit-checked (the next run's split detection checks it before any book): held.
    held = {o: v if v.get("units_basis") else v | {"units_reason": v.get("units_reason") or "units unchecked: found "
            "this run; checked on the holders next run"} for o, v in links.items() if not v.get("units_basis")}
    links = {o: v for o, v in links.items() if o not in held}
    from datetime import datetime, timezone
    write(DATA / "cusip_links.json", {
        "generated": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "note": "Reissued CUSIPs, old -> new. quarter is the first quarter filers report the new CUSIP (the quarter "
                "whose changes compare it with the old one); list_quarter is the SEC list's. Found in 13F filings "
                "(filers = how many showed it this run) and confirmed "
                "by the SEC's Official List of Section 13(f) Securities, which deletes the old CUSIP in the list that "
                "adds the new one (list_quarter, list_url); units, rights and warrants never link. Each link's share "
                "units are checked on the holders that reported the old CUSIP one quarter and the new one the next "
                "(units_check): ratio is the prior shares' multiplier. units_basis split_confirmed: the issuer's own "
                "SEC filing states the ratio (units_check.evidence names it; HON 2026Q2 1-for-2, 8-K "
                "0000773840-26-000084; a 1:1 re-domicile such as TGLS counts too), or a split found on the pair and "
                "confirmed by SEC XBRL shares outstanding. units_basis holders_1to1: at least 5 holders at exactly 1:1, "
                "and at least 10% of all holders at exactly 1:1, more than at any other ratio, and the median ratio "
                "within 1% of 1:1 "
                "(holders trade through a reissue, so the median carries the evidence: XOM 514 of 2,333 at exactly "
                "1:1, median 1.00). Otherwise the pair is held. A filer that kept its pre-split count under the new "
                "CUSIP is flagged suspect_units (reissue_ratio_not_applied), with no change. "
                "Changes, holder counts, bulk and /v1 treat a link as one position. `held` lists SEC-confirmed "
                "reissues whose units don't check out or weren't checked yet (units_reason); they are not applied.",
        "links": links, "held": sorted(held.values(), key=lambda v: -(v.get("filers") or 0))})
    build.cusip_links().clear()
    build.cusip_links().update(links)
    build.HELD_LINKS.clear()
    build.HELD_LINKS.update(held)
    return added


def fund_cusip(cusip: str) -> bool:
    """An ETF or fund share class by its own CUSIP: securities.json sector "Funds & ETFs", or its ticker on SEC's mutual
    fund ticker list (MF_TICKERS, read by write_holders). Never by title or name words: a fund's preferred share
    (Special Opportunities Fund 84741T401) is its own CUSIP and is not a fund unless that CUSIP is classed as one."""
    s = SECS.get(cusip) or {}
    return s.get("sector") == "Funds & ETFs" or (s.get("ticker") or "").upper() in MF_TICKERS - {""}


# A title no fund's own shares carry: a coupon note, a warrant or a depositary preferred. A fund CUSIP under one of
# these is a misfile (GLDM 98149E303 "NOTE 3.250% 7/0", SMIN 46429B614 "*W EXP 03/02/202", SPCX 84615Q103 "SUPER
# MICRO COMPUTER INC 7 DEP CM SR A"). WT alone is not a warrant: QQQE, RSP and ROE file "EQ WT" for equal weight.
MISFILED_FUND_TITLE = re.compile(r"\bNOTES?\b.*\d%|\d%.*\bNOTES?\b|\*W\b|\bW EXP\b|\bWARRANTS?\b")


def not_common_line(title: str | None, cusip: str) -> bool:
    """parse.not_common, except an ETF or fund's own shares: PFF's line titled "PFD AND INCM SEC" is a holding of
    PFF (lead, Dec 16: 2026Q3 3,053 such rows, $18.44B, were out of hl/). A debt-format CUSIP stays out even when
    securities.json classes it as a fund (rehearsal Dec 17: 46435GAA0, 46435UAA9 and WisdomTree's 97717PAK0 note,
    891 lines, $4.81B, entered hl/ with no changes/ rows, as changes/ never carries a debt CUSIP), and so does a fund
    CUSIP filed with a note, warrant or depositary preferred title (lead, Dec 26: MISFILED_FUND_TITLE)."""
    if not not_common(title, cusip):
        return False
    t = (title or "").upper()
    misfiled = bool(MISFILED_FUND_TITLE.search(t) or (_DEP_PREFERRED.search(t) and not _ADR.search(t)))
    return debt_cusip(cusip) or misfiled or not fund_cusip(cusip)


def issuer_rows(rows: list[dict]):
    """(issuer6, row) for share lines a holder count can use: no options, notes, preferreds or mis-scaled lines."""
    for r in rows:
        c = linked(r.get("cusip"))
        if len(c) < 6 or c.startswith("000000") or r.get("put_call") or r.get("shares_type") == "PRN" \
                or r.get("price_outlier") or r.get("suspect_duplicate") or not_common_line(r.get("title"), c):
            continue
        yield c[:6], r


def write_hedge_flow(shards: list[dict], types: dict, curated: dict) -> tuple[int, int]:
    """hedge_flow.json (public): per report period, every hedge_fund filer (filer_types.json) that filed it and the
    quarter before, per stock. recent_filings.json (public): hedge-fund 13F filings accepted in the last
    RECENT_HOURS hours with their largest moves. Returns (periods, recent filings)."""
    meta = {s["cik"]: s for s in shards}
    hf = [c for c in LATEST if (types.get(c) or {}).get("type") == "hedge_fund"]
    period_of = lambda c: PERIOD.get(c) or (meta.get(c) or {}).get("quarter")
    agg: dict[str, dict[str, dict[str, list]]] = {}  # period -> issuer6 -> cik -> [shares, prev, value, prev_value, delta]
    names: dict[str, dict[str, float]] = {}  # issuer6 -> ticker -> value
    cusip_of: dict[str, str] = {}  # issuer6 -> a CUSIP, for its display name
    known: set[str] = set()  # filers whose latest book has a prior quarter on file (changes known)
    for cik in hf:
        q = period_of(cik)
        if not q:
            continue
        for code, r in issuer_rows(LATEST[cik]):
            if r.get("unreliable"):
                r = r | {"value_delta": 0}
            a = agg.setdefault(q, {}).setdefault(code, {}).setdefault(cik, [0, 0, 0, 0, 0, r.get("change") is not None])
            if r.get("unreliable"):  # a holder, but neither a buyer nor a seller
                a[5] = False
            a[0] += r.get("shares") or 0
            a[1] += r.get("prev_shares") or 0
            a[2] += r.get("value") or 0
            a[3] += r.get("prev_value") or 0
            a[4] += r.get("value_delta") or 0
            if r.get("change") is not None:
                known.add(cik)
            cusip_of.setdefault(code, r.get("cusip") or "")
            t = r.get("ticker") or (SECS.get(r.get("cusip") or "") or {}).get("ticker")
            if t:
                names.setdefault(code, {})[t] = names.setdefault(code, {}).get(t, 0) + (r.get("value") or 0)
    periods = sorted(agg, reverse=True)[:2]
    out = {}
    for q in periods:
        pq = prev_quarter(q)
        filed = {c for c in known if period_of(c) == q}
        stocks = {}
        for code, hs in agg[q].items():
            t = max(names[code], key=names[code].get) if names.get(code) else None
            if not t:
                continue
            both = {c: x for c, x in hs.items() if x[5]}  # filed both quarters: a known change
            buyers = [c for c, x in both.items() if x[0] > x[1] + 0.5]
            sellers = [c for c, x in both.items() if x[0] < x[1] - 0.5]
            if not buyers and not sellers:
                continue
            held_prev = sum(1 for x in both.values() if x[1] > 0)
            # Hedge funds that held it last quarter and have not filed this one yet: their latest book is pq.
            waiting = sum(1 for c, x in agg.get(pq, {}).get(code, {}).items() if x[0] > 0 and period_of(c) == pq)
            holders = [c for c, x in both.items() if x[0] > 0]  # same funds as holders_prev, so the change adds up
            stocks[t] = {
                "ticker": t,
                "name": (SECS.get(cusip_of.get(code) or "") or {}).get("name"),
                "issuer6": code,
                "buyers": len(buyers), "sellers": len(sellers), "breadth": len(buyers) - len(sellers),
                "new_count": sum(1 for c in buyers if both[c][1] <= 0),
                "exited_count": sum(1 for c in sellers if both[c][0] <= 0),
                "holders": len(holders), "holders_prev": held_prev,
                "holder_change": len(holders) - held_prev,
                "median_pct_of_book": (lambda m: round(m, 6) if m is not None else None)(
                    median([hs[c][2] / EQUITY[c] for c in holders if EQUITY.get(c)])),
                "bought_usd": round(sum(both[c][4] for c in buyers)),
                "sold_usd": round(sum(both[c][4] for c in sellers)),
                "net_usd": round(sum(x[4] for x in both.values())),
                "gross_usd": round(sum(abs(x[4]) for x in both.values())),
                # "Filed N of M hedge funds that held it last quarter"
                "filed_of_prev_holders": [held_prev, held_prev + waiting],
            }
        rank = lambda key, cond=lambda s: True, rev=True: [s["ticker"] for s in sorted(
            (s for s in stocks.values() if cond(s)), key=key, reverse=rev)][:HF_TOP]
        lists = {
            "breadth_up": rank(lambda s: (s["breadth"], s["net_usd"]), lambda s: s["breadth"] > 0),
            "breadth_down": rank(lambda s: (s["breadth"], s["net_usd"]), lambda s: s["breadth"] < 0, False),
            "new_3plus": rank(lambda s: (s["new_count"], s["bought_usd"]), lambda s: s["new_count"] >= 3),
            "exited_3plus": rank(lambda s: (s["exited_count"], -s["sold_usd"]), lambda s: s["exited_count"] >= 3),
            "holder_change_up": rank(lambda s: (s["holder_change"], s["net_usd"]), lambda s: s["holder_change"] > 0),
            "holder_change_down": rank(lambda s: (s["holder_change"], s["net_usd"]), lambda s: s["holder_change"] < 0, False),
            "net_bought": rank(lambda s: s["net_usd"], lambda s: s["net_usd"] > 0),
            "net_sold": rank(lambda s: s["net_usd"], lambda s: s["net_usd"] < 0, False),
        }
        keep = {t for v in lists.values() for t in v}
        out[q] = {"quarter": q, "prev_quarter": pq, "funds_filed": len(filed),
                  "funds_total": sum(1 for c in hf if period_of(c) in (q, pq)),
                  "lists": lists, "stocks": {t: stocks[t] for t in sorted(keep)}}
    write(DATA / "hedge_flow.json", {
        "generated_at": (read(DATA / "index.json") or {}).get("generated_at"),
        "types_sig": signature(types),
        "note": "Hedge funds (filer_types.json type hedge_fund) across every 13F filer, per report period, counting only "
                "funds that filed the period and the quarter before. Split-adjusted; options, notes and mis-scaled lines "
                "left out. breadth = buyers - sellers; filed_of_prev_holders = [N, M]: N of the M hedge funds that held "
                "it last quarter have filed this one. Lists name the top tickers; stocks has each one's figures.",
        "periods": [out[q] for q in periods]})
    # Filings accepted in the last RECENT_HOURS hours.
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(hours=RECENT_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent = []
    for cik in hf:
        f = FILING.get(cik) or {}
        at = f.get("accepted_at") or ""
        if at < since:
            continue
        rows = [r for r in LATEST[cik] if r.get("change") in ("new", "added", "trimmed", "exited")
                and not r.get("put_call") and r.get("shares_type") != "PRN" and not r.get("price_outlier")
                and not r.get("suspect_units")]
        rows.sort(key=lambda r: -abs(r.get("value_delta") or 0))
        eq = EQUITY.get(cik)
        m = curated.get(cik) or {}
        recent.append({
            "cik": cik, "name": (meta.get(cik) or {}).get("name") or m.get("name"), "slug": m.get("slug"),
            "curated": cik in curated, "quarter": period_of(cik), "accession": f.get("accession"),
            "accepted_at": at, "has_prior": any(r.get("change") is not None for r in LATEST[cik]),
            "moves": [{"ticker": r.get("ticker") or (SECS.get(r.get("cusip") or "") or {}).get("ticker"),
                       "cusip": r.get("cusip"), "issuer": r.get("issuer"), "change": r["change"],
                       "share_change": int(round(r.get("share_change") or 0)),
                       "value_delta": int(round(r.get("value_delta") or 0)),
                       "pct_of_book": round((r.get("value") or 0) / eq, 6) if eq else None,
                       "prev_pct_of_book": round((r.get("prev_value") or 0) / eq, 6) if eq else None}
                      for r in rows[:RECENT_MOVES]]})
    recent.sort(key=lambda x: x["accepted_at"], reverse=True)
    body = {
        "generated_at": (read(DATA / "index.json") or {}).get("generated_at"), "since": since, "hours": RECENT_HOURS,
        "note": "Hedge-fund 13F-HR filings accepted since `since` (EDGAR acceptance, UTC), newest first, each with its "
                "largest moves against its prior quarter (split-adjusted; pct_of_book over the filer's share book).",
        "filings": recent}
    enrich_doc(body, DATA)  # moves.py runs after enrich.py in a full run: label its rows as enrich.py would
    write(DATA / "recent_filings.json", body)
    return len(periods), len(recent)


def fill_provenance(rows: list[dict], shard: dict) -> None:
    """Every row names the filing that disclosed it: its own when the book says, else this book's filing (an exited
    row is disclosed by the filing that left it out)."""
    acc_book = shard.get("accession")
    for r in rows:
        if not r.get("source_accession") or r.get("change") == "exited":
            r["source_accession"] = acc_book
        if not r.get("first_disclosed_at") or r.get("change") == "exited":
            r["first_disclosed_at"] = ACCEPTED.get(r["source_accession"] or "") or shard.get("accepted_at") \
                or ACCEPTED.get(acc_book or "")


def write_full(base: dict, prev_q: str | None, rows: list[dict]) -> None:
    """fq/{quarter}/{cik}.json: the full book with change columns, uploaded as R2 fb/{quarter}/{cik}.json in place
    of the plain book (upload_history.py). Every suspect_units line carries an unreliable class (a row reaching here
    without one is held as "both" and counted in UNCLASSED), and a held row's value_delta is null, not 0."""
    for i, r in enumerate(rows):
        if r.get("suspect_units") and not r.get("unreliable") and r.get("shares_type") != "PRN":
            UNCLASSED[base["quarter"]] = UNCLASSED.get(base["quarter"], 0) + 1
            rows[i] = r | {"unreliable": "both", "share_change": None, "value_delta": 0, "delta_pct_of_book": 0.0,
                           "value_delta_basis": None,
                           "change": r.get("change") if r.get("change") in ("new", "exited", "disclosed_later") else None}
    tvc, evc = build.counted(rows)
    build.reweight(rows, evc)
    full = {k: v for k, v in base.items() if k not in ("rows", "columns", "truncated", "_fb_only")} | {
        "accepted_at": base.get("accepted_at") or ACCEPTED.get(base.get("accession") or ""),
        "prev_quarter": prev_q,
        # The rows' total after per-line unit fixes (Regions 78468R622 filed $1, served $1,000), not the filed total.
        "total_value": round(sum(r.get("value") or 0 for r in rows if r.get("change") != "exited")),
        "equity_value": build.apply_weights({"holdings": [r for r in rows if r["change"] != "exited"]}).get("equity_value"),
        "total_value_counted": tvc, "equity_value_counted": evc,
        "columns": list(FULL_COLUMNS),
        "rows": [[(r.get("split") or {}).get("ratio") if k == "split_ratio" else
                  round(r.get("principal_amount") or 0) if k == "shares" and r.get("shares_type") == "PRN" else
                  round(r.get("prev_principal_amount") or 0) if k == "prev_shares" and r.get("shares_type") == "PRN" else
                  None if k == "value_delta" and r.get("unreliable") else
                  (round(r[k]) if k in ("shares", "value", "prev_shares", "prev_value", "value_delta", "share_change",
                                       "prev_shares_as_filed") and isinstance(r.get(k), float) else r.get(k))
                  for k in FULL_COLUMNS] for r in rows],
    }
    write(DATA / "fq" / base["quarter"] / f"{base['cik']}.json", full)


PRIOR = DATA / "fb" / "_prior"  # {quarter}.json.gz: the quarter before the oldest stored one (never uploaded)


def prior_books(q: str) -> dict[str, dict]:
    """Every filer's book for q, the quarter before the oldest one in fb/, from the SEC 13F data set. Read once
    and kept in the fb/ cache as one gzipped file; it only supplies prior-quarter fields, never a served book."""
    import gzip
    path = PRIOR / f"{q}.json.gz"
    if path.exists():
        try:
            books = json.loads(gzip.decompress(path.read_bytes()))
            if books:  # an empty cached file (LSV 2026Q1 had no changes on /v1) is refetched
                print(f"moves: prior quarter {q}: {len(books)} books (cached)", flush=True)
                return books
        except (OSError, ValueError):
            pass
    from ingest import datasets
    urls = datasets.sets_for(q, datasets.windows())
    if not urls:
        print(f"::warning::moves: no SEC 13F data set covers {q}; the oldest stored quarter gets no changes", flush=True)
        return {}
    books = {c: b for c, b in datasets.read_period(q, [datasets.fetch_set(u) for u in urls]).items() if b.get("ok")}
    print(f"moves: prior quarter {q}: {len(books)} books from {len(urls)} SEC data set(s)", flush=True)
    if not books:
        print(f"::warning::moves: no books for prior quarter {q}; not cached", flush=True)
        return books
    PRIOR.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(json.dumps(books, separators=(",", ":")).encode(), 6, mtime=0))
    return books


def older_changes(shards: list[dict], curated: dict, per_quarter: dict[str, list[list]], row_of) -> int:
    """Full runs only: change columns for every stored quarter that is not a filer's latest (its latest is done
    above), against the quarter before: from fb/, or for the oldest stored quarter from prior_books. Curated
    funds are served from h/ and skipped. Returns the books written."""
    latest = {s["cik"]: s.get("quarter") for s in shards}
    folders = sorted(p for p in (DATA / "fb").glob("*Q?") if p.is_dir())
    # The oldest stored quarter is the first with a quarter's worth of books (HQ_MIN_BOOKS, hq/'s rule). A folder of a
    # few stragglers before it (Dec 6: fb/2024Q1, 7 filers whose latest 13F is 2024Q1) is not a quarter: taking it as
    # the oldest loaded SEC's whole 2023Q4 set for it, and left 2024Q4 with no prior at all.
    full = [p for p in folders if sum(1 for _ in p.glob("*.json")) >= HQ_MIN_BOOKS]
    if not full:
        return 0
    oldest = full[0].name
    folders = [p for p in folders if p.name >= oldest]
    prior: dict[str, dict] | None = None
    n = 0
    for folder in folders:
        q, pq = folder.name, prev_quarter(folder.name)
        for p in sorted(folder.glob("*.json")):
            cik = p.stem
            if cik in curated or latest.get(cik) == q:
                continue
            rec = read(p)
            cur = book(rec)
            if cur is None:
                continue
            prev_rec = read(DATA / "fb" / pq / f"{cik}.json")
            if prev_rec is None and q == oldest:
                if prior is None:
                    try:
                        prior = prior_books(pq)
                    except Exception as e:  # noqa: BLE001 - the next full run tries again
                        print(f"::warning::moves: prior quarter {pq} from the SEC data set failed: {e}", flush=True)
                        prior = {}
                prev_rec = prior.get(cik)
            prev = book(prev_rec)  # None: no prior anywhere; the book still gets its unit check and provenance
            rows = build.with_changes(cur, prev)
            for r in rows:
                if not r.get("source_accession") or r.get("change") == "exited":
                    r["source_accession"] = rec.get("accession")
                if not r.get("first_disclosed_at") or r.get("change") == "exited":
                    r["first_disclosed_at"] = ACCEPTED.get(r["source_accession"] or "") or rec.get("accepted_at")
                if r["change"] in ("new", "added", "trimmed", "exited") and r.get("shares_type") != "PRN" \
                        and not r.get("price_outlier") and not r.get("suspect_units"):
                    per_quarter.setdefault(q, []).append(row_of(cik, rec, r))
            write_full(rec | {"cik": cik, "quarter": q}, pq if prev is not None else None, rows)
            n += 1
    return n


HQ = DATA / "hq"  # hq/{quarter}/{issuer6}.json and index.json: every holder per issuer, per past quarter (R2 hq/, paid)
HQ_FORMAT = "1"  # bump with a change to hq/'s layout: the uploader then re-sends every past quarter once
HQ_MIN_BOOKS = 5000  # a quarter folder with fewer books is live-EDGAR stragglers, not a quarter (export.py's rule)
QUARTER_INDEX: dict[str, dict] = {}  # tickers, funds and classes of the quarter write_holders built last (quarter_dir)
HQ_COMPARE = ("shares", "prev_shares", "value", "prev_value", "change", "value_delta")


def books_digest(q: str) -> str:
    """Which filing each fb/{q} book is (accession, amendments, total): changes when a book is replaced or added to."""
    import hashlib
    h = hashlib.sha1()
    for p in sorted((DATA / "fb" / q).glob("*.json")):
        try:
            b = json.loads(p.read_text())
        except ValueError:
            continue
        h.update(f"{p.name}|{b.get('accession')}|{','.join(b.get('amendments') or [])}|{b.get('total_value')}\n".encode())
    return h.hexdigest()


def quarter_holders(q: str, types: dict, curated: dict, filers: dict, dest: Path, prior: dict) -> int:
    """One quarter's holder index (write_holders' rows, counts and gates) from every filer's fb/{q} book against its
    fb/ book of the quarter before (or prior, the SEC data set's, for the oldest stored quarter). Returns the issuers
    written to dest, or -1 when a gate refused the quarter."""
    for d in (LATEST, PERIOD, FILING, EQUITY, NO_PRIOR, LINES, BASIS, REPRICED):
        d.clear()
    DEBT_LINES.clear()
    shards = []
    for p in sorted((DATA / "fb" / q).glob("*.json")):
        rec = read(p)
        if not rec or not rec.get("ok"):
            continue
        rec = rec | {"cik": p.stem, "quarter": q}
        shard = {k: rec.get(k) for k in ("name", "accession", "filing_date", "accepted_at")} | {
            "cik": p.stem, "quarter": q, "ok": True}
        shards.append(shard)
        changes(shard, prior.get(p.stem), rec)
    # As hl/ does (changes()): a filer of q with no fb/ book is read from its public f/ shard unless that is truncated
    # (dry run Nov 22: 723 hl/ 2026Q3 rows missing otherwise). f/ holds latest quarters only, so past quarters get none.
    have = {s["cik"] for s in shards}
    for p in sorted((DATA / "f").glob("*.json")):
        if p.stem not in have and (shard := read(p)) and shard.get("ok") and shard.get("quarter") == q \
                and not shard.get("truncated"):
            shard = shard | {"cik": p.stem}
            shards.append(shard)
            changes(shard, prior.get(p.stem))
    return write_holders(shards, types, curated, filers, dest)


def hq_parity(q: str, check: Path, curated: dict) -> tuple[int, dict]:
    """hl/ parity for the newest quarter (lead, Nov 22): every non-curated filer's row in check (built the hq/ way)
    equals its hl/ row (hlf/) where that row is of quarter q, in shares, prices, change and value_delta, and no such
    hl/ row is missing from check. Curated funds are left out: hl/ reads their own pages (with page holds). An issuer
    with no holder left (only exits) is in hq/ and never in hl/; one hl/ lacks that does have holders still fails."""
    off: dict[str, list] = {}
    n = 0
    names = {p.name for p in check.glob("*.json")} | {p.name for p in (DATA / "hlf").glob("*.json")}
    for name in sorted(names - {"index.json"}):
        a, b = read(check / name) or {}, read(DATA / "hlf" / name) or {}
        if not b and a and not (a.get("counts") or {}).get("holders"):
            continue  # every filer left it: hq/ keeps it for its exits, hl/ (current holders) never writes it
        ia = {r[0]: r for r in a.get("rows") or [] if r[0] not in curated}
        cb = b.get("columns") or []
        ib = {r[0]: r for r in b.get("rows") or [] if r[0] not in curated and r[cb.index("period")] == q} if cb else {}
        ca = a.get("columns") or []
        for cik in set(ia) | set(ib):
            n += 1
            ra, rb = ia.get(cik), ib.get(cik)
            if ra is None or rb is None:
                off.setdefault("missing_in_" + ("hq" if ra is None else "hl"), []).append((name[:6], cik))
                continue
            for f in HQ_COMPARE:
                if ra[ca.index(f)] != rb[cb.index(f)]:
                    off.setdefault(f, []).append((name[:6], cik, ra[ca.index(f)], rb[cb.index(f)]))
    return n, off


def write_quarters(types: dict, curated: dict, filers: dict, newest: str | None) -> dict:
    """Full runs: hq/{q}/ for every stored quarter before newest (hl/'s quarter) with a quarter's worth of books, each
    behind write_holders' gates, after the newest quarter built the same way matches hl/ (hq_parity). index.json
    marks a quarter complete only once SEC's data set and its late-filing window are both out (fb/{q}/.complete);
    upload_history.py lists only complete quarters in meta/builds.json. Returns {quarter: issuers written}."""
    import hashlib
    import shutil
    folders = sorted(p for p in (DATA / "fb").glob("*Q?") if p.is_dir())
    # Complete quarters only (fb/{q}/.complete: SEC's data set and its late window both read): the only ones uploaded.
    past = [p.name for p in folders if newest and p.name < newest and (p / ".complete").exists()
            and sum(1 for _ in p.glob("*.json")) >= HQ_MIN_BOOKS]
    if not newest or not past:
        print(f"moves: hq/: no past quarter to build (hl/ quarter {newest}, fb/ {[p.name for p in folders]})", flush=True)
        return {}
    def prior_of(q: str) -> dict:
        """The quarter before q from SEC's data set when fb/ doesn't have it (2025Q4's 2025Q3, the oldest's)."""
        if (DATA / "fb" / prev_quarter(q)).is_dir():
            return {}
        try:
            return prior_books(prev_quarter(q))
        except Exception as e:  # noqa: BLE001 - the quarter then has no changes, as in older_changes
            print(f"::warning::moves: hq/: prior quarter {prev_quarter(q)}: {e}", flush=True)
            return {}
    check = HQ / "_check"
    shutil.rmtree(check, ignore_errors=True)
    got = quarter_holders(newest, types, curated, filers, check, {})
    n, off = hq_parity(newest, check, curated) if got >= 0 else (0, {"gate": [got]})
    if off:  # why a row is missing: each such row's hl/ change and shares, and whether the hq/ build wrote the issuer
        why: dict[tuple, int] = {}
        for k, v in off.items():
            if not k.startswith("missing_in_hq"):
                continue
            for code, cik in v:
                b = read(DATA / "hlf" / f"{code}.json") or {}
                c = b.get("columns") or []
                r = next((r for r in b.get("rows") or [] if r[0] == cik), None)
                key = (r[c.index("change")] if r else None, bool(r and r[c.index("shares")]),
                       (check / f"{code}.json").exists(), tuple(sorted((b.get("counts") or {}).get("by_period") or {})))
                why[key] = why.get(key, 0) + 1
        print("moves: hq/ parity: missing rows by (hl/ change, shares > 0, hq/ file written, hl/ holder periods): "
              + "; ".join(f"{k} {n}" for k, n in sorted(why.items(), key=lambda kv: -kv[1])), flush=True)
    if off:
        print(f"::warning::moves: hq/ parity with hl/ for {newest}: {sum(map(len, off.values()))} of {n} rows differ, "
              + "; ".join(f"{k} {len(v)} (e.g. {v[:3]})" for k, v in off.items()) + ": hq/ not rewritten", flush=True)
        shutil.rmtree(check, ignore_errors=True)
        return {}
    shutil.rmtree(check, ignore_errors=True)
    print(f"moves: hq/ parity: {newest} built the hq/ way equals hl/ on all {n} non-curated rows", flush=True)
    out = {}
    for q in past:
        dest = HQ / q
        marker = DATA / "fb" / q / ".complete"
        done = marker.read_text()
        pm = DATA / "fb" / prev_quarter(q) / ".complete"
        before = pm.read_text() if pm.exists() else ""
        got = quarter_holders(q, types, curated, filers, dest, prior_of(q))
        if got < 0:
            shutil.rmtree(dest, ignore_errors=True)
            continue
        write(dest / "index.json", {
            "note": "ticker -> issuer code for this quarter; one file per issuer with every 13F holder of the quarter",
            "quarter": q, "format": HQ_FORMAT, "schema": HL_SCHEMA, "complete": True, "issuers": got,
            # the prior quarter's books are this quarter's changes: a re-seed of it re-sends this one too (Nov 22)
            # and so does any book of either quarter that a late amendment re-read (restatement fix, Nov 30): the
            # .complete markers alone missed those, so hq/ kept the pre-fix holders in R2
            "sig": hashlib.sha1(f"{HQ_FORMAT}|{HL_SCHEMA}|{done}|{before}|{books_digest(q)}|{books_digest(prev_quarter(q))}"
                                .encode()).hexdigest()[:12],
            **QUARTER_INDEX})
        out[q] = got
    for p in HQ.glob("*Q?"):
        if p.name not in out:
            shutil.rmtree(p, ignore_errors=True)
    print(f"moves: hq/: " + ", ".join(f"{q} {k} issuers" for q, k in out.items()), flush=True)
    return out


STALE_BEHIND = 2  # quarters behind the newest one in hl/ (the season) that make a holder's book stale


def stale_periods(names: dict[str, str], top: int = 10) -> dict:
    """Report only (lead, Dec 11): hl/ holders whose book is STALE_BEHIND+ quarters behind the season, with the top
    filers by value. A filer still counted on an old book is double counting once another manager reports its holdings
    (Vanguard Group, Nuveen AM before 13F-NT handling)."""
    n = lambda q: int(q[:4]) * 4 + int(q[-1])
    season = max(HLQ.values(), default=None)
    out = []
    for cik, q in HLQ.items():
        if season and n(season) - n(q) >= STALE_BEHIND:
            rows = {code: r.get("value") or 0 for code, r in issuer_rows(LATEST.get(cik) or [])}
            out.append({"cik": cik, "name": names.get(cik), "period": q,
                        "rows": len(rows), "value": EQUITY.get(cik) or sum(rows.values())})
    out.sort(key=lambda x: -x["value"])
    return {"season": season, "filers": len(out), "rows": sum(x["rows"] for x in out),
            "value": sum(x["value"] for x in out), "top": out[:top], "all": out}


def write_holders(shards: list[dict], types: dict, curated: dict, filers: dict, quarter_dir: Path | None = None) -> int:
    """hl/{issuer6}.json: every 13F filer holding the stock in its latest full book (never the top-500
    public shard), with the period of that book and its change against the filer's prior quarter.
    Public (Pages): hl/{issuer6}.json with counts over all holders and the HOLDERS_TOP largest rows, for
    issuers with a ticker; hl/index.json maps tickers. Paid: hlf/{issuer6}.json, every holder (R2 hl/).
    quarter_dir (write_quarters): LATEST holds one quarter's books; only the every-holder files go there, with the
    same rows, counts and gates, and nothing public (hl/, hlc/, hlr/, index, holders_refused.json) is touched.
    Returns the issuers written, or -1 when a gate refused the quarter."""
    if not MF_TICKERS:  # fund_cusip reads it for every line below
        sec_mf_tickers()
    meta = {s["cik"]: s for s in shards}
    per: dict[str, dict[str, list]] = {}
    CLS.clear()
    CLASS_SUM_OFF.clear()
    GATE_OFF.clear()
    CHECK_HELD.clear()
    PAIRS.clear()
    COUNTED.clear()
    HLQ.clear()
    NETQ.clear()
    tick: dict[str, dict[str, float]] = {}
    book: dict[str, float] = {}  # cik -> value of its share positions (the weight denominator)
    top10: dict[str, set] = {}  # cik -> issuer codes among its ten largest share positions
    top10c: dict[str, set] = {}  # cik -> CUSIPs among its ten largest share lines (hlc/ counts)
    held_codes = {c for o, v in build.HELD_LINKS.items() for c in (o, v["new"])}
    for cik, rows in LATEST.items():
        by_issuer: dict[str, float] = {}
        by_cusip: dict[str, float] = {}
        for r in rows:
            c = linked(r.get("cusip"))
            if r.get("suspect_duplicate"):  # the filer is counted once, on the new code; its row says so
                if len(c) >= 6:
                    per.setdefault(c[:6], {}).setdefault(cik, [0, 0, 0, 0, False, 0, False, None, False, False, None, None])[8] = True
                continue
            if len(c) >= 8 and debt_cusip(c) and not r.get("put_call") and r.get("shares_type") != "PRN" \
                    and not not_common(r.get("title")):
                DEBT_LINES.add((c[:6], cik))  # filed as shares under the issuer's prefix: kept out by its CUSIP alone
            # A line merged_misfiled from a debt-format CUSIP is the common, matched at the common's price, whatever its
            # filed note title (lead, Dec 15: Nomura 2026Q3 AFRM, 14,255 shares filed as 00827BAD8 "NOTE 0.750%12/1" at
            # $69.23). Any other merged line keeps the title rule, as every other holder of the code does (FPE "PFD SECS").
            misfiled_note = r.get("cusip_pair") == "merged_misfiled" and debt_cusip(r.get("filed_cusip"))
            if len(c) < 6 or c.startswith("000000") or r.get("put_call") or r.get("shares_type") == "PRN" \
                    or (not_common_line(r.get("title"), c) and not misfiled_note):
                continue  # preferreds and notes share the common stock's issuer code (BAC 060505682) but aren't its holders
            # A flagged line (build.hold) shows its reliable side only and no $ trade. unreliable "value" (BMO 2026Q3
            # TEVA at ~$4,005 a share): its shares and change stand (added +159,272), its value stays out of weights
            # and $. "shares" (Guardcap BKNG 2026Q3, Crosslink CRM 2026Q2) or "both": the change is unknown, unless
            # the position is new or gone.
            # An option-style CUSIP with no putCall (Trivest 2026Q3 MSFT 594918904) or one failing its check digit
            # (Ashurst MSFT 59491810R) is never a share line or class: held both.
            bad_code = ("option_cusip_no_putcall" if build.option_code(c)
                        else "cusip_check_digit" if not cusip_check_ok(c) else None)
            if bad_code == "cusip_check_digit":
                CHECK_HELD.append((r.get("value") or 0, cik, c, r.get("issuer") or r.get("title")))
            side = r.get("unreliable") or ("both" if r.get("suspect_units") or bad_code else None)  # never a flag without a class
            why = bad_code or r.get("suspect_reason") or r.get("option_held") or ("value_rescale_rejected" if r.get("value_rescale") else None) or ("price_outlier" if r.get("price_outlier") else "units")
            if side:
                r = r | {"value_delta": 0}
            bad_value = side == "value"
            if bad_value:
                r = r | {"value": 0, "prev_value": 0}
            a = per.setdefault(c[:6], {}).setdefault(cik, [0, 0, 0, 0, False, 0, False, None, False, False, None, None])
            a[9] = a[9] or bad_value
            if side:
                a[10] = side if a[10] in (None, side) else "both"
                # why it is held, named on the row (Aware Super XOM 2026Q3 at $1,854 a share: cross_filer)
                a[11] = a[11] or why
            a[7] = a[7] or r.get("prev_cusip")
            if r.get("cusip_pair") in ("merged_misfiled", "possible_cusip_change"):  # the pair's marker, on the holder row
                PAIRS[(c[:6], cik)] = {f: r.get(f) for f in ("cusip_pair", "filed_cusip", "filed_price", "matched_cusip")}
            # A held reissue (units unconfirmed) whose codes share an issuer prefix (BYND 08862E109 -> 08862E307):
            # its exit and new line would net to a false trim at mismatched units, so the change is unknown.
            if r.get("change") in ("new", "exited") and (r.get("cusip") or "").upper() in held_codes:
                a[6] = True
            ln = LINES.setdefault((c[:6], cik), [0, 0])
            ln[0] += 1
            if r.get("value_delta_basis"):
                BASIS.setdefault((c[:6], cik), set()).add(r["value_delta_basis"])
            a[0] += r.get("shares") or 0
            a[1] += r.get("prev_shares") or 0
            a[2] += r.get("value") or 0
            a[3] += r.get("prev_value") or 0
            a[4] = a[4] or r.get("change") is not None or r.get("prev_shares") is not None  # held: unknown, not no prior
            a[5] += r.get("value_delta") or 0
            by_issuer[c[:6]] = by_issuer.get(c[:6], 0) + (r.get("value") or 0)
            by_cusip[c] = by_cusip.get(c, 0) + (r.get("value") or 0)
            t = r.get("ticker") or (SECS.get(c) or {}).get("ticker")
            k = CLS.setdefault((c[:6], cik), {}).setdefault(c, {
                "cusip": c, "ticker": t, "shares": 0, "prev_shares": 0, "value": 0, "prev_value": 0, "value_delta": 0,
                "changes": set(), "switch": False, "prev_cusip": None, "basis": set(), "side": None, "reason": None,
                "price_outlier": False, "title": r.get("title"), "issuer": r.get("issuer")})
            for f in ("shares", "prev_shares", "value", "prev_value", "value_delta"):
                k[f] += r.get(f) or 0
            k["changes"].add(r.get("change"))
            k["switch"] = k["switch"] or bool(r.get("class_switch"))
            k["prev_cusip"] = k["prev_cusip"] or r.get("prev_cusip")
            if r.get("value_delta_basis"):
                k["basis"].add(r["value_delta_basis"])
            if side:
                k["side"] = side if k["side"] in (None, side) else "both"
                k["reason"] = k["reason"] or why
            k["price_outlier"] = k["price_outlier"] or bool(r.get("price_outlier"))
            if t:
                tick.setdefault(c[:6], {})[t] = tick.setdefault(c[:6], {}).get(t, 0) + (r.get("value") or 0)
        book[cik] = EQUITY.get(cik) or sum(by_issuer.values())  # the SH book, as on stock pages
        top10[cik] = {k for k, v in sorted(by_issuer.items(), key=lambda kv: -kv[1])[:10] if v > 0}
        top10c[cik] = {k for k, v in sorted(by_cusip.items(), key=lambda kv: -kv[1])[:10] if v > 0}
    FUNDS_NOW.clear()
    FUNDS_NOW.update(fund_codes())
    # Schema 6 (lead, Nov 19-20): issuers served per CUSIP from hlc/{cusip9}.json: funds (separate funds under one
    # code) and share-class issuers (two or more CUSIPs whose title, issuer name or 13(f) list entry reads as a class).
    # Every CUSIP any filer holds under the code is listed, so a filer's hlc/ rows sum to its hl/ row.
    SPLIT.clear()
    share_cls: dict[str, set] = {}
    for (code, _), cl in CLS.items():
        for k in cl.values():
            d = SPLIT.setdefault(code, {})
            d[k["cusip"]] = d.get(k["cusip"]) or k["ticker"]
            if code not in FUNDS_NOW and share_class(k):
                share_cls.setdefault(code, set()).add(k["cusip"])
    for code in [c for c in SPLIT if c not in FUNDS_NOW and len(share_cls.get(c, ())) < 2]:
        del SPLIT[code]
    CLASS_PARITY_OFF.clear()
    per_class: dict[str, list] = {}  # cusip9 -> [(hlc/ row, filer type, period, in its top 10, prior known)]
    # every hl/ and hlf/ file, on disk until the class-sum ceiling passes
    pending, worth = StagedFiles(DATA / ".spill" / "holders"), {}
    out, full = (None, quarter_dir) if quarter_dir else (DATA / "hl", DATA / "hlf")
    if out:
        out.mkdir(exist_ok=True)
    full.mkdir(parents=True, exist_ok=True)
    index, keep, written, site = {}, set(), set(), {}
    cols = ["cik", "name", "slug", "type", "curated", "period", "shares", "prev_shares", "value", "prev_value", "change",
            "weight", "accession", "filing_date", "accepted_at", "original_accession", "prev_cusip", "suspect_duplicate",
            "price_outlier", "value_basis", "unreliable", "value_delta", "value_delta_basis", "held_reason", "classes",
            "shares_unit", "shares_ratio", "ratio_source", "classes_held", "cusip", "issuer_cusip6", "net_direction",
            "cusip_pair", "filed_cusip", "filed_price", "matched_cusip", "shares_basis"]
    for code, hs in per.items():
        blank = lambda: {"holders": 0, "new": 0, "added": 0, "trimmed": 0, "exited": 0, "unchanged": 0, "mixed": 0, "unknown": 0,
                         "no_prior": 0, "top10": 0, "over5pct": 0, "net": 0, "net_by_period": {}, "by_period": {}}
        rows, counts, deltas, raw = [], blank(), {}, {}
        lenses = {name: blank() for name in LENSES}
        for cik, (sh, ps, v, pv, known, delta, unsure, prev_cusip, dup, bad_value, side, reason) in hs.items():
            change = None
            if known and not unsure:
                change = ("exited" if sh <= 0 else "new" if ps <= 0 else "added" if sh > ps + 0.5
                          else "trimmed" if sh < ps - 0.5 else "unchanged")
                if sh <= 0 and v > 0:  # value with no shares (Prairie Wealth 2026Q3 XOM, $1.76M): not an exit
                    change, side, reason = "unknown", side or "shares", reason or "zero_shares"
                if side in ("shares", "both") and change not in ("new", "exited"):
                    change = "unknown"  # a flagged share count: never trimmed or added
            # Several share classes (BRK.A and BRK.B, GOOG and GOOGL): each class's trade at its own price, summed in
            # dollars over the classes that are counted (a held class is left out cleanly: classes_held); shares add up
            # only through a filed conversion ratio (CLASS_UNITS), else shares and prev_shares are null and classes[]
            # carries the counts. FMR 2026Q3 BRK: A -7,574 at ~$747,005 and B -802,720 at ~$497.95 is ~-$6.06B;
            # 9,604,246 summed shares at a blended $1,038.85 read -$0.84B. Classes moving opposite ways: "mixed".
            cls = CLS.get((code, cik)) or {}
            seen = {x for k in cls.values() for x in k["changes"]}
            # An unlinked exit of one code beside a new line of another (Ferguson Wellman XOM) is one position: its
            # trade is the net share change at the position's filed price (value_delta_basis net_shares_repriced).
            # Never two share classes listed at once on SEC's 13(f) list (GOOG and GOOGL) or flagged class_switch.
            reissue = len(cls) == 2 and {"new", "exited"} <= seen <= {"new", "exited"} \
                and not any(k["switch"] for k in cls.values()) and not both_listed(list(cls))
            multi = len(cls) > 1 and not reissue
            out_sh, out_ps, unit, ratio_of, held_n, basis = sh, ps, None, None, 0, None
            if multi:
                swap = class_holds(cls, known, code in FUNDS_NOW)
                for k in cls.values():
                    k["change"] = class_change(k, known)
                    if k["change"] == "unchanged":
                        k["value_delta"] = 0  # no shares traded in this class: a price move is never a trade
                clean = [k for k in cls.values() if not k["side"]]
                held_n = len(cls) - len(clean)
                if clean:  # the held classes' dollars are out of the row; the row is counted on the clean ones
                    side, reason, bad_value = None, None, False
                    delta = sum(k["value_delta"] for k in clean)
                    change = issuer_change(clean, known) if known and not unsure else change
                else:  # every class held: the row is held (a held row's classes never reach net)
                    held = next(k for k in sorted(cls.values(), key=lambda k: -k["value"]))
                    change = "unknown" if known else None
                    side = "both" if swap else side or ("both" if any(k["side"] == "both" for k in cls.values()) else held["side"])
                    reason = swap or reason or held["reason"]
                units = [CLASS_UNITS.get(k["cusip"]) for k in cls.values()]
                if all(units) and len({u[0] for u in units}) == 1:
                    unit, ratio_of = units[0][0], {k["cusip"]: CLASS_UNITS[k["cusip"]][1] for k in cls.values()}
                    out_sh = sum(k["shares"] * ratio_of[k["cusip"]] for k in cls.values())
                    out_ps = sum(k["prev_shares"] * ratio_of[k["cusip"]] for k in cls.values())
                else:
                    out_sh = out_ps = None
            if change == "unchanged":
                delta = 0  # no shares traded: a price move is never a trade (Philadelphia Investment Partners XOM)
            elif reissue and change in ("added", "trimmed") and not side and sh > 0 \
                    and "filed_value" not in BASIS.get((code, cik), ()):
                delta, basis = (sh - ps) * v / sh, "net_shares_repriced"
            q = PERIOD.get(cik) or meta[cik].get("quarter")
            kind = (types.get(cik) or {}).get("type")
            weight = v / book[cik] if book.get(cik) else None
            for c in [counts] + [lenses[n] for n, kinds in LENSES.items() if kind in kinds]:
                if sh > 0:
                    c["holders"] += 1
                    c["by_period"][q] = c["by_period"].get(q, 0) + 1
                    c["top10"] += code in top10.get(cik, ())
                    c["over5pct"] += bool(weight and weight > 0.05)
                c[change or ("unknown" if known else "no_prior")] += 1
                if change not in (None, "unknown") and not side:
                    c["net_by_period"][q] = c["net_by_period"].get(q, 0) + round(delta)
            deltas[cik] = round(delta) if change not in (None, "unknown") and not side else None
            raw[cik] = round(sh)  # the site's holder rows (hlr/) count a holder by any shares, classes summed
            counted = round(delta) if change not in (None, "unknown") and not side else None  # exactly what net sums
            # /v1 used to price each row from its own fields ((shares - prev_shares) x value / shares); value_delta
            # is ingest's per-line figure, the one net sums. Where they differ, log the row and why.
            if counted is not None:
                tu = (round(v) if change == "new" else -round(pv) if change == "exited" else 0 if change == "unchanged"
                      else round((sh - ps) * (v / sh)) if sh else None)
                if tu is not None and abs(tu - counted) > 1000:
                    n_lines = LINES.get((code, cik), [1])[0]
                    why = ("held_flag" if side else "several_lines" if n_lines > 1
                           else "value_difference" if abs(counted - round(v - pv)) <= 1 else "other")
                    REPRICED.setdefault(code, []).append((cik, meta[cik].get("name"), q, change, counted, tu, why))
            m = curated.get(cik) or filers.get(cik) or {}
            fl = FILING.get(cik) or filing(meta[cik])
            if multi and counted is not None and abs(counted - round(sum(k["value_delta"] for k in cls.values() if not k["side"]))) > 1:
                # Never served as a trade: held, counted in the run log (one row must not block the whole index).
                CLASS_SUM_OFF.append({"issuer6": code, "cik": cik, "name": meta[cik].get("name"), "cusips": sorted(cls),
                                      "value_delta": counted,
                                      "classes_sum": round(sum(k["value_delta"] for k in cls.values() if not k["side"]))})
                for c in [counts] + [lenses[n] for n, kinds in LENSES.items() if kind in kinds]:
                    if change not in (None, "unknown"):
                        c["net_by_period"][q] = c["net_by_period"].get(q, 0) - counted
                        c[change] -= 1
                        c["unknown"] += 1
                deltas[cik] = counted = None
                change, side, reason = "unknown", "both", "class_sum_mismatch"
            if basis is None and counted is not None:
                basis = "filed_value" if "filed_value" in BASIS.get((code, cik), ()) else "trade"
            single = next((k["cusip"] for k in sorted(cls.values(), key=lambda k: -k["shares"])), None) if not multi else None
            # What each CUSIP of the row counts in changes/ and the filer views (lead, Nov 11: hl/ net = the sum of the
            # counted changes/ rows): a held row or class counts nothing; a counted row's lines carry its classes'
            # trades, the rounding on the largest, so they sum to the row exactly (a repriced reissue: on its new line).
            HLQ[cik] = q
            ks = sorted(cls.values(), key=lambda k: -abs(k["value_delta"]))
            if counted is None and known and ks:
                for k in ks:
                    COUNTED[(cik, k["cusip"])] = (None, k["side"] or side or "both", k["reason"] or reason or "units")
            elif counted is not None and ks:
                live = [k for k in ks if not (multi and k["side"])]
                part = {k["cusip"]: 0 if basis == "net_shares_repriced" else round(k["value_delta"]) for k in live}
                first = next((k["cusip"] for k in live if "new" in k["changes"]), live[0]["cusip"]) \
                    if basis == "net_shares_repriced" else live[0]["cusip"]
                part[first] += counted - sum(part.values())
                for k in ks:
                    COUNTED[(cik, k["cusip"])] = (part[k["cusip"]], None, None) if k["cusip"] in part \
                        else (None, k["side"], k["reason"] or "units")
            rows.append([cik, meta[cik].get("name"), m.get("slug"), kind, cik in curated,
                         q, None if out_sh is None else round(out_sh),
                         None if out_ps is None or not known else build.shares_out(float(out_ps)),
                         round(v), round(pv) if known else None,
                         change or ("unknown" if known else None),
                         round(weight, 6) if weight is not None else None,
                         fl["accession"], fl["filing_date"], fl["accepted_at"],
                         fl.get("original_accession") or fl["accession"], prev_cusip, dup,
                         bad_value, "filed_price_outlier" if bad_value else "filed", side, counted,
                         basis if counted is not None else None,
                         reason if side else None,
                         [{"cusip": k["cusip"], "ticker": k["ticker"], "put_call": None, "prev_cusip": k["prev_cusip"],
                           "shares": round(k["shares"]), "prev_shares": build.shares_out(float(k["prev_shares"])) if known else None,
                           "value": round(k["value"]), "prev_value": round(k["prev_value"]) if known else None,
                           "change": k["change"],
                           "value_delta": round(k["value_delta"]) if counted is not None and not k["side"] else None,
                           "value_delta_basis": (sorted(k["basis"])[0] if k["basis"] else "trade")
                           if counted is not None and not k["side"] else None,
                           "unreliable": k["side"], "price_outlier": k["price_outlier"]}
                          for k in sorted(cls.values(), key=lambda k: -k["value"])] if multi else None,
                         unit, ratio_of, CLASS_RATIO_SOURCE.get(unit) if unit else None,
                         held_n if multi else None, single, code,
                         None if counted is None else "buy" if counted > 0 else "sell" if counted < 0 else "flat",
                         *((PAIRS.get((code, cik)) or {}).get(f) for f in ("cusip_pair", "filed_cusip", "filed_price", "matched_cusip")),
                         # shares as filed; summed over classes through a filed ratio: converted; else null (no shares)
                         None if out_sh is None else "converted" if unit else "as_filed"])
            if code in SPLIT and not quarter_dir:
                class_rows(rows[-1], cls, cols, known, multi or reissue, cik, kind, q, book.get(cik), top10c.get(cik, ()),
                           per_class)
        # Hard gates (lead, Nov 11): net is exactly the sum of the counted rows, per quarter (a held row and its
        # classes add nothing), and the change counts are the rows' own tallies. Either off: hl/ is not rewritten.
        vi, ci = cols.index("value_delta"), cols.index("change")
        by_q: dict[str, int] = {}
        for r in rows:
            if r[vi] is not None:
                by_q[r[5]] = by_q.get(r[5], 0) + r[vi]
        tally = {k: 0 for k in ("new", "added", "trimmed", "exited", "unchanged", "mixed", "unknown", "no_prior")}
        for r in rows:
            tally[r[ci] or "no_prior"] += 1
        if {q: v for q, v in counts["net_by_period"].items() if v} != {q: v for q, v in by_q.items() if v} \
                or any(counts[k] != n for k, n in tally.items()):
            GATE_OFF.append({"issuer6": code, "net_by_period": counts["net_by_period"], "rows_sum": by_q,
                             "counts": {k: counts[k] for k in tally}, "rows": tally})
        # A past quarter keeps an issuer every filer left that quarter: its exits are that quarter's trades (dry run
        # Nov 22: 721 2026Q3 exits had no hq/ file because the issuer's other holders' latest books are older).
        if not counts["holders"] and not quarter_dir:
            continue
        NETQ[code] = {k: v for k, v in counts["net_by_period"].items() if v}
        # net is one quarter's trades, as /v1: the latest quarter any holder reports (net_quarter); net_by_period
        # keeps each quarter's sum, since holders' latest books span quarters during filing season.
        nq = max((PERIOD.get(cik) or meta[cik].get("quarter") or "" for cik in hs), default=None)
        for c in [counts] + list(lenses.values()):
            c["net_quarter"], c["net"] = nq, c["net_by_period"].get(nq, 0)
        NETS[code] = (nq, counts["net"])
        rows.sort(key=lambda r: -(r[8] or r[9] or 0))
        tickers = sorted(tick.get(code, {}), key=lambda t: -tick[code][t])
        for t in tickers:
            index.setdefault(t, code)
        name = f"{code}.json"
        body = {"issuer": code, "tickers": tickers, "counts": counts, **lenses, "columns": cols, "rows_total": len(rows)}
        written.add(name)
        worth[code] = sum(r[8] or 0 for r in rows)
        pending.add(full / name, {**body, "rows": rows})
        if tickers and out:
            keep.add(name)
            pending.add(out / name, {**body, "rows": rows[:HOLDERS_TOP]})
            top = {r[0] for r in [r for r in rows if raw[r[0]] > 0][:SITE_TOP]}
            site[code] = [[r[0], r[5], raw[r[0]], r[8], r[11], r[10], deltas[r[0]], int(code in top10.get(r[0], ()))]
                          for r in rows if r[0] in top or r[3] in LENSES["smart"]]
    # The class-sum ceiling (lead, Nov 11): a few mismatched rows are held (class_sum_mismatch); more than
    # CLASS_SUM_MAX, or any in a top-100 stock by value, means the class sums are broken: nothing in hl/ is rewritten
    # (the live index stays) and gate.py fails the run on holders_refused.json.
    names = {s["cik"]: s.get("name") for s in shards}
    print(f"moves: cusip_check_digit held {len(CHECK_HELD)} lines, ${sum(x[0] for x in CHECK_HELD):,.0f}; top 10: "
          + "; ".join(f"{names.get(cik)} {cik} {c} {nm} ${v:,.0f}" for v, cik, c, nm in sorted(CHECK_HELD, reverse=True)[:10]),
          flush=True)
    top100 = set(sorted(worth, key=lambda c: -worth[c])[:100])
    bad_top = [x for x in CLASS_SUM_OFF if x["issuer6"] in top100]
    refused = DATA / "holders_refused.json"
    if quarter_dir and (GATE_OFF or len(CLASS_SUM_OFF) > CLASS_SUM_MAX or bad_top):
        print(f"::error::moves: {quarter_dir.name}: {len(GATE_OFF)} issuers' net or counts differ from their rows "
              f"(first {GATE_OFF[:1]}); {len(CLASS_SUM_OFF)} class-sum mismatches ({len(bad_top)} in top-100): "
              f"quarter not written", flush=True)
        pending.discard()
        return -1
    if GATE_OFF:
        pending.discard()
        write(refused, {"reason": "net or counts differ from the rows", "issuers": GATE_OFF[:200]})
        print(f"::error::moves: {len(GATE_OFF)} issuers' net or counts differ from their rows "
              f"(first {GATE_OFF[0]}): hl/ and hlr/ not rewritten; gate.py fails this run", flush=True)
        return 0
    if len(CLASS_SUM_OFF) > CLASS_SUM_MAX or bad_top:
        pending.discard()
        write(refused, {"reason": "class_sum_mismatch ceiling", "max": CLASS_SUM_MAX, "rows": CLASS_SUM_OFF[:200],
                        "top100": bad_top})
        print(f"::error::moves: {len(CLASS_SUM_OFF)} multi-class rows' value_delta differ from their classes "
              f"({len(bad_top)} in top-100 stocks): hl/ not rewritten; gate.py fails this run", flush=True)
        return 0
    if not quarter_dir:
        refused.unlink(missing_ok=True)
    pending.commit()
    for p in out.glob("*.json") if out else ():
        if p.name not in keep and p.name != "index.json":
            p.unlink()
    for p in full.glob("*.json"):
        if p.name not in written and p.name != "index.json":
            p.unlink()
    if os.environ.get("SCOPE", "full") == "full" and not quarter_dir:  # hlf/BUILD: the full run whose all-filer books built this index;
        # curated rebuilds keep it. upload_history.py publishes it as meta/builds.json stores.hl.data_built_at.
        write(full / "BUILD", read(DATA / "build.json") or {})
    # Issuer codes whose lines are separate funds (VanEck ETF Trust 92189F: SMH, GDX, MOAT), never one issuer's share
    # classes: the API serves each fund on its own and never the hl/ row, which sums different funds. Always present.
    funds: dict[str, dict[str, str | None]] = {}
    for (code, _), cl in CLS.items():  # every filer's CUSIPs under the code
        if code in FUNDS_NOW:
            for k in cl.values():
                f = funds.setdefault(code, {})
                f[k["cusip"]] = f.get(k["cusip"]) or k["ticker"]
    # Listed when the code has two funds held, or one fund held under a code that maps several tickers (Putnam 74676P:
    # filers hold one fund, yet the other fund's page would show its row).
    n_tick: dict[str, int] = {}
    for c in index.values():
        n_tick[c] = n_tick.get(c, 0) + 1
    funds = {code: [{"cusip": c, "ticker": t} for c, t in sorted(f.items())] for code, f in sorted(funds.items())
             if len(f) > 1 or n_tick.get(code, 0) > 1}
    if quarter_dir:  # the quarter's own funds and classes (payments, Nov 22: a series closed since is in no later list)
        QUARTER_INDEX.clear()
        QUARTER_INDEX.update({"tickers": dict(sorted(index.items())), "funds": funds, "classes": {
            code: [{"cusip": c, "ticker": t} for c, t in sorted(d.items())]
            for code, d in sorted(SPLIT.items()) if code not in FUNDS_NOW}})
        return len(written)
    # Schema 6 per-CUSIP files (hlc/), written only when every filer's hlc/ rows sum to its hl/ row; otherwise the
    # previous hlc/ and `classes` stay and the run logs why (hl/ itself is unaffected).
    if CLASS_PARITY_OFF:
        print(f"::warning::moves: class parity: {len(CLASS_PARITY_OFF)} filer rows' hlc/ sums differ from hl/ "
              f"(first {CLASS_PARITY_OFF[:5]}): hlc/ not rewritten", flush=True)
        classes = (read(out / "index.json") or {}).get("classes") or {}
    else:
        n_files = len(write_classes(per_class, cols, site))
        classes = {code: [{"cusip": c, "ticker": t} for c, t in sorted(d.items())]
                   for code, d in sorted(SPLIT.items()) if code not in FUNDS_NOW}
        print(f"moves: class parity: every filer's hlc/ value, prev_value and value_delta sum to its hl/ row; "
              f"{n_files} hlc/ files for {len(SPLIT)} issuers ({len(classes)} share-class, "
              f"{len(SPLIT) - len(classes)} fund); BRK 084670: {classes.get('084670')}", flush=True)
    write(out / "index.json", {"note": "ticker -> issuer code (first 6 of the CUSIP); one file per issuer in hl/",
                               "schema": HL_SCHEMA,
                               "types_sig": signature(types), "tickers": dict(sorted(index.items())), "funds": funds,
                               "classes": classes})
    write_site_holders(site, signature(types))
    return len(keep)


def release_holder_tables() -> None:
    """Frees what only write_holders and its helpers read, once the holder index is written: per-class sums (CLS),
    line and basis tallies, the class and fund splits and the CUSIP-pair markers. The steps after it read LATEST,
    COUNTED, HLQ, NETQ, NETS and REPRICED, which stay. write_quarters clears and rebuilds all of these per quarter.
    Dec 6 measurement: moves.py's anon went from 8 to 14.7 GB in write_holders and stayed there for parity_gate."""
    import gc
    for d in (CLS, LINES, BASIS, SPLIT, PAIRS):
        d.clear()
    FUNDS_NOW.clear()
    gc.collect()


def write_quality(shards: list[dict], curated: dict, filers: dict) -> dict:
    """quality.json (public, for /status/): every filer's latest-book lines the units guard held this run (no trade
    in $, out of every total: stock pages, hl/ net, /changes, Flow, /season/, alerts), by reason, with the filers
    affected and the largest held lines by the trade they would have read as filed (share change x filed price)."""
    reason_of = lambda r: ("reissue_ratio_not_applied" if r.get("suspect_reason") == "reissue_ratio_not_applied"
                           else {"value": "price_outlier", "shares": "unreliable_shares"}.get(r["unreliable"], "unreliable_both"))
    meta = {s["cik"]: s for s in shards}
    by: dict[str, dict] = {}
    lines = []
    for cik, rows in LATEST.items():
        for r in rows:
            if not r.get("unreliable") or r.get("prev_shares") is None:
                continue  # flagged with no prior on file: no trade was held
            why = reason_of(r)
            b = by.setdefault(why, {"rows": 0, "filers": set(), "options": 0, "usd": 0})
            b["rows"] += 1
            b["filers"].add(cik)
            b["options"] += bool(r.get("put_call"))
            b["usd"] += r.get("value") or r.get("prev_value") or 0
            sh, ps, v, pv = (r.get(k) or 0 for k in ("shares", "prev_shares", "value", "prev_value"))
            px = v / sh if sh else pv / ps if ps else 0
            m = curated.get(cik) or filers.get(cik) or {}
            lines.append({
                "cik": cik, "name": m.get("name") or m.get("manager"), "slug": m.get("slug"),
                "period": PERIOD.get(cik) or (meta.get(cik) or {}).get("quarter"),
                "accession": (FILING.get(cik) or {}).get("accession"), "ticker": r.get("ticker"), "cusip": r.get("cusip"),
                "put_call": r.get("put_call"), "reason": why, "unreliable": r["unreliable"],
                "suspect_reason": r.get("suspect_reason"), "shares": round(sh), "prev_shares": build.shares_out(float(ps)),
                "value": round(v), "prev_value": round(pv), "change": r.get("change") or "unknown",
                "delta_as_filed": round((sh - ps) * px), "value_change": round(v - pv)})
    lines.sort(key=lambda x: -abs(x["delta_as_filed"]))
    # The holder index's own holds (class-level and per-line, not the units guard) and the note-vs-common pairs
    # never compared, each with the filed value kept out of totals (usd: value, or prior value for an exit).
    for cik, rows in LATEST.items():
        for r in rows:
            usd = r.get("value") or r.get("prev_value") or 0
            got = COUNTED.get((cik, linked(r.get("cusip") or "")))
            why = got[2] if got and got[0] is None and not r.get("unreliable") and not r.get("put_call") \
                and got[2] in HL_REASONS else None
            for k in [why, "different_security" if r.get("cusip_pair") == "different_security" else None]:
                if k:
                    b = by.setdefault(k, {"rows": 0, "filers": set(), "options": 0, "usd": 0})
                    b["rows"] += 1
                    b["filers"].add(cik)
                    b["usd"] += usd
    body = {
        "generated": datetime_now(), "build": (read(DATA / "build.json") or {}).get("build_id"),
        "note": "Lines in every 13F filer's latest book that the units guard held (suspect_units, price_outlier, "
                "reissue_ratio_not_applied): no trade in $, kept out of every total. unreliable says which side is off: "
                "value (the share change stands), shares (value_change from filed values shows instead), both (unknown). "
                "delta_as_filed is what the line would have read as filed (share change x filed price).",
        "held": {"rows": len(lines), "filers": len({x["cik"] for x in lines})},
        "by_reason": {k: {"rows": v["rows"], "filers": len(v["filers"]), "options": v["options"], "usd": round(v["usd"])}
                      for k, v in sorted(by.items())},
        "parity": dict(PARITY) or None,
        "largest": lines[:25],
        "options": options_quality(),
        "suspect_unclassified": dict(sorted(UNCLASSED.items())),  # held as "both" in write_full; 0 expected
    }
    enrich_doc(body, DATA)  # as recent_filings.json
    write(DATA / "quality.json", body)
    return body


def options_quality() -> dict:
    """Option lines by filer-quarter basis (build.classify_options) over every book this run compared: contracts
    (shares x100, counted), non_standard (every option line held), standard (isolated lines held)."""
    by_q: dict[str, dict] = {}
    for (cik, q, _acc), v in build.OPTION_LOG.items():
        if not v["basis"]:
            continue
        b = by_q.setdefault(q or "?", {"books": {}, "option_lines": 0, "held": {"filer_non_standard": 0, "isolated": 0},
                                       "contracts": [], "non_standard": []})
        b["books"][v["basis"]] = b["books"].get(v["basis"], 0) + 1
        b["option_lines"] += v["option_lines"]
        b["held"]["filer_non_standard" if v["basis"] == "non_standard" else "isolated"] += v["held"]
        if v["basis"] in ("contracts", "non_standard"):
            b[v["basis"]].append({"cik": cik, "name": v["name"], "median_ratio": v["median_ratio"],
                                  "option_lines": v["option_lines"]})
    for b in by_q.values():
        for k in ("contracts", "non_standard"):
            b[k].sort(key=lambda x: -x["option_lines"])
    return {"note": "Per report quarter, every 13F book this run compared (each filer's latest and its prior): how its "
                    "option lines price against the underlying's common line. contracts (median 80-125x): shares x100, "
                    "counted. non_standard (median outside 0.8-1.25x): every option line held. standard: lines "
                    "outside 0.8-1.25x held as isolated.", "quarters": dict(sorted(by_q.items(), reverse=True))}


def datetime_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_site_holders(site: dict[str, list], sig: str) -> None:
    """hlr/{i}.json.gz + hlr/index.json: per issuer with a ticker, the holder rows the site's stock pages list
    (d/h/{TICKER}.json, stocks.mjs): the SITE_TOP largest holders by value plus every hedge-fund and long-only
    holder (exits too, for the lens moves), from each filer's full latest book like hl/. Pages used each filer's
    top-500 public shard before, which left multi-strategy funds out of mid- and small-cap pages."""
    import gzip

    out = DATA / "hlr"
    out.mkdir(exist_ok=True)
    codes = sorted(site)
    parts = []
    for i in range(SITE_PARTS):
        name = f"{i}.json.gz"
        raw = json.dumps({"issuers": {c: site[c] for c in codes[i::SITE_PARTS]}}, separators=(",", ":")).encode()
        (out / name).write_bytes(gzip.compress(raw, 9, mtime=0))
        parts.append({"file": name, "issuers": len(codes[i::SITE_PARTS]), "bytes": (out / name).stat().st_size})
    write(out / "index.json", {
        "generated_at": (read(DATA / "index.json") or {}).get("generated_at"), "types_sig": sig,
        "columns": ["cik", "period", "shares", "value", "weight", "change", "value_delta", "top10"],
        "note": "Per issuer: its SITE_TOP largest holders plus every hedge_fund and long_only holder, from full books "
                "(hl/). Rows with shares 0 are exits. For the site build.", "parts": parts})


FALL_PARTS = 4


def write_combined_shards() -> int:
    """fall/{i}.json.gz: every f/ shard in FALL_PARTS gzipped files, for the site build, which otherwise
    fetches ~9,000 shards one by one from Pages and gets rate-limited. Each part is
    {"shards": {cik: shard}}; fall/index.json lists the parts. The f/{cik}.json files stay as they are."""
    import gzip

    out = DATA / "fall"
    out.mkdir(exist_ok=True)
    paths = sorted((DATA / "f").glob("*.json"))
    parts = []
    for i in range(FALL_PARTS):
        body = {}
        for path in paths[i::FALL_PARTS]:
            shard = read(path)
            if shard is not None:
                body[path.stem] = shard
        name = f"{i}.json.gz"
        raw = json.dumps({"shards": body}, separators=(",", ":")).encode()
        (out / name).write_bytes(gzip.compress(raw, 9, mtime=0))
        parts.append({"file": name, "shards": len(body), "bytes": (out / name).stat().st_size})
    write(out / "index.json", {
        "generated_at": (read(DATA / "index.json") or {}).get("generated_at"),
        "note": "Every f/{cik}.json shard, gzipped, in parts: {\"shards\": {cik: shard}} each. Built with the all-filer data.",
        "parts": parts, "shards": sum(x["shards"] for x in parts)})
    return sum(x["shards"] for x in parts)


def main() -> int:
    if "--schema-stale" in sys.argv:  # 1 when the published hl/ was written by an older row shape
        print(int((read(DATA / "hl" / "index.json") or {}).get("schema") != HL_SCHEMA))
        return 0
    build.SPLITS.clear()
    build.SPLITS.update(sp.table())
    for m in (read(DATA / "index.json") or {}).get("managers") or []:
        b = read(DATA / f"{m.get('slug')}.json") or {}
        REJECTED.update((m["cik"], b.get("quarter"), h["cusip"]) for h in b.get("holdings") or [] if h.get("value_rescale") == "rejected")
    SECS.update(read(DATA / "securities.json") or {})
    ACCEPTED.update(read(DATA / "accepted.json") or {})
    shards = [s for p in sorted((DATA / "f").glob("*.json")) if (s := read(p))]
    REJECTED.update((s.get("cik"), s.get("quarter"), c) for s in shards for c in s.get("value_rescale_rejected") or [])
    # Filers with a full book but no public shard yet: their newest full book, for the holder index
    # and change files only (no public shard is written for them).
    have = {s.get("cik") for s in shards}
    for folder in sorted((DATA / "fb").glob("*Q?"), reverse=True):
        for p in folder.glob("*.json"):
            if p.stem not in have:
                b = read(p)
                if b and b.get("status") == "reported_by_other":  # another manager reports it from then on: its older
                    have.add(p.stem)  # books are no longer current (Vanguard Group 2025Q4, Nuveen AM 2024Q4), and no exits
                elif b and b.get("ok"):
                    have.add(p.stem)
                    shards.append(b | {"cik": p.stem, "quarter": b.get("quarter") or folder.name, "_fb_only": True})
    qs = {s["quarter"] for s in shards if s.get("ok") and s.get("quarter")}
    load_consensus(qs | {prev_quarter(q) for q in qs})
    build.CONSENSUS.clear()
    build.CONSENSUS.update(CONS)  # the cross-filer price check in with_changes; build.py reads consensus.json
    keep = sorted({q for q, _ in CONS})[-3:]
    write(DATA / "consensus.json", {
        "note": "Median value per share of each CUSIP across every 13F filer's full book, per quarter (SEC 13F only). "
                "A line over 3x off is flagged suspect_units and kept out of flows and alerts.",
        "quarters": {q: {c: float(f"{px:.6g}") for (qq, c), px in sorted(CONS.items()) if qq == q} for q in keep}})
    n = with_prev = 0
    index = read(DATA / "index.json") or {}
    curated = {m["cik"]: m for m in index.get("managers") or []}
    filers = {f["cik"]: f for f in (read(DATA / "filers.json") or {}).get("filers") or []}
    from ingest.filer_types import load as load_types
    types = load_types()
    # Full runs: on disk under data/.spill (not uploaded: the public and history lists never match a dot folder).
    per_quarter = SpillRows(DATA / ".spill" / "changes") if os.environ.get("SCOPE", "full") == "full" else {}

    def row_of(cik: str, rec: dict, r: dict) -> list:
        meta = curated.get(cik) or filers.get(cik) or {}
        return [cik, meta.get("slug"), rec.get("name") or meta.get("name"), cik in curated, (types.get(cik) or {}).get("type"),
                r["cusip"], r.get("ticker"), r.get("issuer"), r.get("put_call"), r["change"], int(round(r.get("shares") or 0)),
                build.shares_out(float(r.get("prev_shares") or 0)), int(round(r.get("share_change") or 0)),
                int(round(r.get("value") or 0)), int(round(r.get("value_delta") or 0)), rec.get("accession"),
                rec.get("accepted_at") or ACCEPTED.get(rec.get("accession") or ""), r.get("value_delta_basis"),
                r.get("shares_basis"), *(r.get(f) for f in ("cusip_pair", "filed_cusip", "filed_price", "matched_cusip")),
                r.get("unreliable"), r.get("held_reason")]

    for shard in shards:
        path = DATA / "f" / f"{shard['cik']}.json"
        n += 1
        got = changes(shard)
        base = {k: v for k, v in shard.items() if k not in ("prev_quarter", "changes", "moves", "equity_value")}
        if EQUITY.get(shard["cik"]):  # weights on the share (SH) book, never the total with notes and options
            base["equity_value"] = EQUITY[shard["cik"]]
        if got is None:
            if not shard.get("_fb_only"):
                write(path, base)
            if shard["cik"] in NO_PRIOR:  # /v1 still gets suspect_units (cross-filer) and provenance on every row
                rows = build.with_changes(NO_PRIOR[shard["cik"]], None)
                fill_provenance(rows, shard)
                write_full(base, None, rows)
            continue
        summary, rows = got
        with_prev += 1
        fill_provenance(rows, shard)
        cik = shard["cik"]
        collect_reissues(cik, rows)
        for r in rows:
            if r["change"] in ("new", "added", "trimmed", "exited") and r.get("shares_type") != "PRN" \
                    and not r.get("price_outlier") and not r.get("suspect_units"):
                per_quarter.setdefault(shard["quarter"], []).append(row_of(cik, shard, r))
        if not shard.get("_fb_only"):
            write(path, base | summary)
        DEFER.append((base, summary["prev_quarter"], rows))  # written once hl/'s holds are known
    if os.environ.get("SCOPE", "full") == "full":  # curated runs must stay quick on filing days
        print(f"moves: changes for {older_changes(shards, curated, per_quarter, row_of)} books of earlier quarters",
              flush=True)
    # A curated fund's own book ({slug}.json, full and point-in-time) is its latest when at least as new.
    for cik, m in curated.items():
        b = read(DATA / f"{m['slug']}.json")
        if not b or not b.get("quarter"):
            continue
        if cik not in {s["cik"] for s in shards}:
            shards.append({"cik": cik, "name": b.get("name") or m.get("name"), "quarter": b["quarter"], "_fb_only": True})
        cur = next(s for s in shards if s["cik"] == cik)
        if b["quarter"] >= (PERIOD.get(cik) or cur.get("quarter") or ""):
            # unheld: the page's lines as built, never the holds this step put on it last run (page_holds.json)
            LATEST[cik] = [build.unheld(h) | {"shares_type": h.get("shares_type") or "SH"}
                           for h in (b.get("holdings") or []) + (b.get("exited") or [])]
            PERIOD[cik] = b["quarter"]
            FILING[cik] = filing(b)
            if b.get("equity_value"):
                EQUITY[cik] = round(b["equity_value"])
    # A curated page that shows another manager's book (bill-ackman: Pershing Square Inc.'s 2026Q3) counts it once, under
    # the curated cik: the reporting cik's copy of that quarter leaves hl/, hlc/, changes/ and Flow (its filer views stay).
    quarter_of = {s["cik"]: s.get("quarter") for s in shards}
    for r, c in build.reported_pages().items():
        if r in LATEST and PERIOD.get(c["cik"]) == c["quarter"] == (PERIOD.get(r) or quarter_of.get(r)):
            for d in (LATEST, PERIOD, FILING, EQUITY, NO_PRIOR):
                d.pop(r, None)
            if c["quarter"] in per_quarter:
                keep_rows(per_quarter, c["quarter"], lambda row, r=r: row[0] != r)
            print(f"moves: {r} {c['quarter']} counted once, under curated {c['cik']}", flush=True)
    added = write_links(max((s.get("quarter") or "" for s in shards), default=None))
    print(f"moves: CUSIP reissues: {len(build.cusip_links())} linked ({', '.join(added) or 'none'} new this run): "
          + "; ".join(f"{o}->{v['new']} {v.get('ticker')} {v.get('filers')} filers" for o, v in build.cusip_links().items()),
          flush=True)
    print(f"moves: holder index for {write_holders(shards, types, curated, filers)} issuers", flush=True)
    st = stale_periods({s["cik"]: s.get("name") for s in shards})
    print(f"moves: stale periods (report only): {st['filers']} filers in hl/ with a book {STALE_BEHIND}+ quarters behind "
          f"{st['season']}, {st['rows']} issuer rows, ${st['value']:,.0f}; top 10 by value: "
          + "; ".join(f"{x['cik']} {x['name']} {x['period']} ${x['value']:,.0f}" for x in st["top"]), flush=True)
    # every one of them, a line each, in the run's log (lead, Dec 14: Morningstar's 2025Q1 book is not in the top 10)
    for x in st["all"]:
        print(f"moves: stale period: {x['cik']} {x['name']} {x['period']} {x['rows']} rows ${x['value']:,.0f}", flush=True)
    release_holder_tables()
    # changes/ and the filer views (fq/) of each filer's latest book from the same lines and holds as hl/ (lead, Nov 11):
    # held rows listed with change "unknown" and no $, counted rows with hl/'s trade.
    recs = {s["cik"]: s for s in shards}
    for base, prev_q, rows in DEFER:
        write_full(base, prev_q, align(base["cik"], rows))
    DEFER.clear()
    redo = {(HLQ[cik], cik) for cik in LATEST if cik in HLQ}
    for q in per_quarter:
        keep_rows(per_quarter, q, lambda r: (q, r[0]) not in redo)
    for q, cik in sorted(redo):
        rec = {"name": recs.get(cik, {}).get("name")} | (FILING.get(cik) or filing(recs.get(cik, {})))
        for r in align(cik, LATEST[cik]):
            if r.get("change") not in TRADES or r.get("shares_type") == "PRN":
                continue
            row = row_of(cik, rec, r)
            if r.get("unreliable") or r.get("suspect_units") or r.get("price_outlier"):
                row[9], row[14], row[17] = "unknown", None, None
            per_quarter.setdefault(q, []).append(row)
    # Log only (lead, Nov 11; the fund-page fix is the weekend window): curated-fund lines hl/ holds but the fund page
    # ({slug}.json, build.py) counts as a trade, by reason, with the $ the page shows.
    gap: dict[str, list] = {}
    for cik in curated:
        if cik not in LATEST or cik not in HLQ:
            continue
        for r0, r1 in zip(LATEST[cik], align(cik, LATEST[cik])):
            if r0.get("change") in TRADES and not (r0.get("unreliable") or r0.get("suspect_units") or r0.get("price_outlier")) \
                    and r1.get("unreliable") and r0.get("shares_type") != "PRN":
                g = gap.setdefault(r1.get("held_reason") or "units", [0, 0, []])
                g[0] += 1
                g[1] += abs(r0.get("value_delta") or 0)
                g[2].append((abs(r0.get("value_delta") or 0), curated[cik].get("slug"), r0.get("cusip"), r0.get("change")))
    print(f"moves: curated lines held in hl/ but counted on their fund page: {sum(g[0] for g in gap.values())}; by reason: "
          + "; ".join(f"{k} {g[0]} lines |$| {g[1]:,.0f} (largest: " + ", ".join(
              f"{sl} {c} {ch} {v:,.0f}" for v, sl, c, ch in sorted(g[2], key=lambda x: -x[0])[:5]) + ")"
              for k, g in sorted(gap.items(), key=lambda kv: -kv[1][1])), flush=True)
    # Curated pages take those holds (lead, Nov 20): page_holds.json for build.py's later runs, applied here now.
    holds = {}
    for cik in curated:
        if cik not in LATEST or cik not in HLQ:
            continue
        lines = {r0["cusip"]: [r1["unreliable"], r1.get("held_reason") or "units"]
                 for r0, r1 in zip(LATEST[cik], align(cik, LATEST[cik]))
                 if r1.get("unreliable") and not (r0.get("unreliable") or r0.get("suspect_units") or r0.get("price_outlier"))
                 and not r0.get("put_call")
                 and r0.get("shares_type") != "PRN" and r0.get("cusip")}
        if lines:
            holds[cik] = {"slug": curated[cik].get("slug"), "quarter": HLQ[cik], "lines": lines}
    build.PAGE_HOLDS.write_text(json.dumps(holds, separators=(",", ":"), sort_keys=True) + "\n")
    applied = sum(build.hold_page(h) for h in holds.values())
    print(f"moves: curated pages hold hl/'s lines: {sum(len(h['lines']) for h in holds.values())} lines across "
          f"{len(holds)} funds; {applied} newly held on pages this run", flush=True)
    off = parity_gate(per_quarter)
    PARITY.update({"quarter": max(HLQ.values(), default=None), "issuers": len(NETQ), "matched": len(NETQ) - len(off),
                   "checked_at": datetime_now()})
    print(f"moves: parity gate: {len(NETQ) - len(off)}/{len(NETQ)} issuers' hl/ net = the sum of their counted "
          f"changes/ rows; off: {off[:5]}", flush=True)
    if off and not (DATA / "holders_refused.json").exists():
        raise RuntimeError(f"parity gate: {len(off)} issuers' hl/ net differ from changes/, e.g. {off[:3]}")
    write_changes(per_quarter)
    print(f"moves: multi-class rows held because value_delta != the sum of their classes: {len(CLASS_SUM_OFF)}: "
          + "; ".join(f"{x['issuer6']} {x['cik']} {x['name']} {x['cusips']} row {x['value_delta']:+,} classes "
                      f"{x['classes_sum']:+,}" for x in CLASS_SUM_OFF[:20]), flush=True)
    print(f"moves: debt CUSIPs filed as shares kept out of holder rows: {len(DEBT_LINES)} filer-issuer pairs across "
          f"{len({c for c, _ in DEBT_LINES})} issuers", flush=True)
    net_parity(per_quarter)
    qy = write_quality(shards, curated, filers)
    print(f"moves: quality.json: {qy['held']['rows']} lines held across {qy['held']['filers']} filers: "
          + ", ".join(f"{k} {v['rows']}" for k, v in qy["by_reason"].items()), flush=True)
    print(f"moves: suspect_units rows with no unreliable class (now held as both), by quarter: {dict(sorted(UNCLASSED.items())) or 'none'}",
          flush=True)
    print("moves: hedge_flow.json %d periods, recent_filings.json %d filings" % write_hedge_flow(shards, types, curated),
          flush=True)
    print(f"moves: {write_combined_shards()} shards in fall/ for the site build", flush=True)
    print(f"moves: {with_prev}/{n} filers have a prior quarter on file; {FIXED[0]} lines rescaled by the "
          f"cross-filer unit check; changes for "
          + ", ".join(f"{q} {per_quarter.n[q] if isinstance(per_quarter, SpillRows) else len(per_quarter[q])} rows"
                      for q in sorted(per_quarter)))
    if isinstance(per_quarter, SpillRows):
        print(f"moves: change rows spilled to disk: {sum(p.stat().st_size for p in per_quarter.dir.glob('*')):,} bytes",
              flush=True)
    # Last: it reuses this run's per-filer state (LATEST, CLS, HLQ...) for each past quarter.
    if os.environ.get("SCOPE", "full") == "full" and os.environ.get("COPYBOOK_HQ", "1") == "1":
        # Free this run's ~8M change rows and per-filer state first: a full run already peaks near the runner's 16 GB
        # (dry run 45022740537 lost its runner during this step, Nov 22).
        import gc
        per_quarter.clear()
        recs.clear()
        shards.clear()
        gc.collect()
        write_quarters(types, curated, filers, PARITY.get("quarter"))
    if isinstance(per_quarter, SpillRows):
        import shutil
        shutil.rmtree(per_quarter.dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
