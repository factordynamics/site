#!/usr/bin/env python3
"""Full 13F books for every filer from the SEC's quarterly Form 13F data sets.

https://www.sec.gov/data-research/sec-markets-data/form-13f-data-sets publishes every
13F information table, back to 2013Q2, as one zip per filing window. One period's
filings land in the window that starts at its quarter end (late filings and
amendments in the next one), so a period is read from those two windows.

Each period's books go to data/fb/{YYYYQn}/{cik}.json (full, uncapped; paid data,
never on Pages), in the same column layout as the public f/{cik}.json shards. The
book for a (filer, period) is picked like the live ingest: the original 13F-HR,
replaced by a RESTATEMENT amendment, plus NEW HOLDINGS amendments merged in.

    python ingest/datasets.py            # seed the stock period and the one before it
    python ingest/datasets.py 2025Q4     # seed given periods
A period is skipped once fb/{period}/.complete exists.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ingest.edgar import ARCHIVE_BASE, get
from ingest.parse import ABOVE_20K, DOLLARS_FROM, dollars_as_filed, unit_fix
from ingest.managers import clean_name

WEB = Path(os.environ.get("COPYBOOK_WEB_DIR") or (ROOT / "web"))
DATA = WEB / "data"
FB = DATA / "fb"
CACHE = Path(os.environ.get("COPYBOOK_DATASET_CACHE") or (Path(os.environ.get("RUNNER_TEMP") or "/tmp") / "copybook-13f-sets"))
PAGE = f"{ARCHIVE_BASE}/data-research/sec-markets-data/form-13f-data-sets"
COLUMNS = ("ticker", "issuer", "title", "cusip", "put_call", "shares", "value", "shares_type")
# Bump when the fb/ book layout changes: periods seeded by an older format are read again.
FORMAT = "4"  # 2: shares_type (SH, or PRN where shares is a principal amount); 3: re-filed books not double-counted;
# 4: per-row source_accession and unit fields (value_as_filed, value_scale, value_adjusted)
BOOK_COLUMNS = COLUMNS + ("source_accession", "value_as_filed", "value_scale", "value_adjusted")
MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
csv.field_size_limit(10_000_000)


def sec_date(s: str) -> str:
    """'30-JUN-2026' -> '2026-06-30'."""
    d, m, y = s.strip().split("-")
    return f"{y}-{MONTHS[m.upper()]:02d}-{int(d):02d}"


def quarter_of(report_date: str) -> str:
    return f"{report_date[:4]}Q{(int(report_date[5:7]) - 1) // 3 + 1}"


def quarter_end(q: str) -> date:
    y, n = int(q[:4]), int(q[5])
    return date(y, 12, 31) if n == 4 else date(y, 3 * n + 1, 1) - timedelta(days=1)


def prev_quarter(q: str) -> str:
    y, n = int(q[:4]), int(q[5])
    return f"{y - 1}Q4" if n == 1 else f"{y}Q{n - 1}"


def stock_period(today: date) -> str:
    """Newest quarter whose 45-day 13F deadline passed at least 3 days ago (filing season over)."""
    q = quarter_of(today.isoformat())
    for _ in range(3):
        q = prev_quarter(q)
        if quarter_end(q) + timedelta(days=48) <= today:
            return q
    return q


def windows() -> list[tuple[date, date, str]]:
    """(first filing date, last filing date, url) for every published data set."""
    html = get(PAGE).decode("utf-8", "replace")
    out = []
    for path in sorted(set(re.findall(r'href="([^"]*form13f\.zip)"', html))):
        name = path.rsplit("/", 1)[-1]
        url = path if path.startswith("http") else ARCHIVE_BASE + path
        m = re.match(r"(\d{2}[a-z]{3}\d{4})-(\d{2}[a-z]{3}\d{4})_form13f", name)
        if m:
            a, b = (datetime.strptime(x, "%d%b%Y").date() for x in m.groups())
        else:
            m = re.match(r"(\d{4})q([1-4])_form13f", name)
            if not m:
                continue
            y, n = int(m.group(1)), int(m.group(2))
            a = date(y, 3 * n - 2, 1)
            b = quarter_end(f"{y}Q{n}")
        out.append((a, b, url))
    return sorted(out)


def sets_for(q: str, published: list[tuple[date, date, str]]) -> list[str] | None:
    """The window holding most of q's filings plus the next one; None until the first is out."""
    end = quarter_end(q)
    main = [w for w in published if w[0] <= end + timedelta(days=45) <= w[1]]
    if not main:
        return None
    later = [w for w in published if w[0] > main[0][1]][:1]
    return [w[2] for w in main[:1] + later]


