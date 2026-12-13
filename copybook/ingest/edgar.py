"""Fetch 13F-HR filings from SEC EDGAR. Holdings as filed only."""

from __future__ import annotations

import atexit
import json
import os
import re
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "Factor Dynamics Copybook copybook@factordynamics.com"
DATA_BASE = "https://data.sec.gov"
ARCHIVE_BASE = "https://www.sec.gov"
MIN_INTERVAL = float(os.environ.get("COPYBOOK_SEC_INTERVAL", "0.12"))  # stay under 10 req/s
# Overnight rate (lead, Nov 20): full runs 0.4 s and keepalive runs 1.0 s from 23:00 to 10:45 UTC, filing runs
# unchanged (4 + 2.5 + 1 = 7.5 req/s). The window ends before EDGAR's 06:00 ET listing of after-hours filings (11:00Z),
# so keepalive is back at its daytime rate first. Judged per request, so a run crossing 10:45Z slows down mid-run.
_night = os.environ.get("COPYBOOK_SEC_INTERVAL_NIGHT")
NIGHT_INTERVAL = float(_night) if _night else None
NIGHT_WINDOW = ((23, 0), (10, 45))  # UTC, start inclusive, end exclusive

_last_request = 0.0


def night(now: time.struct_time | None = None) -> bool:
    t = now or time.gmtime()
    hm = (t.tm_hour, t.tm_min)
    return hm >= NIGHT_WINDOW[0] or hm < NIGHT_WINDOW[1]


def interval(now: time.struct_time | None = None) -> float:
    """Seconds between requests now: the overnight rate inside the window (unless SEC refused this run), else the
    daytime MIN_INTERVAL."""
    return NIGHT_INTERVAL if NIGHT_INTERVAL is not None and night(now) else MIN_INTERVAL


def _sleep():
    global _last_request
    elapsed = time.monotonic() - _last_request
    gap = interval()
    if elapsed < gap:
        time.sleep(gap - elapsed)
    _last_request = time.monotonic()


# SEC fair access (Nov 19): a 429 or 403 means EDGAR is refusing this IP and user agent, a block of about 10 minutes.
# Retrying hard keeps it going, so a refusal pauses the whole process (1 minute, then the 10-minute block), halves
# its request rate for the rest of the run, and gives up on the URL after REFUSED_TRIES; callers resume next run.
REFUSED_PAUSE_S = tuple(float(x) for x in (os.environ.get("COPYBOOK_SEC_REFUSED_PAUSE_S") or "60,600").split(","))
# gene (self-host, Dec 4): "600,600", at least 10 minutes after any 403 or 429; the wrapper also refuses to start a
# run inside that window. REQUESTS counts every request this process sent (logged at exit, for run measurements).
REQUESTS = [0]
atexit.register(lambda: REQUESTS[0] and print(f"edgar: {REQUESTS[0]} SEC requests this run", flush=True))
REFUSED_TRIES = 3
_refusals = 0  # consecutive refusals across every URL; a success resets it


def get(url: str, retries: int = 5) -> bytes:
    global MIN_INTERVAL, NIGHT_INTERVAL, _refusals
    backoff = 1.0
    last_err: Exception | None = None
    refused = 0
    for attempt in range(retries):
        _sleep()
        REQUESTS[0] += 1
        req = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
        try:
            with urlopen(req, timeout=45) as resp:
                body = resp.read()
            _refusals = 0
            return body
        except HTTPError as e:
            last_err = e
            if e.code in (403, 429):
                refused += 1
                if refused >= REFUSED_TRIES:
                    break
                retry_after = e.headers.get("Retry-After")
                wait = REFUSED_PAUSE_S[min(_refusals, len(REFUSED_PAUSE_S) - 1)]
                if retry_after and retry_after.isdigit():
                    wait = max(wait, float(retry_after))
                _refusals += 1
                NIGHT_INTERVAL = None  # back to the daytime rate at once, for the rest of the run
                MIN_INTERVAL = min(max(MIN_INTERVAL, 0.1) * 2, 2.0)
                print(f"edgar: SEC refused {url} ({e.code}); pausing {wait:.0f} s, then one request every "
                      f"{MIN_INTERVAL:.2f} s", flush=True)
                time.sleep(wait)
                continue
            if e.code >= 500:
                retry_after = e.headers.get("Retry-After")
                wait = float(retry_after) if retry_after and retry_after.isdigit() else backoff
                time.sleep(wait)
                backoff = min(backoff * 2, 60)
                continue
            if e.code == 404:
                raise FileNotFoundError(f"404 {url}") from e
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        except URLError as e:
            last_err = e
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
    raise RuntimeError(f"GET failed {url}: {last_err}")


