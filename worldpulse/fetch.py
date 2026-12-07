"""Fetchers. Each returns a list of plain dicts:

    url, title, summary, content, author, published_at (ISO 8601 UTC or None), extra (dict)

One generic RSS/Atom fetcher (with optional ?paged=N backfill) and one small
function per API. Fetchers never write to the database; ingest.py does that.

Only requests to sec.gov carry the contact address from .env (SEC requires a
declared contact). Every other request uses a generic User-Agent.
"""
from __future__ import annotations

import calendar
import html
import re
import time
from datetime import datetime, timedelta, timezone

import feedparser
import httpx
import logging

from .db import env

GENERIC_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
SUMMARY_CAP = 600
CONTENT_CAP = 4000

_client: httpx.Client | None = None
log = logging.getLogger(__name__)


def client() -> httpx.Client:
    global _client
    if _client is None:
        _client = httpx.Client(headers={"User-Agent": GENERIC_UA}, timeout=45, follow_redirects=True)
    return _client


def get(url: str, *, params=None, headers=None, tries: int = 3) -> httpx.Response:
    """GET with a short retry on network errors and 5xx/429."""
    last: Exception | None = None
    for attempt in range(tries):
        try:
            r = client().get(url, params=params, headers=headers)
            if r.status_code >= 500 or r.status_code == 429:
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            return r
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last


# ------------------------------------------------------------------ helpers --
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def strip_html(text: str | None, cap: int) -> str | None:
    if not text:
        return None
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = html.unescape(_TAG.sub(" ", text))
    text = _WS.sub(" ", text).strip()
    if not text:
        return None
    if len(text) > cap:
        text = text[: cap - 1].rsplit(" ", 1)[0] + "…"
    return text


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def item(url, title, *, summary=None, content=None, author=None, published=None, extra=None) -> dict:
    return {
        "url": url.strip(),
        "title": strip_html(title, 400) or "(untitled)",
        "summary": strip_html(summary, SUMMARY_CAP),
        "content": strip_html(content, CONTENT_CAP),
        "author": (author or None),
        "published_at": iso(published) if isinstance(published, datetime) else published,
        "extra": extra or {},
    }


def matches(it: dict, terms: list[str]) -> bool:
    text = f" {it['title']} {it.get('summary') or ''} ".lower()
    return any(t in text for t in terms)


# --------------------------------------------------------------------- RSS --
_LOOSE_FORMATS = ["%b %d, %Y %I:%M%p", "%b %d, %Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"]


def _entry_time(e) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        st = e.get(key)
        if st:
            return datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc)
    for key in ("published", "updated", "dc_date"):
        raw = (e.get(key) or "").strip()
        for fmt in _LOOSE_FORMATS:  # feeds with non-RFC dates, e.g. "Nov 12, 2026 4:13pm" (zone unstated: UTC assumed)
            try:
                return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _entry_to_item(e) -> dict | None:
    link = e.get("link") or e.get("id")
    if not link or not e.get("title"):
        return None
    content = None
    if e.get("content"):
        content = e.content[0].get("value")
    summary = e.get("summary") or content
    return item(link, e.title, summary=summary, content=content if content != summary else content,
                author=e.get("author"), published=_entry_time(e))


def rss(src: dict, since: datetime) -> list[dict]:
    """Generic RSS/Atom fetcher. With options.paged=N it follows ?paged=2..N
    until entries predate `since` (WordPress-style feeds). When the feed answers 403
    (some sites refuse cloud addresses), options.alt is tried in order: another feed URL
    for the same items, or "api:<name>" for a fetcher in API."""
    try:
        return _rss(src, since)
    except httpx.HTTPStatusError as e:
        alts = src["options"].get("alt") or []
        if e.response is None or e.response.status_code != 403 or not alts:
            raise
        first = e
    for alt in alts:
        try:
            if alt.startswith("api:"):
                return API[alt[4:]](src, since)
            return _rss({**src, "url": alt}, since)
        except httpx.HTTPStatusError as e:
            log.warning("source %s: alternative %s failed too: %s", src["key"], alt, e)
    raise first