def fetch_set(url: str) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / url.rsplit("/", 1)[-1]
    if not path.exists():
        tmp = path.with_suffix(".part")
        tmp.write_bytes(get(url))
        tmp.replace(path)
    return path


def _rows(z: zipfile.ZipFile, name: str):
    member = next(n for n in z.namelist() if n.upper().endswith(name))
    with z.open(member) as fh:
        text = io.TextIOWrapper(fh, encoding="utf-8", errors="replace", newline="")
        reader = csv.reader(text, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader)
        for r in reader:
            if len(r) >= len(header):
                yield dict(zip(header, r))


def pick(filings: list[dict], accepted=None) -> tuple[dict | None, list[dict]]:
    """Same rule as build.pick_filings, on data set cover pages."""
    if accepted is None:
        from ingest.edgar import accepted_time as accepted
    by_date = lambda f: (f["filing_date"], f["accession"])
    originals = sorted((f for f in filings if not f["amendment"]), key=by_date)
    amends = sorted((f for f in filings if f["amendment"]), key=by_date)
    restated = [f for f in amends if f["amendment_type"] == "RESTATEMENT"]
    unknown = [f for f in amends if not f["amendment_type"]]
    base = (restated or originals or unknown or [None])[-1]
    if base is None:
        return None, []
    extra = [f for f in amends if f["amendment_type"] == "NEW HOLDINGS" and f["filing_date"] >= base["filing_date"]
             and not superseded_same_day(f, base, accepted)]
    return base, extra


def superseded_same_day(f: dict, base: dict, accepted) -> bool:
    """A NEW HOLDINGS filed the same day as the RESTATEMENT base but accepted before it is superseded by it, as in
    build.pick_filings. Data sets carry no acceptance time, so both are read from EDGAR's filing index (Coastal Bridge
    2025Q1: NEW HOLDINGS 0001725547-25-003736 at 13:55:21, RESTATEMENT -003737 at 13:55:29 on Aug 25). Without
    both times the same day still counts as after."""
    if f["filing_date"] != base["filing_date"] or base.get("amendment_type") != "RESTATEMENT":
        return False
    fa, ba = accepted(f["cik"], f["accession"]), accepted(base["cik"], base["accession"])
    if not (fa and ba):
        print(f"datasets: acceptance time unread for {f['accession']} or {base['accession']}; same day counts as after",
              flush=True)
    return bool(fa and ba and fa < ba)


