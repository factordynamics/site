#!/usr/bin/env python3
"""Upload new or changed paid data to the Copy API's private R2 bucket.

- h/{slug}/{quarter}.(json|csv|v1.json) and h/{slug}/index.json: curated history (build.py)
- fb/{quarter}/{cik}.json: every filer's full book; for its latest quarter the copy with change
  columns from fq/{quarter}/{cik}.json (moves.py) is sent in place of the plain book
- s/{issuer}.json: per-issuer holder lists (stocks.py)
- bulk/{quarter}.csv.gz: one export per quarter of every filer's book (export.py)
- changes/{quarter}.json: every filer's moves per report period (moves.py)
- v/{cik}/{accession}.json: superseded 13F books, as that one filing reported them (build.py)
- hl/{issuer}.json: every 13F filer holding an issuer in its latest full book (moves.py hlf/)

Auth is the GitHub Actions OIDC token (audience copybook-api); no stored secret.
The API base is read from API_JSON (field `api`) at the start of each run, because the self-hosted
API's tunnel URL can change; COPYBOOK_API overrides it, and FALLBACK is used when neither answers.
A manifest of SHA-256 hashes (COPYBOOK_H_MANIFEST) records what the API's store already has, under
TARGET: a manifest written for another store is discarded, so everything is sent again once.
Each run sends only what changed, curated h/ first, then hl/, then fb/, then the rest, as tar
bundles (PUT /ingest/bundle) one at a time, at most 100 files or 20 MB each, never one request per
file. Bundles are gzipped (content-encoding: gzip, ~4x fewer bytes through gene's slow Funnel relay); an API
that answers 400 to gzip gets plain tars for the rest of the run.

gene serves members over the same link, so the backlog yields to them:
- Before each bundle, GET {api}/health is timed; over PROBE_MAX_S, wait 30 s and probe again, and a second
  slow probe stops the run cleanly (the next run continues).
- In EDGAR hours (weekdays 11:00-03:00 UTC, from Thu Nov 12 2026) only curated books of a fund whose index
  changed this run are sent (a new filing), at most FRESH_MAX files; everything else waits for the night. A failed bundle is retried once after 30 s; a second failure stops the run (non-zero exit),
as does a refused required key. UPLOAD_BUDGET_S stops cleanly; the next run continues.
"""

from __future__ import annotations

import gzip
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
WEB = Path(os.environ.get("COPYBOOK_WEB_DIR") or (ROOT / "web"))
HIST = WEB / "data" / "h"
API_JSON = "https://pub-c691ec38c5cd4db6acb8e6bfef337500.r2.dev/api.json"
FALLBACK = "https://gene.tail70ba3.ts.net/copybook"  # Tailscale Funnel: slow, but stable
TARGET = os.environ.get("COPYBOOK_UPLOAD_TARGET", "gene-2026-11-09")  # the store the manifest describes
UPLOAD_BUDGET_S = float(os.environ.get("COPYBOOK_UPLOAD_BUDGET_S") or 3600)
MANIFEST = Path(os.environ.get("COPYBOOK_H_MANIFEST") or (HIST.parent / ".h-manifest.json"))
BUILD = json.loads((HIST.parent / "build.json").read_text()) if (HIST.parent / "build.json").exists() else {}  # names R2 objects
# One-off dispatch (restamp_hl): re-send every hl/ key not stamped by this build, so the complete store's built_at
# (the oldest stamp, meta/builds.json) is this build's and not the oldest unchanged file's (Nov 11 23:27 on Nov 16).
RESTAMP_HL = os.environ.get("COPYBOOK_RESTAMP_HL") == "1"
HL_BUILD = HIST.parent / "hlf" / "BUILD"  # moves.py: the full run whose all-filer books built hlf/ (build.json)