def _rss(src: dict, since: datetime) -> list[dict]:
    max_pages = src["options"].get("paged", 1)
    out: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        params = {"paged": page} if page > 1 else None
        r = get(src["url"], params=params)
        if r.status_code != 200:
            if page == 1:
                r.raise_for_status()
            break  # ran past the last page
        feed = feedparser.parse(r.content)
        if page == 1 and not feed.entries and feed.bozo:
            raise ValueError(f"not a feed: {feed.get('bozo_exception')}")
        new = 0
        oldest: datetime | None = None
        for e in feed.entries:
            it = _entry_to_item(e)
            if it is None or it["url"] in out:
                continue
            ts = parse_iso(it["published_at"])
            if ts is not None:
                oldest = ts if oldest is None else min(oldest, ts)
                if ts < since:
                    continue
            out[it["url"]] = it
            new += 1
        if not feed.entries or (oldest is not None and oldest < since):
            break
        if page > 1 and new == 0:
            break  # server ignores ?paged and returns page 1 again
    items = list(out.values())
    if "filter" in src["options"]:
        items = [i for i in items if matches(i, src["options"]["filter"])]
    return items


# --------------------------------------------------------------------- APIs --
def _days(since: datetime, until: datetime | None = None):
    day = since.date()
    end = (until or datetime.now(timezone.utc)).date()
    while day <= end:
        yield day
        day += timedelta(days=1)


def gh_releases(src: dict, since: datetime) -> list[dict]:
    """A repository's releases, the same items with the same URLs as its releases.atom feed (used
    when the feed answers 403). From the GitHub API, else from ungh.cc, a public read-only mirror of
    it: a Claude Code cloud session may reach GitHub only for its own repository."""
    repo = src["options"]["repo"]
    r = get(f"https://api.github.com/repos/{repo}/releases", params={"per_page": 30},
            headers={"Accept": "application/vnd.github+json"})
    if r.status_code == 403:
        r = get(f"https://ungh.cc/repos/{repo}/releases")
        r.raise_for_status()
        rows = [{"html_url": f"https://github.com/{repo}/releases/tag/{d['tag']}", "name": d.get("name"),
                 "tag_name": d.get("tag"), "body": d.get("markdown"), "draft": d.get("draft"),
                 "published_at": d.get("publishedAt") or d.get("createdAt"), "author": {"login": d.get("author")}}
                for d in r.json().get("releases", []) if d.get("tag")]
    else:
        r.raise_for_status()
        rows = r.json()
    out = []
    for d in rows:
        if d.get("draft") or not d.get("html_url"):
            continue
        ts = parse_iso(d.get("published_at") or d.get("created_at"))
        if ts is not None and ts < since:
            continue
        out.append(item(d["html_url"], d.get("name") or d.get("tag_name") or "(untitled)", summary=d.get("body"),
                        author=(d.get("author") or {}).get("login"), published=ts))
    return out


def hf_papers(src: dict, since: datetime) -> list[dict]:
    out = []
    today = datetime.now(timezone.utc).date()
    for day in _days(since):
        r = get(src["url"], params={"date": day.isoformat()})
        if r.status_code in (400, 404) and day >= today - timedelta(days=1):
            continue  # today's (UTC) list may not exist yet
        r.raise_for_status()
        for d in r.json():
            p = d.get("paper", {})
            pid = p.get("id")
            if not pid:
                continue
            out.append(item(
                f"https://huggingface.co/papers/{pid}", d.get("title") or p.get("title"),
                summary=d.get("summary") or p.get("summary"),
                author=", ".join(a.get("name", "") for a in p.get("authors", [])[:3]) or None,
                published=parse_iso(p.get("submittedOnDailyAt")) or parse_iso(d.get("publishedAt")),
                extra={"arxiv_id": pid, "upvotes": p.get("upvotes"), "comments": d.get("numComments"),
                       "organization": (d.get("organization") or {}).get("fullname"),
                       "paper_published_at": d.get("publishedAt")},
            ))
    return out