def read_period(q: str, zips: list[Path], ciks: set[str] | None = None) -> dict[str, dict]:
    """{cik: book} for every filer (or the given CIKs) that filed holdings for q."""
    want_date = quarter_end(q).isoformat()
    filings: dict[str, dict] = {}
    for zp in zips:
        with zipfile.ZipFile(zp) as z:
            for r in _rows(z, "SUBMISSION.TSV"):
                if not r["SUBMISSIONTYPE"].startswith("13F-HR"):
                    continue
                if sec_date(r["PERIODOFREPORT"]) != want_date:
                    continue
                cik = r["CIK"].strip().zfill(10)
                if ciks is not None and cik not in ciks:
                    continue
                filings[r["ACCESSION_NUMBER"]] = {
                    "accession": r["ACCESSION_NUMBER"], "cik": cik, "form": r["SUBMISSIONTYPE"],
                    "filing_date": sec_date(r["FILING_DATE"]), "amendment": r["SUBMISSIONTYPE"] != "13F-HR",
                    "amendment_type": "", "name": "",
                }
            for r in _rows(z, "COVERPAGE.TSV"):
                f = filings.get(r["ACCESSION_NUMBER"])
                if f:
                    f["amendment_type"] = (r.get("AMENDMENTTYPE") or "").strip().upper()
                    f["name"] = clean_name(r.get("FILINGMANAGER_NAME") or "")
    by_cik: dict[str, list[dict]] = {}
    for f in filings.values():
        by_cik.setdefault(f["cik"], []).append(f)
    chosen: dict[str, tuple[dict, list[dict]]] = {}
    use: dict[str, str] = {}  # accession -> cik
    for cik, fs in by_cik.items():
        base, extra = pick(fs)
        if base:
            chosen[cik] = (base, extra)
            for f in [base, *extra]:
                use[f["accession"]] = cik
    # accession -> {(cusip, put_call): [issuer, title, cusip, put_call, shares, value]}
    lines: dict[str, int] = {}
    books: dict[str, dict[tuple, list]] = {}
    for zp in zips:
        with zipfile.ZipFile(zp) as z:
            for r in _rows(z, "INFOTABLE.TSV"):
                acc = r["ACCESSION_NUMBER"]
                if acc not in use:
                    continue
                lines[acc] = lines.get(acc, 0) + 1
                cusip = r["CUSIP"].strip().upper()
                if not cusip:
                    continue
                pc = (r.get("PUTCALL") or "").strip().upper()
                pc = pc if pc in ("PUT", "CALL") else None
                try:
                    value, shares = float(r["VALUE"] or 0), float(r["SSHPRNAMT"] or 0)
                except ValueError:
                    continue
                typ = "PRN" if (r.get("SSHPRNAMTTYPE") or "").strip().upper() == "PRN" else "SH"
                key = (cusip, pc or "", typ)
                b = books.setdefault(acc, {})
                row = b.get(key)
                if row is None:
                    b[key] = [r["NAMEOFISSUER"].strip(), r["TITLEOFCLASS"].strip(), cusip, pc, shares, value, typ]
                else:
                    row[4] += shares
                    row[5] += value
    out = {}
    for cik, (base, extra) in chosen.items():
        out[cik] = book(q, base, extra, books, lines)
    return out


def refiled(base_rows: dict, extra_rows: dict) -> bool:
    """A NEW HOLDINGS amendment repeating most of the book: a mislabeled full re-filing (as build.py)."""
    keys = {k[:2] for k in base_rows}
    new = {k[:2] for k in extra_rows}
    if not keys or not new:
        return False
    if len(keys & new) > 0.5 * len(keys):
        return True
    ratio = sum(r[5] for r in extra_rows.values()) / (sum(r[5] for r in base_rows.values()) or 1)
    return 0.8 <= ratio <= 1.25 and len(new) >= 0.5 * len(keys)


def book(q: str, base: dict, extra: list[dict], books: dict, lines: dict) -> dict:
    merged: dict[tuple, list] = {}
    filed: dict[tuple, float] = {}  # VALUE as filed, summed like the row
    first: dict[tuple, str] = {}  # the first of the period's filings that lists the row
    replaced: list[str] = []
    seen: dict = {}
    for f in extra:  # a re-filed full book becomes the base; what it repeats is dropped
        if refiled({**books.get(base["accession"], {}), **seen}, books.get(f["accession"], {})):
            replaced.append(base["accession"])
            replaced.extend(e["accession"] for e in extra[:extra.index(f)] if e["accession"] not in replaced)
            base, seen = f, {}
        else:
            seen.update(books.get(f["accession"], {}))
    extra = [f for f in extra if f["accession"] not in replaced and f is not base
             and f["filing_date"] >= base["filing_date"]]
    for f in [base, *extra]:
        rows = books.get(f["accession"], {})
        thousands = f["filing_date"] < DOLLARS_FROM
        for key, r in rows.items():
            filed[key] = filed.get(key, 0) + r[5]
            first.setdefault(key, f["accession"])
            v = r[5] * (1000 if thousands else 1)
            if key in merged:
                merged[key][4] += r[4]
                merged[key][5] += v
            else:
                merged[key] = r[:5] + [v] + r[6:]
    rows = [r + [first[k], filed[k]] for k, r in merged.items()]
    # Same implied-price checks as the live ingest (filing-level, then single lines).
    from ingest.build import consensus  # build imports this module
    dollars = dollars_as_filed([(r[2], r[8], r[4]) for r in rows if not r[3] and r[6] == "SH"], q, consensus(),
                               base["filing_date"])  # no cover here: the peers' prices only (Lepercq 2026Q2)
    factor = 1.0 if dollars else unit_fix([(r[5], r[4]) for r in rows if not r[3] and r[6] == "SH"])
    for r in rows:
        r[5] *= factor
        if not r[3] and r[6] == "SH" and r[4] > 0 and r[5] / r[4] > 20_000 and r[2] not in ABOVE_20K:
            r[5] /= 1000
    rows = [r for r in rows if r[5] > 0 and r[2] != "000000000"]
    rows.sort(key=lambda r: r[5], reverse=True)
    total = sum(r[5] for r in rows)
    accession = base["accession"]
    return {
        "ok": bool(rows),
        "cik": base["cik"],
        "name": base["name"],
        "form": base["form"],
        "accession": accession,
        "filing_date": base["filing_date"],
        "report_date": quarter_end(q).isoformat(),
        "quarter": q,
        "sec_url": f"{ARCHIVE_BASE}/Archives/edgar/data/{int(base['cik'])}/{accession.replace('-', '')}/{accession}-index.html",
        "line_count": sum(lines.get(f["accession"], 0) for f in [base, *extra]),
        "position_count": len(rows),
        "total_value": round(total),
        "values_in_thousands": base["filing_date"] < DOLLARS_FROM or factor > 1,
        "unit_fix": factor,
        "amendments": [f["accession"] for f in extra],
        "superseded": replaced,
        "mislabeled_amendment": bool(replaced),
        "source": "SEC Form 13F data set",
        "columns": list(BOOK_COLUMNS),
        "rows": [[None, r[0], r[1], r[2], r[3], round(r[4]), round(r[5]), r[6], r[7], r[8],
                  float(f"{r[5] / r[8]:.6g}") if r[8] else 1.0 if not r[5] else None, abs(r[5] - r[8]) > 0.5]
                 for r in rows],
    }


