"""Refresh Scholar citation counts (Google Scholar + Semantic Scholar + CiteBeat) and render README.

No API key or third-party dependency required (optional S2_API_KEY env var supported).
A blocked/partial response never replaces the last successful snapshot.
Fusion pipeline:
  1. Google Scholar source: freshest valid snapshot across live Scholar,
     CiteBeat (`research/citebeat.json`), and cached `research/scholar.json`.
  2. Semantic Scholar source: single batch POST `/graph/v1/paper/batch` by exact
     curated `s2_id` (avoids author-disambiguation splits), with backoff on HTTP 429.
  3. Combined ("GS + S2") output: per-paper `max(gs, s2)` written to
     `research/scholar.json`, `research/citations.json` (consumed live by personal
     homepage), and `README.md`.
"""

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
START, END = "<!-- RESEARCH:START -->", "<!-- RESEARCH:END -->"
VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())
S2_BATCH_URL = "https://api.semanticscholar.org/graph/v1/paper/batch?fields=paperId,title,citationCount,url"


class Node:
    def __init__(self, tag="", attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def text(self):
        return "".join(child if isinstance(child, str) else child.text() for child in self.children)

    def find(self, *, tag=None, cls=None, ident=None):
        found = []
        for child in self.children:
            if isinstance(child, Node):
                if ((tag is None or child.tag == tag)
                    and (cls is None or cls in child.attrs.get("class", "").split())
                    and (ident is None or child.attrs.get("id") == ident)):
                    found.append(child)
                found.extend(child.find(tag=tag, cls=cls, ident=ident))
        return found


class Document(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def number(text):
    compact = text.strip().replace(",", "")
    if not re.fullmatch(r"\d+", compact):
        raise ValueError(f"Invalid citation count: {text!r}")
    return int(compact)


def norm_title(text):
    cleaned = re.sub(r",\s*\d{4}[a-z]?\s*$", "", str(text or "").strip(), flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", "", cleaned.lower())


def compute_h_index(counts):
    ordered = sorted((max(0, int(c)) for c in counts), reverse=True)
    h = 0
    for idx, val in enumerate(ordered, start=1):
        if val >= idx:
            h = idx
        else:
            break
    return h


def compute_i10_index(counts):
    return sum(1 for c in counts if int(c) >= 10)


def parse_scholar(source, catalog):
    root = Document(source).root
    names = root.find(ident="gsc_prf_in")
    if len(names) != 1 or names[0].text().strip() != catalog["scholar_name"]:
        raise ValueError("Scholar profile identity missing or unexpected (possibly blocked)")
    tables = root.find(ident="gsc_rsb_st")
    if len(tables) != 1:
        raise ValueError("Scholar summary missing")
    totals = [number(n.text()) for n in tables[0].find(cls="gsc_rsb_std")]
    if len(totals) != 6:
        raise ValueError("Scholar summary is incomplete")
    papers = {}
    for row in root.find(tag="tr", cls="gsc_a_tr"):
        titles, counts = row.find(tag="a", cls="gsc_a_at"), row.find(tag="td", cls="gsc_a_c")
        if len(titles) != 1 or len(counts) != 1:
            raise ValueError("Scholar publication row is incomplete")
        identity = parse_qs(urlparse(titles[0].attrs["href"]).query)["citation_for_view"][0]
        user, paper_id = identity.split(":", 1)
        if user != catalog["scholar_user"] or paper_id in papers:
            raise ValueError("Unexpected or duplicate Scholar publication identity")
        anchors = counts[0].find(tag="a", cls="gsc_a_ac")
        if len(anchors) != 1:
            raise ValueError("Scholar citation field missing")
        raw_count = anchors[0].text().strip()
        count = number(raw_count) if raw_count else 0
        cited_by = urljoin("https://scholar.google.com", anchors[0].attrs.get("href", ""))
        if not raw_count:
            cited_by = "https://scholar.google.com" + titles[0].attrs["href"]
        if urlparse(cited_by).hostname != "scholar.google.com":
            raise ValueError("Unexpected Scholar citation URL")
        papers[paper_id] = {
            "title": titles[0].text().strip(),
            "citations": count,
            "gs_citations": count,
            "cited_by_url": cited_by,
        }
    required = {paper["id"] for paper in catalog["publications"] if not paper.get("scholar_unlisted")}
    if not required.issubset(papers):
        raise ValueError("Scholar returned a partial list; retaining the previous snapshot")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "source": "Google Scholar",
        "scholar_user": catalog["scholar_user"],
        "updated_utc": now_iso[:10],
        "fetched_at": now_iso,
        "citations": totals[0],
        "gs_citations": totals[0],
        "h_index": totals[2],
        "i10_index": totals[4],
        "papers": papers,
    }


def _nonneg_int(val, field):
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"Invalid CiteBeat integer for {field}: {val!r}")
    return val


def _unlisted_default(pub, catalog):
    profile_url = "https://scholar.google.com/citations?" + urlencode(
        {"user": catalog["scholar_user"], "hl": "en"}
    )
    first_link = next(iter((pub.get("links") or {}).values()), "")
    return {
        "title": pub["title"],
        "citations": 0,
        "gs_citations": 0,
        "cited_by_url": first_link if str(first_link).startswith("https://") else profile_url,
    }


def parse_citebeat(payload, catalog, fallback_snapshot=None):
    """Parse a CiteBeat `citation.snapshot/1` JSON object into the internal snapshot format."""
    if not isinstance(payload, dict) or payload.get("schema") != "citation.snapshot":
        raise ValueError("Invalid CiteBeat schema")
    if payload.get("schemaVersion") != 1:
        raise ValueError(f"Unsupported CiteBeat schemaVersion: {payload.get('schemaVersion')!r}")

    source = payload.get("source") or {}
    provider = str(source.get("provider") or "scholar")
    author_id = str(source.get("authorId") or "")
    if provider == "scholar" and author_id and author_id != catalog["scholar_user"]:
        raise ValueError(f"CiteBeat authorId {author_id!r} does not match catalog {catalog['scholar_user']!r}")

    metrics = payload.get("metrics") or {}
    citations = _nonneg_int(metrics.get("citations"), "metrics.citations")
    prev_h = (fallback_snapshot or {}).get("h_index", 0)
    prev_i10 = (fallback_snapshot or {}).get("i10_index", 0)
    h_index = _nonneg_int(metrics["hIndex"], "metrics.hIndex") if metrics.get("hIndex") is not None else prev_h
    i10_index = _nonneg_int(metrics["i10Index"], "metrics.i10Index") if metrics.get("i10Index") is not None else prev_i10

    raw_papers = payload.get("papers")
    if not isinstance(raw_papers, list) or not raw_papers:
        raise ValueError("CiteBeat snapshot contains no papers")

    by_id = {}
    by_title = {}
    for entry in raw_papers:
        if not isinstance(entry, dict):
            continue
        raw_id = str(entry.get("id") or "")
        short_id = raw_id.split(":", 1)[1] if ":" in raw_id else raw_id
        if short_id:
            by_id[short_id] = entry
        tnorm = norm_title(entry.get("title", ""))
        if tnorm:
            by_title[tnorm] = entry

    prev_papers = (fallback_snapshot or {}).get("papers") or {}
    merged_papers = {}
    matched = 0
    for pub in catalog["publications"]:
        pid = pub["id"]
        entry = by_id.get(pid)
        if entry is None:
            pub_norm = norm_title(pub["title"])
            entry = by_title.get(pub_norm)
            if entry is None:
                short_prefix = norm_title(pub["title"].split(":", 1)[0])
                if len(short_prefix) >= 6:
                    for k, candidate in by_title.items():
                        if k.startswith(short_prefix) or pub_norm.startswith(k):
                            entry = candidate
                            break
        prev_entry = prev_papers.get(pid) or {}
        if entry is not None:
            matched += 1
            count = _nonneg_int(entry.get("citations", 0), f"papers[{pid}].citations")
            raw_url = str(entry.get("url") or "")
            prev_url = str(prev_entry.get("cited_by_url") or "")
            if prev_url.startswith("https://scholar.google.com/scholar?") and count > 0:
                cited_by_url = prev_url
            elif raw_url.startswith("https://"):
                cited_by_url = raw_url
            else:
                cited_by_url = prev_url or (
                    f"https://scholar.google.com/citations?view_op=view_citation&hl=en"
                    f"&user={catalog['scholar_user']}&citation_for_view={catalog['scholar_user']}:{pid}"
                )
            delta_val = entry.get("delta")
            rec = {
                "title": str(entry.get("title") or pub["title"]).strip(),
                "citations": count,
                "gs_citations": count,
                "cited_by_url": cited_by_url,
            }
            if isinstance(delta_val, int) and not isinstance(delta_val, bool) and delta_val > 0:
                rec["delta"] = delta_val
            merged_papers[pid] = rec
        elif prev_entry:
            merged_papers[pid] = dict(prev_entry)
        elif pub.get("scholar_unlisted"):
            merged_papers[pid] = _unlisted_default(pub, catalog)
        else:
            raise ValueError(f"CiteBeat snapshot missing required paper {pid}")

    if matched == 0:
        raise ValueError("CiteBeat snapshot matched zero catalog papers")

    fetched_at = str(source.get("fetchedAt") or payload.get("generatedAt") or "")
    if len(fetched_at) < 10 or not re.match(r"^\d{4}-\d{2}-\d{2}", fetched_at):
        raise ValueError(f"Invalid CiteBeat timestamp: {fetched_at!r}")

    period = payload.get("period") or {}
    period_delta = period.get("citationDelta")
    provider_label = {
        "scholar": "CiteBeat · Google Scholar",
        "combined": "CiteBeat · GS + S2",
        "semanticscholar": "CiteBeat · Semantic Scholar",
    }.get(provider, f"CiteBeat · {provider}")

    result = {
        "source": provider_label,
        "scholar_user": catalog["scholar_user"],
        "updated_utc": fetched_at[:10],
        "fetched_at": fetched_at,
        "citations": citations,
        "gs_citations": citations,
        "h_index": h_index,
        "i10_index": i10_index,
        "papers": merged_papers,
    }
    if isinstance(period_delta, int) and not isinstance(period_delta, bool) and period_delta > 0:
        result["citation_delta"] = period_delta
    return result


def parse_s2_batch_response(items, id_pairs):
    """Map Semantic Scholar `/paper/batch` list response onto catalog paper IDs."""
    if not isinstance(items, list) or len(items) != len(id_pairs):
        raise ValueError("Unexpected Semantic Scholar batch response shape")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    papers = {}
    for (pid, _s2_id), item in zip(id_pairs, items):
        if not isinstance(item, dict):
            continue
        raw_count = item.get("citationCount")
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or raw_count < 0:
            continue
        url = str(item.get("url") or "")
        papers[pid] = {
            "s2_paper_id": str(item.get("paperId") or ""),
            "s2_citations": raw_count,
            "s2_url": url if url.startswith("https://") else "",
        }
    if not papers:
        raise ValueError("Semantic Scholar batch returned zero valid papers")
    return {
        "updated_utc": now_iso[:10],
        "fetched_at": now_iso,
        "total": sum(p["s2_citations"] for p in papers.values()),
        "papers": papers,
    }


def fetch_semantic_scholar_batch(catalog, api_key=None, max_attempts=3):
    """Fetch Semantic Scholar citation counts for all catalog papers with `s2_id` in one batch POST."""
    id_pairs = [(p["id"], p["s2_id"]) for p in catalog["publications"] if p.get("s2_id")]
    if not id_pairs:
        return None
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "MichaelCao0-ResearchSync/1.0",
    }
    key = api_key or os.environ.get("S2_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    payload = json.dumps({"ids": [s2_id for _, s2_id in id_pairs]}).encode("utf-8")

    last_err = None
    for attempt in range(max_attempts):
        try:
            req = Request(S2_BATCH_URL, data=payload, headers=headers, method="POST")
            with urlopen(req, timeout=25) as response:
                items = json.loads(response.read().decode("utf-8"))
            return parse_s2_batch_response(items, id_pairs)
        except HTTPError as err:
            last_err = err
            if err.code in (429, 500, 502, 503, 504) and attempt + 1 < max_attempts:
                time.sleep(2.0 * (attempt + 1))
                continue
            raise
        except URLError as err:
            last_err = err
            if attempt + 1 < max_attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    if last_err is not None:
        raise last_err
    return None


def fuse_snapshots(gs_snapshot, s2_data, catalog, existing_snapshot=None):
    """Combine Google Scholar (live/CiteBeat/cache) + Semantic Scholar into one unified snapshot.

    Uses per-paper `max(gs_citations, s2_citations)` while preserving each source's raw count.
    """
    prev_papers = (existing_snapshot or {}).get("papers") or {}
    s2_papers = (s2_data or {}).get("papers") or {}

    fused_papers = {}
    has_any_s2 = False
    for pub in catalog["publications"]:
        pid = pub["id"]
        gs_rec = (gs_snapshot.get("papers") or {}).get(pid) or prev_papers.get(pid)
        if not gs_rec:
            if pub.get("scholar_unlisted"):
                gs_rec = _unlisted_default(pub, catalog)
            else:
                raise ValueError(f"Missing paper {pid} during GS+S2 fusion")

        gs_cites = int(gs_rec.get("gs_citations", gs_rec.get("citations", 0)))
        prev_rec = prev_papers.get(pid) or {}

        s2_entry = s2_papers.get(pid)
        if s2_entry is not None:
            s2_cites = s2_entry["s2_citations"]
            s2_url = s2_entry.get("s2_url") or prev_rec.get("s2_url", "")
            s2_paper_id = s2_entry.get("s2_paper_id") or prev_rec.get("s2_paper_id", "")
        elif "s2_citations" in prev_rec:
            s2_cites = int(prev_rec["s2_citations"])
            s2_url = str(prev_rec.get("s2_url") or "")
            s2_paper_id = str(prev_rec.get("s2_paper_id") or "")
        else:
            s2_cites = None
            s2_url = ""
            s2_paper_id = ""

        if s2_cites is not None:
            has_any_s2 = True

        fused_count = max(gs_cites, s2_cites or 0)
        rec = {
            "title": gs_rec.get("title") or pub["title"],
            "citations": fused_count,
            "gs_citations": gs_cites,
            "cited_by_url": gs_rec["cited_by_url"],
        }
        if s2_cites is not None:
            rec["s2_citations"] = s2_cites
        if s2_url:
            rec["s2_url"] = s2_url
        if s2_paper_id:
            rec["s2_paper_id"] = s2_paper_id
        if isinstance(gs_rec.get("delta"), int) and gs_rec["delta"] > 0:
            rec["delta"] = gs_rec["delta"]
        fused_papers[pid] = rec

    gs_total = int(gs_snapshot.get("gs_citations", gs_snapshot.get("citations", 0)))
    sum_fused = sum(p["citations"] for p in fused_papers.values())
    s2_total = sum(p.get("s2_citations", 0) for p in fused_papers.values()) if has_any_s2 else None

    total_citations = max(gs_total, sum_fused)
    fused_counts = [p["citations"] for p in fused_papers.values()]
    h_index = max(int(gs_snapshot.get("h_index", 0)), compute_h_index(fused_counts))
    i10_index = max(int(gs_snapshot.get("i10_index", 0)), compute_i10_index(fused_counts))

    gs_updated = str(gs_snapshot.get("updated_utc") or "")
    gs_fetched = str(gs_snapshot.get("fetched_at") or gs_updated)
    s2_updated = (
        str((s2_data or {}).get("updated_utc") or "")
        or str((((existing_snapshot or {}).get("sources") or {}).get("semantic_scholar") or {}).get("updated_utc") or "")
    )
    s2_fetched = (
        str((s2_data or {}).get("fetched_at") or "")
        or str((((existing_snapshot or {}).get("sources") or {}).get("semantic_scholar") or {}).get("fetched_at") or s2_updated)
    )

    latest_updated = max(gs_updated, s2_updated) if has_any_s2 else gs_updated
    latest_fetched = max(gs_fetched, s2_fetched) if has_any_s2 else gs_fetched

    gs_label = str(gs_snapshot.get("source") or "Google Scholar")
    source_label = "Google Scholar + Semantic Scholar" if has_any_s2 else gs_label

    fused = {
        "source": source_label,
        "scholar_user": catalog["scholar_user"],
        "updated_utc": latest_updated,
        "fetched_at": latest_fetched,
        "citations": total_citations,
        "gs_citations": gs_total,
        "h_index": h_index,
        "i10_index": i10_index,
        "papers": fused_papers,
    }
    if has_any_s2:
        fused["s2_citations"] = s2_total
        fused["sources"] = {
            "google_scholar": {
                "citations": gs_total,
                "updated_utc": gs_updated,
                "fetched_at": gs_fetched,
            },
            "semantic_scholar": {
                "citations": s2_total,
                "updated_utc": s2_updated,
                "fetched_at": s2_fetched,
            },
        }
    if isinstance(gs_snapshot.get("citation_delta"), int) and gs_snapshot["citation_delta"] > 0:
        fused["citation_delta"] = gs_snapshot["citation_delta"]
    return fused


def build_public_citations_json(snapshot, catalog):
    """Export unified GS+S2 snapshot in CiteBeat-compatible `citation.snapshot/1` schema."""
    title_by_id = {p["id"]: p["title"] for p in catalog["publications"]}
    papers = []
    for pub in catalog["publications"]:
        pid = pub["id"]
        rec = snapshot["papers"].get(pid)
        if rec is None:
            if pub.get("scholar_unlisted"):
                rec = _unlisted_default(pub, catalog)
            else:
                raise KeyError(pid)
        entry = {
            "id": f"{catalog['scholar_user']}:{pid}",
            "title": title_by_id.get(pid, rec["title"]),
            "citations": rec["citations"],
            "gsCitations": rec.get("gs_citations", rec["citations"]),
            "delta": rec.get("delta", 0),
            "url": rec["cited_by_url"],
        }
        if "s2_citations" in rec:
            entry["s2Citations"] = rec["s2_citations"]
        if rec.get("s2_url"):
            entry["s2Url"] = rec["s2_url"]
        papers.append(entry)
    papers.sort(key=lambda x: x["citations"], reverse=True)

    fetched_at = snapshot.get("fetched_at") or f"{snapshot['updated_utc']}T00:00:00.000Z"
    has_s2 = "s2_citations" in snapshot
    payload = {
        "schema": "citation.snapshot",
        "schemaVersion": 1,
        "generatedAt": fetched_at,
        "generator": {"name": "CiteBeat+S2-Fusion", "version": "1.0.0"},
        "source": {
            "provider": "combined" if has_s2 else "scholar",
            "authorId": catalog["scholar_user"],
            "s2AuthorId": catalog.get("s2_author", ""),
            "profileUrl": f"https://scholar.google.com/citations?user={catalog['scholar_user']}&hl=en",
            "fetchedAt": fetched_at,
        },
        "metrics": {
            "citations": snapshot["citations"],
            "hIndex": snapshot["h_index"],
            "i10Index": snapshot["i10_index"],
            "paperCount": len(papers),
            "gsCitations": snapshot.get("gs_citations", snapshot["citations"]),
            **({"s2Citations": snapshot["s2_citations"]} if has_s2 else {}),
        },
        "period": {
            "mode": "combined",
            "startedAt": None,
            "citationDelta": snapshot.get("citation_delta", 0),
        },
        "papers": papers,
        "trend": [{"at": fetched_at, "citations": snapshot["citations"]}],
    }
    if snapshot.get("sources"):
        payload["sources"] = snapshot["sources"]
    return payload


def snapshot_freshness_key(snapshot):
    """Comparable key for picking the freshest valid GS snapshot across live Scholar, CiteBeat, and cache."""
    if not snapshot:
        return ("", "", -1)
    gs_src = ((snapshot.get("sources") or {}).get("google_scholar")) or {}
    updated = str(gs_src.get("updated_utc") or snapshot.get("updated_utc") or "")
    fetched = str(gs_src.get("fetched_at") or snapshot.get("fetched_at") or updated)
    citations = int(gs_src.get("citations", snapshot.get("gs_citations", snapshot.get("citations", 0))))
    return (updated, fetched, citations)


def shield_escape(text):
    return quote(str(text).replace("_", "__").replace("-", "--"), safe="")


def badge(label, value, color="1d5c47"):
    return f"https://img.shields.io/badge/{shield_escape(label)}-{shield_escape(value)}-{color}?style=flat-square"


def single_pill(text, color="525856"):
    return f"https://img.shields.io/badge/{shield_escape(text)}-{color}?style=flat-square"


def venue_color(label):
    lower = label.lower()
    if "oral" in lower or "spotlight" in lower:
        return "b86b1d"
    if "workshop" in lower:
        return "4b5d67"
    if "neurips" in lower:
        return "573099"
    if "icml" in lower:
        return "135e6d"
    if "iclr" in lower:
        return "19643b"
    if "cvpr" in lower:
        return "1e5397"
    if "emnlp" in lower or "acl" in lower:
        return "992939"
    return "525856"


def format_paper_cell(paper):
    raw_title = paper["title"].replace("|", "\\|")
    if ":" in raw_title:
        short, rest = raw_title.split(":", 1)
        title_md = f"**{short.strip()}**: {rest.strip()}"
    else:
        title_md = f"**{raw_title}**"

    meta_parts = []
    if paper.get("featured"):
        meta_parts.append("★ Representative")
    if paper.get("role"):
        meta_parts.append(paper["role"])
    if paper.get("topic"):
        meta_parts.append(paper["topic"])
    for label, url in paper["links"].items():
        meta_parts.append(f'<a href="{url}">{label}</a>')

    return f"{title_md}<br/><sub>{' · '.join(meta_parts)}</sub>"


def format_venue_cell(venue):
    parts = [part.strip() for part in venue.split("·") if part.strip()]
    return "<br/>".join(f"![{part}]({single_pill(part, venue_color(part))})" for part in parts)


def render_group_table(papers, snapshot, catalog):
    rows = ["| Publication | Venue | Cited |", "| :--- | :--- | ---: |"]
    for paper in papers:
        count = snapshot["papers"].get(paper["id"])
        if count is None:
            if paper.get("scholar_unlisted"):
                count = _unlisted_default(paper, catalog)
            else:
                raise KeyError(paper["id"])
        cite_num = count["citations"]
        delta = count.get("delta")
        cite_val = f"{cite_num} (+{delta})" if isinstance(delta, int) and delta > 0 else cite_num
        cite_color = "1d5c47" if cite_num > 0 else "6e7781"
        citation = f"[![{cite_num}]({badge('Cited by', cite_val, cite_color)})]({count['cited_by_url']})"
        rows.append(f"| {format_paper_cell(paper)} | {format_venue_cell(paper['venue'])} | {citation} |")
    return rows


def render(catalog, snapshot):
    if snapshot["scholar_user"] != catalog["scholar_user"]:
        raise ValueError("Cached Scholar profile does not match catalog")
    profile = "https://scholar.google.com/citations?" + urlencode({"user": catalog["scholar_user"], "hl": "en"})
    accepted = [p for p in catalog["publications"] if p.get("group") == "Conference papers"]
    preprints = [p for p in catalog["publications"] if p.get("group") != "Conference papers"]

    total_delta = snapshot.get("citation_delta")
    cite_label_val = (
        f"{snapshot['citations']} (+{total_delta})"
        if isinstance(total_delta, int) and total_delta > 0
        else snapshot["citations"]
    )
    source_name = snapshot.get("source") or "Google Scholar"
    source_detail = ""
    if "s2_citations" in snapshot:
        gs_c = snapshot.get("gs_citations", snapshot["citations"])
        s2_c = snapshot["s2_citations"]
        source_detail = f" (GS {gs_c} · S2 {s2_c})"

    lines = [
        f"[![Google Scholar citations]({badge('Citations', cite_label_val, '1d5c47')})]({profile}) "
        f"[![h-index]({badge('h-index', snapshot['h_index'], '295c99')})]({profile}) "
        f"[![i10-index]({badge('i10-index', snapshot['i10_index'], '573099')})]({profile}) "
        f"<sub>· {source_name}{source_detail} · Updated {snapshot['updated_utc']} UTC</sub>",
        "",
        f"#### Accepted Conference & Workshop Papers ({len(accepted)})",
        "",
        *render_group_table(accepted, snapshot, catalog),
        "",
        f"#### Preprints & Surveys ({len(preprints)})",
        "",
        *render_group_table(preprints, snapshot, catalog),
    ]
    return "\n".join(lines)


def update_readme(text, block):
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) >= text.index(END):
        raise ValueError("Expected exactly one ordered Research marker pair")
    before, rest = text.split(START)
    _, after = rest.split(END)
    return before + START + "\n" + block + "\n" + END + after