def hn(src: dict, since: datetime) -> list[dict]:
    """Stories above min_points that look AI-related, plus any story above min_points_any."""
    from .sources import AI_TERMS
    opts = src["options"]
    out, page = [], 0
    while True:
        r = get(src["url"], params={
            "tags": "story", "hitsPerPage": 1000, "page": page,
            "numericFilters": f"created_at_i>{int(since.timestamp())},points>{opts['min_points']}",
        })
        r.raise_for_status()
        j = r.json()
        for h in j["hits"]:
            url = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
            it = item(url, h.get("title"), author=h.get("author"), published=parse_iso(h.get("created_at")),
                      extra={"points": h.get("points"), "comments": h.get("num_comments"),
                             "hn_id": h["objectID"],
                             "hn_url": f"https://news.ycombinator.com/item?id={h['objectID']}"})
            if (h.get("points") or 0) >= opts["min_points_any"] or matches(it, AI_TERMS):
                out.append(it)
        page += 1
        if page >= j.get("nbPages", 0):
            break
    return out


def medrxiv(src: dict, since: datetime) -> list[dict]:
    end = datetime.now(timezone.utc).date().isoformat()
    out, cursor = [], 0
    while True:
        r = get(f"{src['url']}/{since.date().isoformat()}/{end}/{cursor}", tries=5)
        r.raise_for_status()
        j = r.json()
        coll = j.get("collection", [])
        for p in coll:
            doi = p.get("doi")
            if not doi:
                continue
            out.append(item(
                f"https://www.medrxiv.org/content/{doi}v{p.get('version', '1')}", p.get("title"),
                summary=p.get("abstract"), author=(p.get("authors") or "").split(";")[0] or None,
                published=p.get("date") and f"{p['date']}T00:00:00Z",
                extra={"doi": doi, "category": p.get("category"), "version": p.get("version"),
                       "institution": p.get("author_corresponding_institution")},
            ))
        total = int(j["messages"][0].get("total", 0))
        cursor += len(coll)
        if not coll or cursor >= total:
            break
    # A paper revised inside the window appears once per version; keep the latest.
    latest: dict[str, dict] = {}
    for it in out:
        latest[it["extra"]["doi"]] = it
    return [i for i in latest.values() if matches(i, src["options"]["filter"])]


PUBMED_JOURNALS = [
    "N Engl J Med", "Lancet", "JAMA", "Nat Med", "BMJ", "Lancet Digit Health", "NEJM AI",
    "JAMA Netw Open", "Radiology", "Nature", "Science", "Cell", "JAMA Intern Med", "Ann Intern Med",
]


def pubmed(src: dict, since: datetime) -> list[dict]:
    terms = ("(artificial intelligence[tiab] OR machine learning[tiab] OR deep learning[tiab] "
             "OR large language model*[tiab] OR generative AI[tiab])")
    journals = " OR ".join(f'"{j}"[ta]' for j in PUBMED_JOURNALS)
    end = datetime.now(timezone.utc)
    r = get(src["url"] + "esearch.fcgi", params={
        "db": "pubmed", "term": f"{terms} AND ({journals})", "datetype": "edat",
        "mindate": since.strftime("%Y/%m/%d"), "maxdate": end.strftime("%Y/%m/%d"),
        "retmode": "json", "retmax": 500,
    })
    r.raise_for_status()
    ids = r.json()["esearchresult"]["idlist"]
    out = []
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        s = get(src["url"] + "esummary.fcgi", params={"db": "pubmed", "id": ",".join(chunk), "retmode": "json"})
        s.raise_for_status()
        res = s.json()["result"]
        for pmid in chunk:
            x = res.get(pmid)
            if not x:
                continue
            doi = next((a["value"] for a in x.get("articleids", []) if a.get("idtype") == "doi"), None)
            # The Entrez date is when the record appeared; sortpubdate can be a future print issue.
            hist = {h.get("pubstatus"): h.get("date") for h in x.get("history") or []}
            when = hist.get("entrez") or hist.get("pubmed") or x.get("sortpubdate") or ""
            published = f"{when[:10].replace('/', '-')}T{(when[11:16] or '00:00')}:00Z" if when else None
            authors = x.get("authors") or []
            out.append(item(
                f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/", x.get("title"),
                summary=f"{x.get('source')}. {', '.join(x.get('pubtype') or [])}",
                author=authors[0].get("name") if authors else None, published=published,
                extra={"pmid": pmid, "doi": doi, "journal": x.get("source"), "pubtype": x.get("pubtype")},
            ))
        time.sleep(0.4)  # NCBI asks for at most 3 requests a second without a key
    return out