def attach_tickers(rows: list[list], cusip_map: dict[str, str]) -> None:
    for r in rows:
        r[0] = cusip_map.get(r[3]) or None


def write_period(q: str, books: dict[str, dict]) -> None:
    folder = FB / q
    folder.mkdir(parents=True, exist_ok=True)
    cmap_path = Path(os.environ.get("COPYBOOK_CUSIP_MAP") or (DATA / "cusip_map.json"))
    cmap = json.loads(cmap_path.read_text()) if cmap_path.exists() else {}
    for cik, b in books.items():
        if not b["ok"]:
            continue
        path = folder / f"{cik}.json"
        if path.exists():
            try:  # a live EDGAR book for a newer filing of the same period wins
                old = json.loads(path.read_text())
                if old.get("status") == "reported_by_other":  # restated to a placeholder beside a 13F-NT (AEW 2026Q3)
                    continue
                if old.get("source") != b["source"] and old.get("filing_date", "") >= b["filing_date"]:
                    continue
            except ValueError:
                pass
        attach_tickers(b["rows"], cmap)
        path.write_text(json.dumps(b, separators=(",", ":")) + "\n")


def seed(periods: list[str]) -> int:
    published = None
    done = 0
    for q in periods:
        marker = FB / q / ".complete"
        try:
            if json.loads(marker.read_text()).get("format") == FORMAT:
                continue
        except (OSError, ValueError):
            pass
        published = published or windows()
        urls = sets_for(q, published)
        if not urls:
            print(f"datasets: no SEC data set for {q} yet; live EDGAR books only")
            continue
        zips = [fetch_set(u) for u in urls]
        books = read_period(q, zips)
        write_period(q, books)
        # Complete only once the late-filing window is out too.
        if len(urls) == 2:
            marker.write_text(json.dumps({"sets": urls, "filers": len(books), "format": FORMAT}) + "\n")
        print(f"datasets: {q}: {sum(1 for b in books.values() if b['ok'])} filer books from {len(urls)} data set(s)")
        done += 1
    return done