def write_if_changed(path, content):
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--html", type=Path, help="Parse a saved Scholar response for validation")
    parser.add_argument("--citebeat", type=Path, help="Parse a CiteBeat citation.snapshot JSON file")
    parser.add_argument("--cached", action="store_true", help="Render the freshest local snapshot without network")
    parser.add_argument("--no-s2", action="store_true", help="Skip live Semantic Scholar batch fetch")
    args = parser.parse_args()
    catalog = json.loads((ROOT / "research/publications.json").read_text())
    cache = ROOT / "research/scholar.json"
    public_out = ROOT / "research/citations.json"
    citebeat_path = args.citebeat or (ROOT / "research/citebeat.json")

    cached_snapshot = json.loads(cache.read_text()) if cache.exists() else None
    gs_candidates = []
    if cached_snapshot is not None:
        gs_candidates.append(cached_snapshot)

    if citebeat_path.exists():
        try:
            cb_payload = json.loads(citebeat_path.read_text(encoding="utf-8"))
            gs_candidates.append(parse_citebeat(cb_payload, catalog, fallback_snapshot=cached_snapshot))
        except Exception as error:
            if args.citebeat:
                raise
            print(f"::warning::Ignoring invalid CiteBeat snapshot ({error}).")

    if not args.cached and not args.citebeat:
        try:
            if args.html:
                source = args.html.read_text(encoding="utf-8")
            else:
                url = "https://scholar.google.com/citations?" + urlencode({
                    "user": catalog["scholar_user"], "hl": "en", "cstart": 0, "pagesize": 100,
                })
                request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urlopen(request, timeout=30) as response:
                    source = response.read().decode("utf-8")
            gs_candidates.append(parse_scholar(source, catalog))
        except Exception as error:
            if args.html or not gs_candidates:
                raise
            print(f"::warning::Scholar refresh unavailable ({type(error).__name__}); using freshest local/CiteBeat snapshot.")

    if not gs_candidates:
        raise RuntimeError("No valid citation snapshot available")

    best_gs = max(gs_candidates, key=snapshot_freshness_key)

    # Live Semantic Scholar batch fusion (single POST, gracefully falls back on HTTP 429)
    s2_data = None
    if not args.cached and not args.no_s2 and not args.html:
        try:
            s2_data = fetch_semantic_scholar_batch(catalog)
        except Exception as error:
            print(f"::warning::Semantic Scholar batch unavailable ({type(error).__name__}); retaining previous S2 counts.")

    has_new_data = best_gs is not cached_snapshot or s2_data is not None
    snapshot = (
        fuse_snapshots(best_gs, s2_data, catalog, existing_snapshot=cached_snapshot)
        if has_new_data
        else cached_snapshot
    )
    public_payload = build_public_citations_json(snapshot, catalog)

    # Validate and render everything before writing public files.
    block = render(catalog, snapshot)
    readme = ROOT / "README.md"
    updated = update_readme(readme.read_text(encoding="utf-8"), block)
    if has_new_data:
        write_if_changed(cache, json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n")
    write_if_changed(public_out, json.dumps(public_payload, indent=2, ensure_ascii=False) + "\n")
    write_if_changed(readme, updated)
    print(f"Rendered {len(catalog['publications'])} papers; {snapshot['citations']} citations ({snapshot['source']}) as of {snapshot['updated_utc']}.")


if __name__ == "__main__":
    main()