def iso_utc(raw: str) -> str:
    """EDGAR's '2025-08-14T20:10:02.000Z' as '2025-08-14T20:10:02Z'; '' when missing."""
    return raw[:19] + "Z" if raw and len(raw) >= 19 else ""


def write_stamped(path, doc: dict, stamps: tuple[str, ...], indent: int | None = None) -> bool:
    """Writes doc as compact JSON. When the file already holds the same document apart from its run stamps (top-level
    keys such as generated_at), the old stamps stay and nothing is written, so an unchanged file keeps its bytes and the
    upload skips it. Only for files no reader takes as a liveness signal: index.json's generated_at must move every run
    (the API's curated_stale_since, /status/, holdterm's "updated"), and books.json's with it (holdterm reads books.json
    only when it is no older than index.json). Returns whether it changed."""
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = None
    rest = lambda d: {k: v for k, v in d.items() if k not in stamps}  # noqa: E731
    if isinstance(old, dict) and rest(old) == rest(doc):
        doc = doc | {k: old[k] for k in stamps if k in old and k in doc}
    text = (json.dumps(doc, indent=indent) if indent is not None else json.dumps(doc, separators=(",", ":"))) + "\n"
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    path.write_text(text)
    return True


@dataclass
class FilingMeta:
    cik: str
    accession: str
    form: str
    filing_date: str
    report_date: str
    primary_document: str
    accepted_at: str = ""  # EDGAR acceptance time, ISO UTC ("2025-08-14T20:10:02Z")


def fetch_submissions(cik: str, since: str | None = None, pages: dict | None = None) -> dict:
    """EDGAR's submissions JSON. `recent` holds only the last ~1,000 filings or a year, so a busy filer's older
    13F-HRs (FMR 2025Q2, JPMorgan 2025Q3) sit in its `files` pages: with `since` (YYYY-MM-DD), the 13F rows of every
    page filed on or after it are appended to `recent`. `pages` caches those rows by page, so each is fetched once."""
    padded = cik.zfill(10)
    raw = get(f"{DATA_BASE}/submissions/CIK{padded}.json")
    subs = json.loads(raw.decode("utf-8"))
    recent = subs.get("filings", {}).get("recent", {})
    n = len(recent.get("form", []))
    for page in subs.get("filings", {}).get("files") or [] if since else []:
        if (page.get("filingTo") or "") < since:
            continue
        key = f"{page.get('name')}|{page.get('filingCount')}|{page.get('filingTo')}"
        rows = (pages or {}).get(key)
        if rows is None:
            full = json.loads(get(f"{DATA_BASE}/submissions/{page['name']}").decode("utf-8"))
            keep = [i for i, f in enumerate(full.get("form", [])) if str(f).startswith("13F")]
            rows = {k: [v[i] for i in keep] for k, v in full.items()
                    if isinstance(v, list) and len(v) == len(full.get("form", []))}
            if pages is not None:
                pages[key] = rows
        m = len(rows.get("form", []))
        for k, v in list(recent.items()):
            if isinstance(v, list) and len(v) == n:
                recent[k] = v + (rows.get(k) or [""] * m)
        n += m
    return subs


HOLDINGS_FORMS = {"13F-HR", "13F-HR/A"}
NOTICE_FORMS = {"13F-NT", "13F-NT/A"}