def lines_changed(old: dict, new: dict) -> str:
    """Which lines differ, as the refetch gate names them: 'CUSIP put_call fields' for the largest by value, then +n."""
    def lines(b):
        cols = b.get("columns") or []
        if not all(c in cols for c in ("cusip", "put_call", "shares", "value")):
            return {}
        i = [cols.index(c) for c in ("cusip", "put_call", "shares", "value")]
        out: dict = {}
        for r in b.get("rows") or []:
            k = (r[i[0]], r[i[1]] or "")
            sh, v = out.get(k, (0, 0))
            out[k] = (sh + (r[i[2]] or 0), v + round(r[i[3]] or 0))
        return out
    a, b = lines(old), lines(new)
    diff = []
    for k in set(a) | set(b):
        x, y = a.get(k), b.get(k)
        if x == y:
            continue
        what = "added" if x is None else "removed" if y is None else \
            ",".join(f for f, p, q in (("shares", x[0], y[0]), ("value", x[1], y[1])) if p != q)
        diff.append((abs((y or (0, 0))[1] - (x or (0, 0))[1]), f"{k[0]}{' ' + k[1] if k[1] else ''} {what}"))
    diff.sort(key=lambda d: -d[0])
    return "; ".join(w for _, w in diff[:3]) + (f"; +{len(diff) - 3} more" if len(diff) > 3 else "")


def reseed_diff(q: str, books: dict[str, dict]) -> dict:
    """What re-reading q from SEC's data sets would change in fb/{q}: books a late filer adds, and existing books whose
    filing, total value or position count would change (a live EDGAR book write_period keeps is never changed)."""
    folder = FB / q
    added, changed, same = [], [], 0
    for cik, b in sorted(books.items()):
        if not b["ok"]:
            continue
        path = folder / f"{cik}.json"
        try:
            old = json.loads(path.read_text()) if path.exists() else None
        except ValueError:
            old = None
        if old and old.get("status") == "reported_by_other":
            same += 1  # write_period keeps it: another manager reports this filer's holdings
            continue
        if not old or not old.get("ok"):
            added.append(cik)
            continue
        if old.get("source") != b["source"] and old.get("filing_date", "") >= b["filing_date"]:
            same += 1  # write_period keeps the newer live EDGAR book
            continue
        before = (old.get("accession"), round(old.get("total_value") or 0), old.get("position_count"))
        after = (b["accession"], b["total_value"], b["position_count"])
        if before != after:
            changed.append({"cik": cik, "name": b["name"], "accession": [before[0], after[0]],
                            "total_value": [before[1], after[1]], "positions": [before[2], after[2]],
                            "dollars": abs(after[1] - before[1]), "what": lines_changed(old, b)})
        else:
            same += 1
    changed.sort(key=lambda c: -c["dollars"])
    return {"quarter": q, "added": len(added), "added_ciks": added, "unchanged": same, "changed": changed}


def reseed(q: str) -> int:
    """Re-read q with its late-filing window (lead, Nov 22: one quarter per night, alone in its full run). Books may
    only be added; if any existing book's filing, total or position count would change, nothing is written, the diff is
    reported and the run fails before anything publishes. Otherwise the books are written and q marked complete."""
    urls = sets_for(q, windows())
    if not urls or len(urls) < 2:
        print(f"::error::datasets: re-seed {q}: SEC's data set and its late window aren't both out ({urls})")
        return 1
    books = read_period(q, [fetch_set(u) for u in urls])
    d = reseed_diff(q, books)
    lines = [f"- {c['name']} {c['cik']}: ${c['dollars']:,}: accession {c['accession'][0]} -> {c['accession'][1]}, total "
             f"${c['total_value'][0]:,} -> ${c['total_value'][1]:,}, positions {c['positions'][0]} -> {c['positions'][1]}"
             + (f"; {c['what']}" if c.get("what") else "") for c in d["changed"]]
    head = (f"datasets: re-seed {q} from {len(urls)} data sets: {d['added']} books added, {d['unchanged']} unchanged, "
            f"{len(d['changed'])} existing books would change")
    print(head + "".join("\n" + x for x in lines[:20]), flush=True)
    print(f"datasets: re-seed {q} added books: {' '.join(d['added_ciks'])}", flush=True)  # each late filer, by CIK
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### Re-seed {q}\n\n{head}\n\n" + "".join(x + "\n" for x in lines[:200]) + "\n")
    if d["changed"]:
        print(f"::error::datasets: re-seed {q} held: {len(d['changed'])} existing books would change; nothing written")
        return 1
    write_period(q, books)
    (FB / q / ".complete").write_text(json.dumps({"sets": urls, "filers": len(books), "format": FORMAT}) + "\n")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--reseed"]:
        return reseed(argv[1])
    periods = argv or [(p := stock_period(date.today())), prev_quarter(p)]
    seed(periods)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