AI_FEDREG_TERMS = ['"artificial intelligence"', '"machine learning"']


def fedreg(src: dict, since: datetime) -> list[dict]:
    out: dict[str, dict] = {}
    for term in AI_FEDREG_TERMS:
        page = 1
        while True:
            r = get(src["url"], params={
                "conditions[term]": term,
                "conditions[publication_date][gte]": since.date().isoformat(),
                "per_page": 100, "page": page, "order": "newest",
            })
            r.raise_for_status()
            j = r.json()
            for d in j.get("results", []):
                agencies = ", ".join(a.get("name") or a.get("raw_name", "") for a in d.get("agencies", []))
                out[d["html_url"]] = item(
                    d["html_url"], d.get("title"), summary=d.get("abstract"), author=agencies or None,
                    published=f"{d['publication_date']}T00:00:00Z",
                    extra={"document_number": d.get("document_number"), "type": d.get("type"),
                           "agencies": agencies},
                )
            if page >= j.get("total_pages", 1):
                break
            page += 1
    return list(out.values())


def sec_filings(src: dict, since: datetime) -> list[dict]:
    """S-1 / F-1 registrations (IPO filings) via EDGAR full-text search."""
    contact = env("SEC_CONTACT_EMAIL")
    if not contact:
        raise RuntimeError("SEC_CONTACT_EMAIL is not set in .env (SEC requires a declared contact)")
    headers = {"User-Agent": f"WorldPulse personal research {contact}"}
    forms = ",".join(src["options"]["forms"])
    out, start = [], 0
    while True:
        r = get("https://efts.sec.gov/LATEST/search-index", headers=headers, params={
            "forms": forms, "startdt": since.date().isoformat(),
            "enddt": datetime.now(timezone.utc).date().isoformat(), "from": start,
        })
        r.raise_for_status()
        hits = r.json()["hits"]
        rows = hits["hits"]
        for h in rows:
            s = h["_source"]
            adsh = s["adsh"]
            cik = int(s["ciks"][0])
            name = re.sub(r"\s*\(CIK \d+\)\s*$", "", s["display_names"][0]).strip()
            url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{adsh}-index.htm"
            out.append(item(
                url, f"{s['form']} - {name}",
                summary=f"{s['form']} registration statement filed by {name}"
                        f"{' (' + ', '.join(s['biz_locations']) + ')' if s.get('biz_locations') else ''}.",
                author=name, published=f"{s['file_date']}T00:00:00Z",
                extra={"form": s["form"], "cik": cik, "adsh": adsh, "sic": (s.get("sics") or [None])[0]},
            ))
        start += len(rows)
        if not rows or start >= hits["total"]["value"]:
            break
        time.sleep(0.2)
    # one row per filing (the search index returns one row per document)
    return list({i["url"]: i for i in out}.values())


API = {
    "hf_papers": hf_papers, "gh_releases": gh_releases, "hn": hn, "medrxiv": medrxiv, "pubmed": pubmed,
    "fedreg": fedreg, "sec_filings": sec_filings,
}


def fetch(src: dict, since: datetime) -> list[dict]:
    if src["method"] == "rss":
        return rss(src, since)
    kind, _, name = src["method"].partition(":")
    if kind != "api" or name not in API:
        raise ValueError(f"unknown fetch method {src['method']!r}")
    return API[name](src, since)