KEY = re.compile(r"^h/[a-z0-9][a-z0-9-]*/(\d{4}Q[1-4](\.json|\.csv|\.v1\.json)|index\.json)$"
                 r"|^fb/\d{4}Q[1-4]/\d{10}\.json$|^s/[0-9A-Z]{6}\.json$|^bulk/\d{4}Q[1-4](\.part\d+)?\.csv\.gz$"
                 r"|^changes/\d{4}Q[1-4]\.json$|^v/\d{10}/\d{10}-\d{2}-\d{6}\.json$|^hl/[0-9A-Z]{6}\.json$|^hlc/[0-9A-Z]{9}\.json$"
                 r"|^hq/\d{4}Q[1-4]/([0-9A-Z]{6}|index)\.json$")
# Keys the Worker may not accept yet: a failure warns instead of failing the run,
# and the rest of that kind are skipped until the next run.
OPTIONAL = re.compile(r"/index\.json$|\.v1\.json$|^fb/|^s/|^bulk/|^changes/|^v/|^hl/|^hlc/|^hq/")
# Small writes, one bundle at a time: gene's disk is shared with other software, and on Nov 11 one 100-file bundle
# held the API for 60 s (the API allows up to 100 entries or 20 MB per bundle).
BUNDLE_ENTRIES = 20
BUNDLE_BYTES = 1_000_000  # plain tars only
BUNDLE_RAW_BYTES = 2_000_000  # uncompressed; about 0.5 MB gzipped on the wire
GZIP = [os.environ.get("COPYBOOK_UPLOAD_GZIP", "1") != "0"]  # cleared when the API refuses a gzipped bundle
# Sent first, in this order: new filings' h/ books (fresh_only), then the holder index (what /v1 ticker views and net
# read: on Nov 11 a reshape of every h/ book queued 26k files ahead of it), then the rest (bulk early: few, large files).
ORDER = ("hl/", "h/", "bulk/", "fb/", "hq/")
# hq/ objects stored gzip-compressed (~4x smaller): on only if R2's projected total with hq/ passes 7 GB (lead, Nov 22).
# Turning it on or off changes every hq/ key's bytes: bump moves.HQ_FORMAT with it so each quarter is re-sent once.
HQ_GZIP = False
PROBE_MAX_S = 1.0  # gene's /health?probe=1 (ms when idle) slower than this: members are waiting, so the backlog backs off
FRESH_MAX = 60  # files per run in EDGAR hours: a few new filings' h/ books, never the backlog
QUIET_LEAD_S = 90  # no bundle starts this close to a COPYBOOK_UPLOAD_QUIET window (one bundle takes 3-30 s)
QUIET_FROM = datetime(2026, 11, 12, 11, tzinfo=timezone.utc)
TOKEN_TTL = 240  # tokens last ~5 minutes; refresh well before
# Cloudflare rejects urllib's default User-Agent (error 1010), so name the client.
USER_AGENT = "Copybook-ingest/1.0 (+https://copybook.factordynamics.com)"


