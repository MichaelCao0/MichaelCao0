"""Refresh Scholar citation counts (via CiteBeat snapshot or Google Scholar) and render the curated publication list.

No API key or third-party dependency. A blocked/partial response never replaces
the last successful snapshot. Conference and code metadata stay curated.
Supports CiteBeat (`citation.snapshot/1`) snapshots pushed via GitHub Contents API
to `research/citebeat.json` so browser-fetched Scholar metrics update seamlessly
even when GitHub Actions runner IPs are rate-limited by Google Scholar.
"""

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
START, END = "<!-- RESEARCH:START -->", "<!-- RESEARCH:END -->"
VOID_TAGS = set("area base br col embed hr img input link meta param source track wbr".split())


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
        papers[paper_id] = {"title": titles[0].text().strip(), "citations": count, "cited_by_url": cited_by}
    required = {paper["id"] for paper in catalog["publications"]}
    if not required.issubset(papers):
        raise ValueError("Scholar returned a partial list; retaining the previous snapshot")
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return {
        "source": "Google Scholar",
        "scholar_user": catalog["scholar_user"],
        "updated_utc": now_iso[:10],
        "fetched_at": now_iso,
        "citations": totals[0],
        "h_index": totals[2],
        "i10_index": totals[4],
        "papers": papers,
    }


def _nonneg_int(val, field):
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"Invalid CiteBeat integer for {field}: {val!r}")
    return val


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
                # Prefix fallback for shortened/colon titles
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
            # Prefer exact Scholar `cites=...` link if already cached, else CiteBeat URL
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
                "cited_by_url": cited_by_url,
            }
            if isinstance(delta_val, int) and not isinstance(delta_val, bool) and delta_val > 0:
                rec["delta"] = delta_val
            merged_papers[pid] = rec
        elif prev_entry:
            merged_papers[pid] = prev_entry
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
        "h_index": h_index,
        "i10_index": i10_index,
        "papers": merged_papers,
    }
    if isinstance(period_delta, int) and not isinstance(period_delta, bool) and period_delta > 0:
        result["citation_delta"] = period_delta
    return result


def snapshot_freshness_key(snapshot):
    """Comparable key for picking the freshest valid snapshot across live Scholar, CiteBeat, and cache."""
    if not snapshot:
        return ("", "", -1)
    updated = str(snapshot.get("updated_utc") or "")
    fetched = str(snapshot.get("fetched_at") or updated)
    citations = int(snapshot.get("citations") or 0)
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


def render_group_table(papers, snapshot):
    rows = ["| Publication | Venue | Cited |", "| :--- | :--- | ---: |"]
    for paper in papers:
        count = snapshot["papers"][paper["id"]]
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

    lines = [
        f"[![Google Scholar citations]({badge('Citations', cite_label_val, '1d5c47')})]({profile}) "
        f"[![h-index]({badge('h-index', snapshot['h_index'], '295c99')})]({profile}) "
        f"[![i10-index]({badge('i10-index', snapshot['i10_index'], '573099')})]({profile}) "
        f"<sub>· {source_name} · Updated {snapshot['updated_utc']} UTC · Synced via CiteBeat & Actions</sub>",
        "",
        f"#### Accepted Conference Papers ({len(accepted)})",
        "",
        *render_group_table(accepted, snapshot),
        "",
        f"#### Preprints & Surveys ({len(preprints)})",
        "",
        *render_group_table(preprints, snapshot),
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
    args = parser.parse_args()
    catalog = json.loads((ROOT / "research/publications.json").read_text())
    cache = ROOT / "research/scholar.json"
    citebeat_path = args.citebeat or (ROOT / "research/citebeat.json")

    cached_snapshot = json.loads(cache.read_text()) if cache.exists() else None
    candidates = []
    if cached_snapshot is not None:
        candidates.append(cached_snapshot)

    if citebeat_path.exists():
        try:
            cb_payload = json.loads(citebeat_path.read_text(encoding="utf-8"))
            candidates.append(parse_citebeat(cb_payload, catalog, fallback_snapshot=cached_snapshot))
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
            candidates.append(parse_scholar(source, catalog))
        except Exception as error:
            if args.html or not candidates:
                raise
            print(f"::warning::Scholar refresh unavailable ({type(error).__name__}); using freshest local/CiteBeat snapshot.")

    if not candidates:
        raise RuntimeError("No valid citation snapshot available")

    snapshot = max(candidates, key=snapshot_freshness_key)

    # Validate and render everything before writing either public file.
    block = render(catalog, snapshot)
    readme = ROOT / "README.md"
    updated = update_readme(readme.read_text(encoding="utf-8"), block)
    write_if_changed(cache, json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n")
    write_if_changed(readme, updated)
    print(f"Rendered {len(catalog['publications'])} papers; {snapshot['citations']} citations ({snapshot['source']}) as of {snapshot['updated_utc']}.")


if __name__ == "__main__":
    main()