def list_13f(submissions: dict, forms_wanted: set[str] = HOLDINGS_FORMS) -> list[FilingMeta]:
    recent = submissions.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accessions = recent.get("accessionNumber", [])
    filing_dates = recent.get("filingDate", [])
    report_dates = recent.get("reportDate", [])
    primaries = recent.get("primaryDocument", [""] * len(forms))
    accepted = recent.get("acceptanceDateTime", [""] * len(forms))
    out: list[FilingMeta] = []
    for i, form in enumerate(forms):
        if str(form) not in forms_wanted:
            continue
        report_date = report_dates[i] if i < len(report_dates) else ""
        if not report_date:
            continue
        out.append(
            FilingMeta(
                cik=str(submissions.get("cik", "")).zfill(10),
                accession=accessions[i],
                form=form,
                filing_date=filing_dates[i],
                report_date=report_date,
                primary_document=primaries[i] if i < len(primaries) else "",
                accepted_at=iso_utc(accepted[i] if i < len(accepted) else ""),
            )
        )
    out.sort(key=lambda m: (m.report_date, m.filing_date, 0 if m.form == "13F-HR" else 1), reverse=True)
    return out


def latest_13f(submissions: dict) -> FilingMeta | None:
    items = list_13f(submissions)
    return items[0] if items else None


_index_cache: dict[str, dict] = {}


def fetch_index(cik: str, accession: str) -> dict:
    key = f"{cik}:{accession}"
    cached = _index_cache.get(key)
    if cached is not None:
        return cached
    cik_stripped = str(int(cik))
    acc = accession.replace("-", "")
    raw = get(f"{ARCHIVE_BASE}/Archives/edgar/data/{cik_stripped}/{acc}/index.json")
    data = json.loads(raw.decode("utf-8"))
    _index_cache[key] = data
    return data


def quarter_groups(metas: list[FilingMeta], limit: int) -> list[list[FilingMeta]]:
    """Every 13F-HR and 13F-HR/A per report date, newest period first, up to limit periods."""
    groups: dict[str, list[FilingMeta]] = {}
    for meta in metas:
        groups.setdefault(meta.report_date, []).append(meta)
    return [groups[d] for d in sorted(groups, reverse=True)[:limit]]


def amendment_cover(cik: str, accession: str) -> dict:
    """Amendment cover page: {type: 'RESTATEMENT' | 'NEW HOLDINGS' | '', no, confidential_treatment_expired}."""
    doc = fetch_primary_doc(cik, accession) or ""
    tag = lambda n: (m.group(1) if (m := re.search(rf"<(?:\w+:)?{n}>\s*([^<]+?)\s*<", doc, re.I)) else "")
    no = tag("amendmentNo")
    conf = tag("confDeniedExpired").lower()
    return {"type": tag("amendmentType").upper(), "no": int(no) if no.isdigit() else None,
            "confidential_treatment_expired": True if conf in ("true", "y") else False if conf in ("false", "n") else None,
            "confidential_omitted": tag("isConfidentialOmitted").lower() in ("true", "y"),
            "entry_total": int(tag("tableEntryTotal")) if tag("tableEntryTotal").isdigit() else None,
            "value_total": float(tag("tableValueTotal")) if re.fullmatch(r"[0-9.]+", tag("tableValueTotal")) else None}


def amendment_type(cik: str, accession: str) -> str:
    """'RESTATEMENT', 'NEW HOLDINGS', or '' when the cover page does not say."""
    return amendment_cover(cik, accession)["type"]


def list_notices(submissions: dict) -> list[FilingMeta]:
    """13F-NT filings: the filer's holdings are reported by another manager."""
    return list_13f(submissions, NOTICE_FORMS)


NO_MANAGER = {"", "none", "n/a", "na", "not applicable", "-", "--"}


def names_manager(r: dict) -> bool:
    """An otherManager entry that names a manager: a CIK, a 13F file number, or a name that is not a placeholder
    (Morningstar Investment Services' 2026Q3 13F-NT lists one entry, name "NONE", no CIK or file number)."""
    return bool(r.get("cik") or (r.get("file_number") or "").strip()
                or (r.get("name") or "").strip().strip(".").lower() not in NO_MANAGER)


def notice_reporters(cik: str, accession: str) -> dict:
    """Other managers named on a 13F-NT cover page, plus its explanation."""
    doc = fetch_primary_doc(cik, accession) or ""
    reporters = []
    for block in re.findall(r"<(?:\w+:)?otherManager>(.*?)</(?:\w+:)?otherManager>", doc, re.S | re.I):
        c = re.search(r"<(?:\w+:)?cik>\s*(\d+)\s*<", block, re.I)
        n = re.search(r"<(?:\w+:)?name>\s*([^<]+?)\s*<", block, re.I)
        f = re.search(r"<(?:\w+:)?form13FFileNumber>\s*([^<]+?)\s*<", block, re.I)
        reporters.append({"cik": c.group(1).zfill(10) if c else None, "name": n.group(1) if n else "",
                          **({"file_number": f.group(1)} if f else {})})
    info = re.search(r"<(?:\w+:)?additionalInformation>\s*([^<]*?)\s*<", doc, re.I)
    return {"reporters": reporters, "note": info.group(1) if info else "", "file_numbers": True}


