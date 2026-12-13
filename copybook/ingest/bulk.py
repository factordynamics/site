#!/usr/bin/env python3
"""Latest-quarter 13F holdings for every 13F filer, one JSON shard per CIK.

Incremental: reads EDGAR's full-index for the current and previous filing
quarters, adds new filers to filers.json, and only re-ingests a CIK whose
newest 13F-HR in the index is newer than what its shard last checked.
Stops after COPYBOOK_BULK_BUDGET_S seconds so a scheduled run can commit and
the next run continues.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ingest.build import WEB, amend_type, consensus, load_period, quarter_label
from ingest.parse import dollars_as_filed, row_overstated
from ingest.edgar import (NOTICE_FORMS, REQUESTS, fetch_primary_doc, fetch_submissions, get, list_13f, list_notices, notice_reporters,
                          quarter_groups)
from ingest.universe import parse_index, slugify

DATA = WEB / "data"
OUT = DATA / "f"
FB = DATA / "fb"  # full books per quarter; see datasets.py
LIMIT = int(os.environ.get("COPYBOOK_BULK_LIMIT", "0") or "0")
BUDGET = float(os.environ.get("COPYBOOK_BULK_BUDGET_S", "0") or "0")
MAX_ROWS = 500  # public shard cap by value; the full book is in fb/ (paid, R2)
SHARD_KEYS = (
    "ok", "cik", "name", "form", "accession", "filing_date", "report_date", "quarter",
    "sec_url", "position_count", "total_value", "values_in_thousands", "indexed_date", "error",
    "filing_key", "amendments", "unit_fix", "accepted_at", "empty_latest", "backfill_checked",
    "cover_total",  # tableValueTotal: enrich.py's in-dollars test (parse.unit_verdict)
    "status", "notice",  # reported_by_other and its 13F-NT (AEW 2026Q3): the public shard says why it has no book
    "reported_by",  # the managers a 13F-NT names as reporting this filer's holdings (Vanguard Group 2026Q1 on)
)
# Rows are arrays in this column order to keep 9k shards small.
# shares is SSHPRNAMT as filed: a share count, or a principal amount where shares_type is PRN.
COLUMNS = ("ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type")
# The full book (fb/, paid) adds per-row point-in-time provenance: the filing (original or amendment) that first
# disclosed the row and its EDGAR acceptance time. accepted.py fills them on books written without them.
# Unit fields: the value as filed, the factor to whole dollars (1000 for a book filed in thousands) and whether a
# unit fix changed it. Rescaled books written without them are fetched again (has_full_book).
FB_COLUMNS = COLUMNS + ("source_accession", "first_disclosed_at", "value_as_filed", "value_scale", "value_adjusted")


def numeric_cik(cik: str) -> bool:
    return cik.isdigit() and len(cik) == 10


def slim(rec: dict, max_rows: int | None = MAX_ROWS, columns: tuple = COLUMNS) -> dict:
    out = {k: rec[k] for k in SHARD_KEYS if k in rec}
    if rec.get("ok"):
        rows = rec.get("holdings") or rec.get("rows") or []
        if rows and isinstance(rows[0], list):
            rows = [dict(zip(rec.get("columns") or COLUMNS, r)) for r in rows]
        out["truncated"] = max_rows is not None and len(rows) > max_rows
        out["columns"] = list(columns)
        def cell(h: dict, k: str):
            if k == "shares_type":
                return h.get("shares_type") or "SH"
            if k == "shares" and h.get("shares_type") == "PRN":
                return int(h.get("principal_amount") or h.get("shares") or 0)
            if k == "source_accession":
                return h.get(k) or rec.get("accession")
            if k == "first_disclosed_at":
                return h.get(k) or rec.get("accepted_at")
            if k in ("value_scale", "value_adjusted"):
                filed, v = h.get("value_as_filed"), h.get("value") or 0
                if filed is None:
                    return None
                if k == "value_adjusted":
                    return abs(v - filed) > 0.5
                return float(f"{v / filed:.6g}") if filed else 1.0 if not v else None
            return int(h.get(k) or 0) if k in ("value", "shares") else h.get(k)

        out["rows"] = [[cell(h, k) for k in columns] for h in rows[:max_rows]]
    return out


def full_path(rec: dict) -> Path:
    return FB / rec["quarter"] / f"{rec['cik']}.json"


def write_json(dest: Path, body: dict) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, separators=(",", ":")) + "\n")
    tmp.replace(dest)


def write_shard(dest: Path, rec: dict) -> None:
    """Public shard (top MAX_ROWS) plus the full book in fb/{quarter}/ (paid; R2 only)."""
    write_json(dest, slim(rec))
    if rec.get("ok") and rec.get("quarter"):
        write_json(full_path(rec), slim(rec, None, FB_COLUMNS) | {"source": "SEC EDGAR"})


def has_full_book(rec: dict) -> bool:
    """A shard with every position, or one whose full book is already in fb/ (copied there if needed)."""
    if not rec.get("ok") or not rec.get("quarter"):
        return True
    path = full_path(rec)
    if path.exists():
        try:  # every row needs its unit fields (1 and false when unscaled): a book written before them is fetched again
            return "value_as_filed" in (json.loads(path.read_text()).get("columns") or [])
        except ValueError:
            return False
    if rec.get("truncated"):
        return False
    write_json(path, rec | {"source": "SEC EDGAR"})
    return True


def read_x1000_in_dollars(book: dict) -> bool:
    """A stored book read x1000 though it is in dollars as filed (parse.dollars_as_filed): Decagon 2026Q3, Lennar and
    the books of every stored quarter the peers price, read before the rule."""
    cols = book.get("columns") or []
    if not book.get("ok") or "value_scale" not in cols:
        return False
    rows = [dict(zip(cols, r)) for r in book.get("rows") or []]
    scales = sorted(r.get("value_scale") or 1.0 for r in rows if (r.get("value") or 0) > 0)
    if not scales or scales[len(scales) // 2] < 300:
        return False
    share = [(r.get("cusip"), r.get("value_as_filed") or 0, r.get("shares") or 0) for r in rows
             if not r.get("put_call") and r.get("shares_type") != "PRN"]
    return dollars_as_filed(share, book.get("quarter") or "", consensus(), book.get("filing_date") or "")


def as_filed_in_dollars(book: dict) -> dict:
    """The book with every line at its value as filed (the live read's per-line check still takes a share line priced
    above $20k a share down by 1000), its cover as filed and its unit fields reset: in dollars, unit_fix 1."""
    cols = book["columns"]
    ix = {c: i for i, c in enumerate(cols)}
    rows = []
    for r in book["rows"]:
        r = list(r)
        v = r[ix["value_as_filed"]] or 0
        if not r[ix["put_call"]] and r[ix["shares_type"]] != "PRN" and row_overstated(r[ix["cusip"]], v, r[ix["shares"]] or 0):
            v /= 1000
        r[ix["value"]] = int(v)
        r[ix["value_scale"]] = float(f"{v / r[ix['value_as_filed']]:.6g}") if r[ix["value_as_filed"]] else 1.0
        r[ix["value_adjusted"]] = abs(v - (r[ix["value_as_filed"]] or 0)) > 0.5
        rows.append(r)
    rows.sort(key=lambda r: -(r[ix["value"]] or 0))
    filed = sum(r[ix["value_as_filed"]] or 0 for r in rows)
    c = book.get("cover_total")
    cover = c / 1000 if c and filed and abs(c / 1000 - filed) <= 0.01 * filed else c
    return book | {"rows": rows, "total_value": round(sum(r[ix["value"]] for r in rows)), "cover_total": cover,
                   "values_in_thousands": False, "unit_fix": 1.0}


def fix_units_in_place() -> str:
    """Every stored fb/ book read x1000 though in dollars as filed (read_x1000_in_dollars) is rewritten from its own
    as-filed values, every quarter, with no EDGAR request; its public shard (f/, same accession) takes the new unit
    fields and enrich.fix_shards rebuilds its rows from the book. Idempotent: a fixed book is not flagged again."""
    fixed = []
    for p in sorted(FB.glob("*Q?/*.json")):
        book = read_json(p)
        if not book or not read_x1000_in_dollars(book):
            continue
        new = as_filed_in_dollars(book)
        write_json(p, new)
        shard = read_json(OUT / p.name)
        if shard and shard.get("accession") == new.get("accession") and shard.get("quarter") == new.get("quarter"):
            write_json(OUT / p.name, shard | {k: new[k] for k in ("cover_total", "values_in_thousands", "unit_fix")})
        fixed.append(f"{p.parent.name}/{p.stem} ${book.get('total_value') or 0:,.0f}->${new['total_value']:,.0f}")
    return f"{len(fixed)} books read x1000 though in dollars as filed, now as filed: {' '.join(fixed)}"


class NewestUnreadable(Exception):
    """The newest period's filing could not be read (Findell's 2026Q3 13F-HR/A, read moments after acceptance on Nov
    23, put its shard back on 2026Q2): the filer keeps its last book and the next run tries again."""


def reported_by_other(cik: str, group: list, submissions: dict) -> dict | None:
    """A period RESTATED to a placeholder table (no holdings) beside a 13F-NT for the same period: another manager
    reports the holdings (AEW's 2026Q3, restated Nov 23 to one 000000000 $0 line after its Nov 9 13F-NT)."""
    restated = [m for m in group if m.form != "13F-HR" and amend_type(cik, m) == "RESTATEMENT"]
    notices = [m for m in list_notices(submissions) if m.report_date == group[0].report_date]
    if not (restated and notices):
        return None
    m = max(restated, key=lambda m: (m.filing_date, m.accepted_at or "", m.accession))
    return {"ok": False, "cik": cik, "name": submissions.get("name") or "", "status": "reported_by_other",
            "quarter": quarter_label(group[0].report_date), "accession": m.accession, "filing_date": m.filing_date,
            "accepted_at": m.accepted_at or None, "notice": max(notices, key=lambda n: n.filing_date).accession,
            "error": "reported by another manager: restated to a placeholder table beside a 13F notice"}


NO_MANAGER = {"", "none", "n/a", "na", "not applicable", "-", "--"}


def names_manager(r: dict) -> bool:
    """An otherManager entry that names a manager: a CIK, a 13F file number, or a name that is not a placeholder
    (Morningstar Investment Services' 2026Q3 13F-NT lists one entry, name "NONE", no CIK or file number)."""
    return bool(r.get("cik") or (r.get("file_number") or "").strip()
                or (r.get("name") or "").strip().strip(".").lower() not in NO_MANAGER)


def notice_only(cik: str, metas: list, submissions: dict) -> dict | None:
    """A 13F-NT for a period after the filer's newest 13F-HR: another manager reports its holdings from then on, so its
    last book is no longer current (Vanguard Group: 13F-NT from 2026Q1, its holdings in Vanguard Capital Management's
    and Portfolio Management's 13F-HRs; Nuveen Asset Management from 2025Q1). Not a sale: no holder, no exits."""
    newest = max((m.report_date for m in metas), default="")
    later = [n for n in list_notices(submissions) if n.report_date > newest]
    if not later:
        return None
    n = max(later, key=lambda n: (n.report_date, n.filing_date, n.accession))
    reporters = [r for r in notice_reporters(cik, n.accession).get("reporters") or [] if names_manager(r)]
    if not reporters:  # a notice naming no other manager (Morningstar Investment Services 2026Q3: "NONE"): the last
        # book stands, as notice_pending (lead, Dec 13)
        return None
    return {"ok": False, "cik": cik, "name": submissions.get("name") or "", "status": "reported_by_other",
            "quarter": quarter_label(n.report_date), "accession": n.accession, "filing_date": n.filing_date,
            "accepted_at": n.accepted_at or None, "notice": n.accession, "reported_by": reporters,
            "error": "reported by another manager: 13F-NT after its last 13F-HR"}


def ingest_one(cik: str) -> dict:
    submissions = fetch_submissions(cik)
    metas = list_13f(submissions)
    if other := notice_only(cik, metas, submissions):
        return other
    if not metas:
        return {"ok": False, "cik": cik, "error": "no 13F-HR"}
    last_error = "no usable table"
    empty = None  # a newer 13F-HR that lists no holdings (Presima and Redwood 2026Q2: one "None", $0 line)
    # Latest period whose original (or restated) book parses; falls back one quarter only when that period is empty.
    for i, group in enumerate(quarter_groups(metas, 2)):
        try:
            loaded = load_period(cik, group, {})
            if loaded is None and i == 0 and (other := reported_by_other(cik, group, submissions)):
                return other
            if loaded is None:
                last_error = f"empty {group[0].report_date}"
                empty = empty or {"quarter": quarter_label(group[0].report_date), "accession": group[0].accession,
                                  "filing_date": group[0].filing_date}
                continue
            return {"ok": True, "cik": cik, "name": submissions.get("name") or "", **loaded,
                    **({"empty_latest": empty} if empty else {})}
        except Exception as exc:
            if i == 0:  # never an older quarter in its place: the last book stands until this one reads
                raise NewestUnreadable(f"{group[0].report_date} {group[0].accession}: {exc}") from exc
            last_error = str(exc)
    return {"ok": False, "cik": cik, "error": last_error}


def filing_quarters(today: date) -> list[tuple[int, int]]:
    q = (today.month - 1) // 3 + 1
    prev = (today.year, q - 1) if q > 1 else (today.year - 1, 4)
    return [prev, (today.year, q)]


def index_filings() -> tuple[dict[str, dict], dict[str, dict]]:
    """Newest 13F-HR(/A) and newest 13F-NT(/A) per CIK across the previous and current filing quarters."""
    merged: dict[str, dict] = {}
    notices: dict[str, dict] = {}
    tmp = Path(os.environ.get("RUNNER_TEMP") or "/tmp")
    for year, q in filing_quarters(date.today()):
        url = f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{q}/form.idx"
        path = tmp / f"copybook-form-{year}Q{q}.idx"
        try:
            path.write_bytes(get(url))
        except FileNotFoundError:
            continue
        for cik, rec in parse_index(path).items():
            if cik not in merged or rec["filing_date"] >= merged[cik]["filing_date"]:
                merged[cik] = rec
        for cik, rec in parse_index(path, frozenset(NOTICE_FORMS)).items():
            if cik not in notices or rec["filing_date"] >= notices[cik]["filing_date"]:
                notices[cik] = rec
    return merged, notices


def with_notices(indexed: dict[str, dict], notices: dict[str, dict], known) -> dict[str, dict]:
    """The 13F-HR index plus each 13F-NT newer than the filer's newest 13F-HR, for filers on file (known(cik): in the
    catalog or with a full book): a filer whose holdings another manager now reports is fetched again (notice_only)
    and drops out of the holder index. A 13F-NT filer with no book on file is never added."""
    out = dict(indexed)
    for cik, rec in notices.items():
        if rec["filing_date"] > (indexed.get(cik) or {}).get("filing_date", "") and known(cik):
            out[cik] = rec
    return out


NOTICE_MAX = int(os.environ.get("COPYBOOK_NOTICE_MAX_REQUESTS", "300"))  # SEC requests on the 13F-NT path per run (lead, Dec 12)


def units_missing(q: str | None) -> tuple[int, int]:
    """(ok fb/{q} books without unit columns, ok fb/{q} books): reported each full run until it reaches 0 (lead, Dec 12)."""
    miss = n = 0
    for p in (FB / q).glob("*.json") if q else ():
        b = read_json(p) or {}
        if b.get("ok"):
            n += 1
            miss += "value_as_filed" not in (b.get("columns") or [])
    return miss, n


def main() -> int:
    filers_path = DATA / "filers.json"
    catalog = json.loads(filers_path.read_text()) if filers_path.exists() else {"filers": []}
    by_cik = {f["cik"]: f for f in catalog["filers"]}
    indexed, noticed = {}, set()
    if os.environ.get("COPYBOOK_BULK_NO_INDEX") != "1":
        hr, notices = index_filings()
        quarters = [p for p in FB.glob("*Q?") if p.is_dir()]
        indexed = with_notices(hr, notices,
                               lambda cik: cik in by_cik or any((p / f"{cik}.json").exists() for p in quarters))
        noticed = {cik for cik in indexed if indexed[cik] is not hr.get(cik)}
    for cik, rec in indexed.items():
        f = by_cik.get(cik)
        if f is None:
            by_cik[cik] = f = {
                "cik": cik,
                "name": rec["name"],
                "slug": slugify(rec["name"]) + "-" + cik[-4:],
                "filing_date": rec["filing_date"],
            }
            catalog["filers"].append(f)
        elif rec["filing_date"] > (f.get("filing_date") or ""):
            f["filing_date"] = rec["filing_date"]
    catalog["filers"].sort(key=lambda f: f["name"].lower())
    filers = [f for f in catalog["filers"] if numeric_cik(f["cik"])]
    if LIMIT:
        filers = filers[:LIMIT]
    order = filers[::-1] if os.environ.get("COPYBOOK_BULK_REVERSE") == "1" else filers
    OUT.mkdir(parents=True, exist_ok=True)

    todo = []
    for f in order:
        dest = OUT / f"{f['cik']}.json"
        try:
            rec = json.loads(dest.read_text()) if dest.exists() else None
        except ValueError:  # partial write; refetch
            rec = None
        if rec is not None:
            f["ok"] = bool(rec.get("ok"))
            f["position_count"] = rec.get("position_count")
            f["quarter"] = rec.get("quarter")
            checked = rec.get("indexed_date") or rec.get("filing_date") or ""
            # Shards built from a 13F-HR/A before amendment handling are refetched once.
            stale_amend = rec.get("form") == "13F-HR/A" and "filing_key" not in rec
            if (f.get("filing_date") or "") <= checked and not stale_amend and has_full_book(rec):
                continue
        todo.append(f)

    todo.sort(key=lambda f: f["cik"] not in noticed)  # 13F-NT refetches first: the time budget never cuts them off
    print(f"bulk: {len(filers)} filers, {len(todo)} to fetch", flush=True)
    start = time.monotonic()
    done = 0
    unreadable: list[str] = []
    nt = {"spent": 0, "reported_by_other": [], "refetched": [], "skipped": []}

    def checkpoint() -> None:
        oks = [f for f in filers if f.get("ok")]
        catalog["count"] = len(catalog["filers"])
        catalog["holdings_ok"] = len(oks)
        catalog["holdings_fail"] = sum(1 for f in filers if f.get("ok") is False)
        catalog["source"] = "SEC EDGAR 13F-HR full-index"
        filers_path.write_text(json.dumps(catalog, separators=(",", ":")) + "\n")

    for f in todo:
        if BUDGET and time.monotonic() - start > BUDGET:
            print("bulk: time budget reached; next run continues", flush=True)
            break
        cik = f["cik"]
        dest = OUT / f"{cik}.json"
        if dest.exists():  # another worker may have fetched it since this run started
            try:
                rec = json.loads(dest.read_text())
                fresh = not (rec.get("form") == "13F-HR/A" and "filing_key" not in rec) and has_full_book(rec)
                if fresh and (f.get("filing_date") or "") <= (rec.get("indexed_date") or rec.get("filing_date") or ""):
                    f["ok"], f["position_count"], f["quarter"] = bool(rec.get("ok")), rec.get("position_count"), rec.get("quarter")
                    continue
            except ValueError:
                pass
        if cik in noticed and nt["spent"] + 6 > NOTICE_MAX:  # a filer takes about 3-6 requests  # not marked indexed: the next run tries again
            nt["skipped"].append(cik)
            continue
        print(f"{done + 1}/{len(todo)} {cik} {f.get('name', '')[:40]}", flush=True)
        before = REQUESTS[0]
        try:
            rec = ingest_one(cik)
        except NewestUnreadable as exc:  # nothing written and not marked indexed: the next run tries again
            if cik in noticed:
                nt["spent"] += REQUESTS[0] - before
            unreadable.append(cik)
            print(f"bulk: {cik} newest quarter unreadable ({exc}); keeping its last book", flush=True)
            continue
        except Exception as exc:
            traceback.print_exc()
            rec = {"ok": False, "cik": cik, "error": str(exc)}
        transient = any(x in str(rec.get("error") or "") for x in ("GET failed", "timed out", "Connection"))
        if not transient:  # transient failures retry next run
            rec["indexed_date"] = f.get("filing_date") or ""
        write_shard(OUT / f"{cik}.json", rec)
        if rec.get("status") == "reported_by_other":  # its full book of that period goes too: no holder, no exits
            write_json(full_path(rec), {k: rec[k] for k in ("ok", "cik", "name", "status", "quarter", "accession",
                                                            "notice", "reported_by") if k in rec} | {"source": "SEC EDGAR"})
        if cik in noticed:
            nt["spent"] += REQUESTS[0] - before
            nt["reported_by_other" if rec.get("status") == "reported_by_other" else "refetched"].append(cik)
        f["ok"] = bool(rec.get("ok"))
        f["position_count"] = rec.get("position_count")
        f["quarter"] = rec.get("quarter")
        done += 1
        if done % 50 == 0:
            checkpoint()
    checkpoint()
    print(f"bulk: fetched {done}; ok={catalog['holdings_ok']} fail={catalog['holdings_fail']}")
    print(f"bulk: newest quarter unreadable for {len(unreadable)} filers, last book kept, retried next run: "
          f"{unreadable[:20]}", flush=True)
    print(f"bulk: late filings backfilled: {backfill_late(order, time.monotonic())}", flush=True)
    print(f"bulk: late amendments: {reread_amended(time.monotonic())}", flush=True)
    print(f"bulk: units: {fix_units_in_place()}", flush=True)
    print(f"bulk: 13F-NT refetches: {len(noticed)} filers {sorted(noticed)}, {nt['spent']} SEC requests (cap {NOTICE_MAX}); "
          f"reported_by_other {len(nt['reported_by_other'])}: {nt['reported_by_other']}; refetched to their own book "
          f"{len(nt['refetched'])}: {nt['refetched']}; skipped at the cap {len(nt['skipped'])}: {nt['skipped']}", flush=True)
    q = max((f.get("quarter") or "" for f in filers if f.get("ok")), default="") or None
    miss, n = units_missing(q)
    print(f"bulk: unit fields: {miss} of {n} ok fb/{q} books still without them", flush=True)
    return 0


BACKFILL_BUDGET_S = float(os.environ.get("COPYBOOK_BACKFILL_BUDGET_S", "600"))


def backfill_late(order: list[dict], start: float) -> str:
    """fb/ books for stored quarters a filer filed on EDGAR after the SEC data set that covers them (Nordflint's 2026Q1
    and Q2, both filed Sep 4, after the Jun-Aug set). Each shard is checked once per set of stored quarters
    (backfill_checked); only filers missing a stored quarter before their latest are looked up."""
    stored = sorted(p.name for p in FB.glob("*Q?") if p.is_dir())
    key = ",".join(stored)
    looked = added = 0
    budget_hit = False
    for f in order:
        if time.monotonic() - start > BACKFILL_BUDGET_S:
            budget_hit = True
            break
        dest = OUT / f"{f['cik']}.json"
        try:
            rec = json.loads(dest.read_text()) if dest.exists() else None
        except ValueError:
            continue
        if not rec or not rec.get("ok") or not rec.get("quarter") or rec.get("backfill_checked") == key:
            continue
        missing = [q for q in stored if q < rec["quarter"] and not (FB / q / f"{f['cik']}.json").exists()]
        if missing:
            looked += 1
            try:
                subs = fetch_submissions(f["cik"])
                for group in quarter_groups(list_13f(subs), 8):
                    q = quarter_label(group[0].report_date)
                    if q not in missing:
                        continue
                    loaded = load_period(f["cik"], group, {})
                    if loaded:
                        book = {"ok": True, "cik": f["cik"], "name": subs.get("name") or rec.get("name") or "", **loaded}
                        write_json(FB / q / f"{f['cik']}.json", slim(book, None, FB_COLUMNS) | {"source": "SEC EDGAR"})
                        added += 1
            except Exception as exc:  # noqa: BLE001 - the next run tries again
                print(f"bulk: backfill {f['cik']}: {exc}", flush=True)
                continue
        write_json(dest, rec | {"backfill_checked": key})
    return (f"{added} books for {looked} filers looked up in {time.monotonic() - start:.0f} s"
            f"{' (budget reached)' if budget_hit else ''}; {checked_share(key)}")


def checked_share(key: str) -> str:
    """How many ok shards backfill_late has checked against the current fb/ quarter set (lead, Dec 11: reported, not
    gated; presence alone counts shards checked against an older set)."""
    ok = current = 0
    for p in OUT.glob("*.json"):
        try:
            rec = json.loads(p.read_text())
        except ValueError:
            continue
        if rec.get("ok"):
            ok += 1
            current += rec.get("backfill_checked") == key
    return f"{current}/{ok} ok shards ({current / ok if ok else 0:.0%}) checked against the current fb/ set {key}"


LATE_AMEND = FB / ".late_amendments.json"  # accession -> cover of each 13F-HR/A filed after SEC's last data set
AMEND_BUDGET_S = float(os.environ.get("COPYBOOK_AMEND_BUDGET_S", "900"))


def late_amendments(after: str) -> dict[str, dict]:
    """Every 13F-HR/A in EDGAR's form index filed after `after` (the end of SEC's last published 13F data set window):
    accession -> {cik, quarter, type, filing_date, value_total} from its cover page. Covers never change, so each is
    read once and kept in the fb/ cache (LATE_AMEND)."""
    seen = {}
    try:
        seen = json.loads(LATE_AMEND.read_text()) if LATE_AMEND.exists() else {}
    except ValueError:
        pass
    y, n = int(after[:4]), (int(after[5:7]) - 1) // 3 + 1
    today = date.today()
    while (y, n) <= (today.year, (today.month - 1) // 3 + 1):
        idx = get(f"https://www.sec.gov/Archives/edgar/full-index/{y}/QTR{n}/form.idx").decode("latin-1")
        for line in idx.splitlines():
            if not line.startswith("13F-HR/A "):
                continue
            parts = line.split()
            filed, cik = parts[-2], parts[-3].zfill(10)
            acc = parts[-1].rsplit("/", 1)[-1].removesuffix(".txt")
            if filed <= after or acc in seen:
                continue
            doc = fetch_primary_doc(cik, acc)
            if doc is None:  # not readable yet: the next run tries again
                continue
            seen[acc] = amendment_fields(cik, filed, doc)
        n, y = (1, y + 1) if n == 4 else (n + 1, y)
    write_json(LATE_AMEND, seen)
    return {a: v for a, v in seen.items() if v["filing_date"] > after}


def amendment_fields(cik: str, filed: str, doc: str) -> dict:
    """The cover fields reread_amended needs from a 13F-HR/A primary_doc.xml."""
    tag = lambda k: (m.group(1) if (m := re.search(rf"<(?:\w+:)?{k}>\s*([^<]+?)\s*<", doc, re.I)) else "")
    per = tag("reportCalendarOrQuarter")  # MM-DD-YYYY
    total = tag("tableValueTotal")
    return {"cik": cik, "filing_date": filed, "type": tag("amendmentType").upper(),
            "quarter": quarter_label(f"{per[6:10]}-{per[:2]}-{per[3:5]}") if len(per) == 10 else None,
            "value_total": float(total) if re.fullmatch(r"[0-9.]+", total) else None}


def behind(book: dict | None, acc: str, filed: str) -> bool:
    """A stored book that predates this amendment and doesn't already include it."""
    if not book or not book.get("ok"):
        return False
    known = {book.get("accession"), *(book.get("amendments") or []), *(f.get("accession") for f in book.get("filings") or [])}
    return acc not in known and (book.get("filing_date") or "") < filed


def reread_amended(start: float, after: str | None = None) -> str:
    """fb/ books a 13F-HR/A filed after SEC's last 13F data set replaced (RESTATEMENT) or added to (NEW HOLDINGS): the
    period is read again from EDGAR and picked as the live ingest picks it (build.pick_filings: the latest RESTATEMENT is
    the book, NEW HOLDINGS lines are merged in), even when has_full_book() calls the stored book complete. Neither the
    data sets (two windows per period) nor the shard refresh (a filer's latest period only) re-reads an older period:
    Allianz Asset Management's 2026Q2 RESTATEMENT of Sep 2 ($123.1B) never replaced the Aug 14 original ($112.2B) in fb/.
    Every full run; the log names the stored books still behind an amendment (0 once each has been read again), and
    those kept as stored because their base fails its own cover check (Taconic 2025Q1, Exor 2026Q1/Q2): a book already
    known wrong doesn't change here, not even by losing amendments it holds."""
    if after is None:
        from ingest.datasets import windows
        after = max(w[1] for w in windows()).isoformat()
    stored = {p.name for p in FB.glob("*Q?") if p.is_dir()}
    todo: dict[str, dict[str, list]] = {}  # cik -> quarter -> [(accession, type)]
    for acc, a in sorted(late_amendments(after).items()):
        if a["quarter"] in stored and a["type"] in ("RESTATEMENT", "NEW HOLDINGS") and \
                behind(read_json(FB / a["quarter"] / f"{a['cik']}.json"), acc, a["filing_date"]):
            todo.setdefault(a["cik"], {}).setdefault(a["quarter"], []).append((acc, a["type"]))
    kinds = [t for qs in todo.values() for accs in qs.values() for _, t in accs]
    fixed, left, kept = [], [], []
    for cik, qs in sorted(todo.items()):
        if time.monotonic() - start > AMEND_BUDGET_S:
            left.extend(f"{cik}/{q}" for q in qs)
            continue
        try:
            subs = fetch_submissions(cik)
            groups = {quarter_label(g[0].report_date): g for g in quarter_groups(list_13f(subs), 12)}
            for q, accs in sorted(qs.items()):
                loaded = load_period(cik, groups[q], {}) if q in groups else None
                book = {"ok": True, "cik": cik, "name": subs.get("name") or "", **loaded} if loaded else None
                if book is None or any(behind(book, acc, "9999") for acc, _ in accs):
                    left.append(f"{cik}/{q}")  # EDGAR's submissions don't list it yet: the next run tries again
                    continue
                if any(f.get("skipped") for f in book.get("filings") or []):
                    kept.append(f"{cik}/{q}")  # its base fails its own cover check: stays as stored for its own fix
                    continue
                write_json(FB / q / f"{cik}.json", slim(book, None, FB_COLUMNS) | {"source": "SEC EDGAR"})
                fixed.append(f"{cik}/{q}")
        except Exception as exc:  # noqa: BLE001 - the next run tries again
            print(f"bulk: late amendment {cik}: {exc}", flush=True)
            left.extend(f"{cik}/{q}" for q in qs if f"{cik}/{q}" not in fixed)
    return (f"{sum(len(qs) for qs in todo.values())} stored books behind a 13F-HR/A filed after {after} "
            f"({kinds.count('RESTATEMENT')} RESTATEMENT, {kinds.count('NEW HOLDINGS')} NEW HOLDINGS); read again "
            f"{len(fixed)}: {' '.join(fixed)}; still behind {len(left)}: {' '.join(left)}; kept as stored, base fails "
            f"cover check {len(kept)}: {' '.join(kept)}")


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text()) if path.exists() else None
    except ValueError:
        return None


if __name__ == "__main__":
    raise SystemExit(main())