class Token:
    def __init__(self) -> None:
        self.value = ""
        self.at = 0.0
        self.lock = threading.Lock()

    def get(self) -> str:
        with self.lock:
            return self._get()

    def _get(self) -> str:
        if self.value and time.monotonic() - self.at < TOKEN_TTL:
            return self.value
        static = os.environ.get("COPYBOOK_INGEST_TOKEN")
        if static:  # local testing only
            self.value = static
        else:
            url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=copybook-api"
            req = Request(url, headers={"Authorization": "bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]})
            with urlopen(req, timeout=30) as resp:
                self.value = json.loads(resp.read())["value"]
        self.at = time.monotonic()
        return self.value


def quiet(now: datetime) -> datetime | None:
    """The end of the COPYBOOK_UPLOAD_QUIET window ("2026-11-11T13:55:00Z/2026-11-11T14:20:00Z", comma-separated)
    that `now` is in, else None. No uploads inside one, so gene's uplink is left to members (post A's first sign-ins)."""
    for w in filter(None, (os.environ.get("COPYBOOK_UPLOAD_QUIET") or "").split(",")):
        a, b = (datetime.fromisoformat(x.strip().replace("Z", "+00:00")) for x in w.split("/"))
        if a <= now < b:
            return b
    return None


def edgar_hours(now: datetime) -> bool:
    """Weekdays 11:00-03:00 UTC (EDGAR's 6am-10pm ET) from QUIET_FROM: members' hours on gene."""
    if now < QUIET_FROM or 3 <= now.hour < 11:
        return False
    return (now if now.hour >= 11 else now - timedelta(days=1)).weekday() < 5


def _links(root: Path) -> dict:
    try:
        return json.loads((root / "cusip_links.json").read_text()).get("links") or {}
    except (OSError, ValueError):
        return {}


def link_files(root: Path) -> dict[str, int]:
    """hl/ files of reissued CUSIPs' issuers (cusip_links.json): the new code's merged file 0, the old code's 1. They
    go before everything else, new first, so a cut-off upload never leaves gene with an old code's file shrunk to
    its leftover lines and no merged file (TEVA hl/881624 on Nov 11 12:05)."""
    out: dict[str, int] = {}
    for old, v in _links(root).items():
        out[f"hl/{v['new'][:6]}.json"] = 0
    for old, v in _links(root).items():
        out.setdefault(f"hl/{old[:6]}.json", 1)
    return out


def link_news(root: Path) -> dict[str, set[str]]:
    """Old code's hl/ file -> the new codes' hl/ files that must reach gene first."""
    out: dict[str, set[str]] = {}
    for old, v in _links(root).items():
        if old[:6] != v["new"][:6]:
            out.setdefault(f"hl/{old[:6]}.json", set()).add(f"hl/{v['new'][:6]}.json")
    return out


def fresh_only(todo: list) -> list:
    """The curated h/ files of funds whose h/{slug}/index.json changed (a new filing), capped."""
    slugs = {k.split("/")[1] for k, _, _ in todo if k.startswith("h/") and k.endswith("/index.json")}
    return [t for t in todo if t[0].startswith("h/") and t[0].split("/")[1] in slugs][:FRESH_MAX]


def probe() -> float:
    t = time.monotonic()
    try:
        with urlopen(Request(f"{API}/health?probe=1", headers={"User-Agent": USER_AGENT}), timeout=10) as resp:
            resp.read()
    except Exception:  # noqa: BLE001 - a failed probe counts as slow
        return 99.0
    return time.monotonic() - t


def api_base() -> str:
    if os.environ.get("COPYBOOK_API"):
        return os.environ["COPYBOOK_API"].rstrip("/")
    try:
        req = Request(f"{API_JSON}?t={int(time.time())}", headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())["api"].rstrip("/")
    except Exception as e:  # noqa: BLE001
        print(f"::warning::{API_JSON} unreadable ({e}); using {FALLBACK}", flush=True)
        return FALLBACK


def main() -> int:
    global API
    API = api_base()
    manifest = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else {}
    if manifest.get("_target") != TARGET:  # written for another store: it has none of this yet
        manifest = {"_target": TARGET}
    # This step runs only after gate.py passed, so a full run that built hlf/ here vouches for it: meta/builds.json then
    # carries that run's data_built_at for hl/ (stores.hl.data_built_at; built_at stays the API's oldest-stamp watermark).
    if (hb := hl_build()).get("build_id") and hb["build_id"] == BUILD.get("build_id"):
        manifest["_hl_gated"] = hb
    token = Token()
    started = time.monotonic()
    root = HIST.parent
    sources: dict[str, Path] = {}
    for pattern in ("h/*/*.json", "h/*/*.csv", "v/*/*.json", "changes/*.json", "fb/*/*.json", "s/*.json",
                    "bulk/*.csv.gz"):
        for p in sorted(root.glob(pattern)):
            sources[p.relative_to(root).as_posix()] = p
    # Change rows (fq/, moves.py) replace the plain book for the same quarter. Curated runs restore fb/ read-only
    # and usually skip moves.py: their plain books would overwrite the change books a full run sent, so only full
    # runs send plain fb/ books.
    if os.environ.get("SCOPE", "full") != "full":
        sources = {k: v for k, v in sources.items() if not k.startswith("fb/")}
    for p in sorted(root.glob("fq/*/*.json")):
        sources["fb/" + p.relative_to(root / "fq").as_posix()] = p
    refused = 0
    for p in sorted(root.glob("hlf/*.json")):  # every holder per issuer; Pages keeps counts and the top rows
        # A holder index without value_delta can't reproduce its net (gene 15:51-16:39 Nov 11: AAPL, MSFT, JPM...
        # fell back to implied trades): never sent.
        if "value_delta" not in ((json.loads(p.read_text()) or {}).get("columns") or []):
            refused += 1
            continue
        sources["hl/" + p.name] = p
    if refused:
        print(f"::warning::upload: {refused} hl/ files without a value_delta column refused", flush=True)
    # Schema 6 preview: every holder per CUSIP (moves.py hlcf/) as hlc/{cusip9}.json. Not in the gated hl store yet
    # (store_of), so a refused hlc/ key never holds back meta/builds.json for hl/.
    for p in sorted(root.glob("hlcf/*.json")):
        sources["hlc/" + p.name] = p
    # Past quarters by ticker (moves.py hq/): complete quarters only (SEC's data set and its late window both out), each
    # sent once per index sig (format and schema); a quarter already in R2 with that sig is not re-sent (R2 writes).
    for d in sorted(root.glob("hq/*Q?")):
        idx = json.loads((d / "index.json").read_text()) if (d / "index.json").exists() else {}
        if idx.get("complete") and (manifest.get("_hq") or {}).get(d.name, {}).get("sig") != idx.get("sig"):
            for p in sorted(d.glob("*.json")):
                sources[f"hq/{d.name}/{p.name}"] = p
    files = list(sources.values())
    todo, digests = [], {}
    stamps = manifest.setdefault("_at", {})  # key -> x-copybook-built-at it was uploaded with (meta/builds.json)
    # Only the stores /v1 gates are re-stamped: hl/ and the newest quarter's changes and filer views.
    newest_q = max((st[1] for k in sources if (st := store_of(k)) and st[0] == "changes"), default=None)
    gated = lambda key: (st := store_of(key)) is not None and (st[0] == "hl" or st[1] == newest_q)
    for key, path in sorted(sources.items()):
        if KEY.match(key):
            digest = digests[key] = hashlib.sha256(path.read_bytes()).hexdigest()
            # A gated key with no recorded stamp is re-sent (last in order) so its store can be vouched for.
            if manifest.get(key) != digest or (gated(key) and key not in stamps) \
                    or (RESTAMP_HL and key.startswith("hl/") and stamps.get(key) != BUILD.get("data_built_at")):
                todo.append((key, path, digest))
    pair = link_files(root)
    first = {k for k, _, _ in fresh_only(todo)}
    # Each curated fund's latest quarter (h/{slug}/{q}.json, .v1.json, .csv) right after the holder index: /history/
    # reads it from R2 and must agree with the fund page on Pages (Mizuho Securities 2026Q3 read GOOG +$135.9M there).
    newest: dict[str, str] = {}
    for key, _, _ in todo:
        if (m := re.match(r"^h/([^/]+)/(\d{4}Q[1-4])\.", key)):
            newest[m[1]] = max(newest.get(m[1], ""), m[2])
    latest = lambda key: bool(m := re.match(r"^h/([^/]+)/(\d{4}Q[1-4])\.", key)) and newest.get(m[1]) == m[2]
    restamp = {k for k, _, d in todo if manifest.get(k) == d}  # unchanged, only missing a stamp
    rank = lambda key: 1000 if key in restamp else -4 if key in first else pair[key] - 2 if key in pair \
        else 0.5 if latest(key) else next((i for i, p in enumerate(ORDER) if key.startswith(p)), len(ORDER))
    todo.sort(key=lambda t: (rank(t[0]), t[0]))
    if edgar_hours(datetime.now(timezone.utc)) and os.environ.get("COPYBOOK_UPLOAD_ANYTIME") != "1":
        held = len(todo)
        todo = fresh_only(todo)  # h/ books of new filings only: no hl/, so no reissue pair can be split
        print(f"upload: EDGAR hours; sending {len(todo)} files of new filings, {held - len(todo)} wait for 03:00 UTC",
              flush=True)
    print(f"upload: {len(todo)} new or changed of {len(files)} files to {API}, one bundle at a time of up to "
          f"{BUNDLE_ENTRIES} files / {(BUNDLE_RAW_BYTES if GZIP[0] else BUNDLE_BYTES) / 1e6:.0f} MB"
          f"{' before gzip' if GZIP[0] else ''}", flush=True)
    sent = 0
    pending = {k for k, _, _ in todo}
    pair_new = link_news(root)
    try:
        for batch in bundles(todo):
            now = datetime.now(timezone.utc)
            until = quiet(now) or quiet(now + timedelta(seconds=QUIET_LEAD_S))  # a bundle sent just before lands first
            if until and os.environ.get("SCOPE", "full") != "full":  # a curated publish never waits
                print(f"upload: quiet window (COPYBOOK_UPLOAD_QUIET); {len(todo) - sent} files wait for the next run", flush=True)
                break
            if until:  # a full run holds its upload until the window ends; the hold doesn't count against the budget
                wait = (until - now).total_seconds()
                print(f"upload: quiet window (COPYBOOK_UPLOAD_QUIET); holding {len(todo) - sent} files until "
                      f"{until:%H:%M:%S} UTC ({wait:.0f} s)", flush=True)
                time.sleep(wait)
                started += wait
            if time.monotonic() - started > UPLOAD_BUDGET_S:
                print(f"::warning::upload budget reached; {len(todo) - sent} files wait for the next run", flush=True)
                break
            slow = probe()
            if slow > PROBE_MAX_S:
                time.sleep(30)
                slow = probe()
                if slow > PROBE_MAX_S:
                    print(f"::warning::gene's /health took {slow:.1f} s (limit {PROBE_MAX_S:.0f} s); backing off, "
                          f"{len(todo) - sent} files wait for the next run", flush=True)
                    break
            # Never shrink an old code's holder file before its merged new-code file is on gene (TEVA, Nov 11 12:05).
            ahead = {k for k, _, _ in batch}
            early = [t for t in batch if pair.get(t[0]) == 1 and any(
                n in pending and n not in ahead for n in pair_new.get(t[0], ()))]
            if early:
                print(f"::warning::upload: {len(early)} old-code hl/ files wait for their merged new-code file", flush=True)
                batch = [t for t in batch if t not in early]
                if not batch:
                    continue
            written, refused = put_bundle(batch, token)
            pending -= written
            for key, _, digest in batch:
                if key in written:
                    manifest[key] = digest
                    stamps[key] = BUILD.get("data_built_at") or ""
            sent += len(written)
            required = [k for k in refused if not OPTIONAL.search(k)]
            if required:
                raise RuntimeError(f"bundle refused {len(required)} required keys, e.g. {required[:3]}")
            if refused:
                print(f"::warning::bundle refused {len(refused)} optional keys, e.g. {refused[:3]}", flush=True)
            MANIFEST.write_text(json.dumps(manifest, separators=(",", ":")))
            print(f"upload: {sent}/{len(todo)} in R2", flush=True)
    finally:
        MANIFEST.write_text(json.dumps(manifest, separators=(",", ":")))
    print(f"upload: {sent} new or changed files in R2")
    publish_builds(sources, digests, manifest, token)
    return 0


def hl_build() -> dict:
    return json.loads(HL_BUILD.read_text()) if HL_BUILD.exists() else {}


def store_of(key: str) -> tuple[str, str | None] | None:
    """The /v1 store a key belongs to (meta/builds.json): hl, changes/{q}, or a filer view (h/ or fb/) of {q}."""
    if key.startswith("hl/"):
        return "hl", None
    if (m := re.match(r"^hq/(\d{4}Q[1-4])/", key)):
        return "hq", m[1]
    if (m := re.match(r"^changes/(\d{4}Q[1-4])\.json$", key)):
        return "changes", m[1]
    if (m := re.match(r"^(?:h/[^/]+/|fb/)(\d{4}Q[1-4])[./]", key)):
        return "filer_view", m[1]
    return None


def publish_builds(sources: dict, digests: dict, manifest: dict, token) -> None:
    """meta/builds.json, uploaded last (payments, Nov 11): a store is listed only when every one of its keys is in R2
    as built here (digest) with a stamp this uploader recorded; its built_at is the oldest of those stamps, so the API
    serves every current object and answers 409 for any older one (Belvedere's r2-20261111T095247Z fb/ book). A
    quarter is listed when its changes and filer views are both complete. Nothing complete: nothing is sent."""
    stamps = manifest.get("_at") or {}
    keys: dict[tuple, list] = {}
    for key in sources:
        if KEY.match(key) and (st := store_of(key)):
            keys.setdefault(st, []).append(key)
    ok = {st: min(stamps[k] for k in ks) for st, ks in keys.items()
          if all(manifest.get(k) == digests.get(k) and stamps.get(k) for k in ks)}
    incomplete = sorted(f"{a}{'/' + q if q else ''}" for (a, q) in keys if (a, q) not in ok)
    newest_q = max((q for (a, q) in keys if a == "changes"), default=None)
    quarters = [q for q in [newest_q] if q and ("changes", q) in ok and ("filer_view", q) in ok]
    stores = {}
    if ("hl", None) in ok:
        stores["hl"] = {"build_id": BUILD.get("build_id"), "built_at": ok[("hl", None)]}
        gated = manifest.get("_hl_gated") or {}
        if gated.get("data_built_at") and gated.get("build_id") == hl_build().get("build_id"):
            stores["hl"] |= {"data_built_at": gated["data_built_at"], "data_build_id": gated["build_id"]}
    # hq/: a past quarter is listed once every one of its keys is in R2 as built here; then it stays listed (its keys
    # aren't sent again until its sig changes), in curated runs too, which build no hq/.
    hq = manifest.setdefault("_hq", {})
    for (a, q), at in ok.items():
        if a == "hq":
            idx = json.loads((HIST.parent / "hq" / q / "index.json").read_text())
            hq[q] = {"sig": idx["sig"], "built_at": at, "issuers": idx["issuers"]}
    if hq:
        # sig: the quarter's index.json sig whose every key is in R2 as built here (its books, Nov 30): readers gate on
        # it, since built_at is the oldest key's stamp and a partial resend (Dec 1: 5,271 of 12,863 2026Q1 keys) keeps it
        stores["hq"] = {"quarters": {q: {"built_at": v["built_at"], "issuers": v["issuers"], "sig": v["sig"]}
                                     for q, v in sorted(hq.items())}}
    for name in ("changes", "filer_view"):
        if quarters:
            stores[name] = {"build_id": BUILD.get("build_id"), "built_at": min(ok[(name, q)] for q in quarters)}
    # Curated runs have no changes/ or fq/ (full runs write them) and send no plain fb/ books, so they can't vouch for
    # those stores themselves; without this every curated run re-sent meta/builds.json with quarters [] within ~20 min
    # of a full run vouching 2026Q3 (Nov 18). They keep the last full run's vouched quarters and stores, as long as
    # every key of those stores this run does hold (new filings' h/ books) is in R2 as built here.
    prior = manifest.get("_vouched") or {}
    if os.environ.get("SCOPE", "full") == "full":
        if quarters:
            manifest["_vouched"] = {"quarters": quarters, "stores": {n: stores[n] for n in ("changes", "filer_view")}}
    elif not quarters and prior.get("quarters") and all(
            (n, q) in ok or (n, q) not in keys for n in ("changes", "filer_view") for q in prior["quarters"]):
        quarters = list(prior["quarters"])
        stores |= prior.get("stores") or {}
    print(f"upload: builds complete for {sorted(stores)} quarters {quarters}; incomplete {incomplete[:8]}", flush=True)
    MANIFEST.write_text(json.dumps(manifest, separators=(",", ":")))
    if not stores or not BUILD.get("build_id"):
        return
    body = json.dumps({"quarters": quarters, "stores": stores}, separators=(",", ":")).encode()
    req = Request(f"{API}/ingest/meta/builds.json", data=body, method="PUT",
                  headers={"Authorization": "Bearer " + token.get(), "Content-Type": "application/json",
                           "User-Agent": USER_AGENT, "x-copybook-build-id": BUILD.get("build_id") or "",
                           "x-copybook-built-at": BUILD.get("data_built_at") or ""})
    try:
        with urlopen(req, timeout=60):
            print(f"upload: meta/builds.json {body.decode()}", flush=True)
        # The same body on Pages (public /data-quality/; /v1/meta/builds needs a key), only once R2 has it.
        (HIST.parent / "meta").mkdir(exist_ok=True)
        (HIST.parent / "meta" / "builds.json").write_bytes(body + b"\n")
    except (HTTPError, URLError) as e:  # optional until every store is complete: the API then checks within a response
        print(f"::warning::upload: meta/builds.json not sent: {e}", flush=True)


def bundles(todo: list[tuple[str, Path, str]]):
    """Groups of up to BUNDLE_ENTRIES files and BUNDLE_BYTES (one larger file goes alone)."""
    batch, size = [], 0
    for item in todo:
        n = item[1].stat().st_size + 1024
        cap = BUNDLE_RAW_BYTES if GZIP[0] else BUNDLE_BYTES
        if batch and (len(batch) >= BUNDLE_ENTRIES or size + n > cap):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += n
    if batch:
        yield batch


def put_bundle(batch: list[tuple[str, Path, str]], token: Token) -> tuple[set[str], list[str]]:
    """One PUT /ingest/bundle: an uncompressed tar whose entry names are the R2 keys."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for key, path, _ in batch:
            body = path.read_bytes()
            if HQ_GZIP and key.startswith("hq/"):  # stored gzipped (R2 free tier, lead Nov 22); the reader gunzips
                body = gzip.compress(body, 9, mtime=0)
            info = tarfile.TarInfo(key)
            info.size, info.mtime = len(body), 0
            tar.addfile(info, io.BytesIO(body))
    raw = buf.getvalue()
    last, failures = "", 0
    for attempt in range(4):
        zipped = GZIP[0]
        body = gzip.compress(raw, 6) if zipped else raw
        headers = {"Authorization": "Bearer " + token.get(), "Content-Type": "application/x-tar", "User-Agent": USER_AGENT,
                   "x-copybook-build-id": BUILD.get("build_id") or "", "x-copybook-built-at": BUILD.get("data_built_at") or ""}
        if zipped:
            headers["Content-Encoding"] = "gzip"
        req = Request(f"{API}/ingest/bundle", data=body, method="PUT", headers=headers)
        try:
            with urlopen(req, timeout=300) as resp:
                out = json.loads(resp.read())
                refused = list(out.get("refused") or [])
                return {k for k, _, _ in batch} - set(refused), refused
        except HTTPError as e:
            last = f"HTTP {e.code}: {e.read()[:200].decode('utf-8', 'replace')}"
            if e.code == 401 and attempt == 0:
                token.value = ""  # a stale token: refresh once, not counted as the retry
                continue
            if e.code == 400 and zipped:  # an API without gzip support: plain tars from now on, not counted
                print(f"::warning::API refused a gzipped bundle ({last}); sending plain tars", flush=True)
                GZIP[0] = False
                continue
            if e.code < 500 and e.code != 429:
                break
        except (URLError, TimeoutError, OSError) as e:
            last = str(e)
        failures += 1
        if failures > 1:
            break
        time.sleep(30)  # one retry after 30 s, then the run stops
    raise RuntimeError(f"bundle of {len(batch)} files ({len(raw) / 1e6:.1f} MB) failed: {last}")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"::error::{exc}", file=sys.stderr)
        raise SystemExit(1)