def fetch_primary_doc(cik: str, accession: str) -> str | None:
    cik_stripped = str(int(cik))
    acc = accession.replace("-", "")
    index = fetch_index(cik, accession)
    for item in index.get("directory", {}).get("item", []):
        name = item.get("name") or ""
        if name.lower() != "primary_doc.xml":
            continue
        url = f"{ARCHIVE_BASE}/Archives/edgar/data/{cik_stripped}/{acc}/{name}"
        try:
            return get(url).decode("utf-8", errors="replace")
        except HTTPError:
            return None
    return None


def table_value_total(primary_xml: str | None) -> float | None:
    if not primary_xml:
        return None
    start = primary_xml.lower().find("<tablevaluetotal>")
    end = primary_xml.lower().find("</tablevaluetotal>")
    if start == -1 or end == -1:
        return None
    raw = primary_xml[start + len("<tablevaluetotal>") : end].replace(",", "").strip()
    try:
        return float(raw)
    except ValueError:
        return None


def accepted_time(cik: str, accession: str) -> str:
    """The filing's acceptance time as its EDGAR index page shows it ("2025-08-25 13:55:29", Eastern); "" when the
    page can't be read. Only compared between filings of one filer on one day."""
    url = f"{ARCHIVE_BASE}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"
    try:
        page = get(url).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - the caller falls back to the filing date
        return ""
    m = re.search(r"Accepted</div>\s*<div class=\"info\">([^<]+)<", page)
    return m.group(1).strip() if m else ""


def document_types(cik: str, accession: str) -> dict[str, str]:
    """{file name: document type} from the filing's index page ("INFORMATION TABLE", "13F-HR"); {} when the page
    can't be read or gives no types."""
    url = f"{ARCHIVE_BASE}/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{accession}-index.htm"
    try:
        page = get(url).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - the file-name rule stands in, as before
        return {}
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S | re.I)]
        if len(cells) >= 4 and cells[2] and cells[3] and cells[3] != "&nbsp;":
            out[cells[2]] = cells[3].upper()
    return out


def fetch_info_table(cik: str, accession: str) -> str:
    cik_stripped = str(int(cik))
    acc = accession.replace("-", "")
    index = fetch_index(cik, accession)
    items = index.get("directory", {}).get("item", [])
    names = [item["name"] for item in items if item.get("name")]
    # The table is the document the filing calls INFORMATION TABLE, whatever its name (Knighthead 2026Q3:
    # knighthead_index.xml, which the name rule below skipped for "index"). Names decide only without types.
    types = document_types(cik, accession)
    if types:
        names = [n for n in names if n.lower().endswith(".xml") and types.get(n) == "INFORMATION TABLE"]
        for name in names:
            try:
                text = get(f"{ARCHIVE_BASE}/Archives/edgar/data/{cik_stripped}/{acc}/{name}").decode("utf-8", errors="replace")
            except HTTPError:
                continue
            if "infoTable" in text or "informationTable" in text:
                return text
        raise FileNotFoundError(f"No 13F information table in {cik} {accession}")

    preferred = []
    fallback = []
    for name in names:
        lower = name.lower()
        if not lower.endswith(".xml"):
            continue
        if "primary" in lower or "index" in lower:
            continue
        if "infotable" in lower or "13f" in lower or lower[0].isdigit():
            preferred.append(name)
        else:
            fallback.append(name)

    for name in preferred + fallback:
        url = f"{ARCHIVE_BASE}/Archives/edgar/data/{cik_stripped}/{acc}/{name}"
        try:
            text = get(url).decode("utf-8", errors="replace")
        except HTTPError:
            continue
        if "infoTable" in text or "informationTable" in text:
            return text
    raise FileNotFoundError(f"No 13F information table in {cik} {accession}")
