"""Clean-room, zero-dependency metasearch, extraction, and grounding engine."""

from __future__ import annotations

import collections
import concurrent.futures
import dataclasses
import hashlib
import html.parser
import ipaddress
import math
import re
import socket
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Any, Callable, Mapping, Protocol, Sequence

_AR_DIACRITICS_RE = re.compile(r"[\u064B-\u065F\u0670\u0640]")
_TOKEN_RE = re.compile(r"[\w\u0600-\u06FF]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"[ \t]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_TRACKING_PARAMS = frozenset({"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "ref"})


class GroundingError(ValueError):
    pass


class GroundingSecurityError(GroundingError):
    pass


def _normalize_text(text: str) -> str:
    cleaned = _AR_DIACRITICS_RE.sub("", text.casefold())
    for src, dst in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ؤ", "و"), ("ئ", "ي")):
        cleaned = cleaned.replace(src, dst)
    return cleaned


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(_normalize_text(text))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonicalize_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise GroundingSecurityError(f"Unsupported URL scheme: {scheme!r}")
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise GroundingSecurityError(f"URL is missing a hostname: {url!r}")
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{hostname}:{port}" if port else hostname
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    query_items = sorted(
        (k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    )
    return urllib.parse.urlunsplit((scheme, netloc, path, urllib.parse.urlencode(query_items), ""))


def extract_domain(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _is_ip_public(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def validate_public_url(url: str, *, resolver: Callable[[str], Sequence[str]] | None = None) -> str:
    canon = canonicalize_url(url)
    hostname = extract_domain(canon)
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local"):
        raise GroundingSecurityError(f"Blocked local hostname: {hostname}")
    try:
        ipaddress.ip_address(hostname)
        if not _is_ip_public(hostname):
            raise GroundingSecurityError(f"Blocked non-public IP: {hostname}")
        return canon
    except ValueError:
        pass
    if resolver is None:
        try:
            addrs = sorted({info[4][0] for info in socket.getaddrinfo(hostname, None)})
        except socket.gaierror as exc:
            raise GroundingSecurityError(f"Could not resolve host '{hostname}': {exc}") from exc
    else:
        addrs = list(resolver(hostname))
    if not addrs:
        raise GroundingSecurityError(f"Host '{hostname}' resolved to no addresses.")
    for addr in addrs:
        if not _is_ip_public(addr):
            raise GroundingSecurityError(f"Blocked host '{hostname}' resolving to non-public IP: {addr}")
    return canon


def enforce_payload_budget(text: str, *, max_chars: int | None = None, max_bytes: int | None = None, max_tokens: int | None = None) -> str:
    out = text
    if max_chars is not None and max_chars >= 0 and len(out) > max_chars:
        out = out[:max_chars]
    if max_tokens is not None and max_tokens >= 0 and len(out) > max_tokens * 4:
        out = out[: max_tokens * 4]
    if max_bytes is not None and max_bytes >= 0:
        encoded = out.encode("utf-8")
        if len(encoded) > max_bytes:
            out = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return out


@dataclasses.dataclass(frozen=True)
class LocalDocument:
    url: str
    title: str
    content: str
    language: str = "und"
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    engines: tuple[str, ...]
    score: float
    domain: str
    untrusted_external: bool = True
    score_breakdown: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class ScrapedPage:
    url: str
    title: str
    markdown: str
    links: tuple[str, ...]
    fingerprint_sha256: str
    elapsed_ms: float
    untrusted_external: bool = True


class SearchProvider(Protocol):
    name: str
    def search(self, query: str, *, max_results: int = 10, language: str | None = None) -> Sequence[SearchResult]: ...


class LocalBM25Index:
    name: str = "local_bm25"

    def __init__(self, *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = float(k1), float(b)
        self._docs: list[LocalDocument] = []
        self._doc_tokens: list[list[str]] = []
        self._doc_freqs: dict[str, int] = collections.Counter()
        self._avg_dl = 0.0

    def add_document(self, doc: LocalDocument) -> None:
        canon = canonicalize_url(doc.url)
        self._docs.append(LocalDocument(url=canon, title=doc.title, content=doc.content, language=doc.language, metadata=dict(doc.metadata)))
        tokens = _tokenize(f"{doc.title} {doc.title} {doc.content}")
        self._doc_tokens.append(tokens)
        for tok in set(tokens):
            self._doc_freqs[tok] += 1
        self._avg_dl = sum(len(t) for t in self._doc_tokens) / len(self._doc_tokens)

    def add_documents(self, docs: Sequence[LocalDocument]) -> None:
        for doc in docs:
            self.add_document(doc)

    def search(self, query: str, *, max_results: int = 10, language: str | None = None) -> list[SearchResult]:
        q_tokens = _tokenize(query)
        if not self._docs or not q_tokens:
            return []
        n_docs = len(self._docs)
        scored: list[tuple[float, LocalDocument]] = []
        for doc, d_tokens in zip(self._docs, self._doc_tokens):
            if language and doc.language not in ("und", language):
                continue
            dl = len(d_tokens)
            if not dl:
                continue
            counts = collections.Counter(d_tokens)
            score = 0.0
            for qt in set(q_tokens):
                df, tf = self._doc_freqs.get(qt, 0), counts.get(qt, 0)
                if df and tf:
                    idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
                    denom = tf + self.k1 * (1.0 - self.b + self.b * (dl / max(1e-9, self._avg_dl)))
                    score += idf * (tf * (self.k1 + 1.0)) / denom
            if score > 0.0:
                scored.append((score, doc))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [
            SearchResult(doc.title, doc.url, enforce_payload_budget(doc.content.strip(), max_chars=500), (self.name,), score, extract_domain(doc.url), False)
            for score, doc in scored[: max(0, max_results)]
        ]


class _CleanMarkdownExtractor(html.parser.HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "nav", "footer", "aside", "noscript", "svg"})
    _HEADING_PREFIX = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### "}

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url, self._skip_depth, self._in_title = base_url, 0, False
        self._title_parts: list[str] = []
        self._lines: list[str] = []
        self._links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = True
        elif t in self._HEADING_PREFIX:
            self._lines.append("\n" + self._HEADING_PREFIX[t])
        elif t in ("p", "div", "br", "tr"):
            self._lines.append("\n")
        elif t == "li":
            self._lines.append("\n- ")
        elif t == "a":
            href = dict(attrs).get("href")
            if href:
                try:
                    self._links.append(canonicalize_url(urllib.parse.urljoin(self.base_url, href)))
                except GroundingSecurityError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        elif t in self._HEADING_PREFIX or t in ("p", "li"):
            self._lines.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        norm = _WHITESPACE_RE.sub(" ", data)
        if norm.strip():
            self._lines.append(norm)

    def build(self) -> tuple[str, str, tuple[str, ...]]:
        title = _WHITESPACE_RE.sub(" ", "".join(self._title_parts)).strip()
        md = _BLANK_LINES_RE.sub("\n\n", "".join(self._lines)).strip()
        return title, md, tuple(dict.fromkeys(self._links))


def extract_markdown_from_html(html_text: str, base_url: str) -> tuple[str, str, tuple[str, ...]]:
    parser = _CleanMarkdownExtractor(base_url)
    parser.feed(html_text)
    parser.close()
    return parser.build()


class GroundingEngine:
    def __init__(self, providers: Sequence[SearchProvider] = (), *, fetcher: Callable[[str], str] | None = None,
                 resolver: Callable[[str], Sequence[str]] | None = None,
                 safety_fn: Callable[[Any], Mapping[str, Any]] | None = None,
                 robots_checker: Callable[[str], bool] | None = None,
                 max_results_per_domain: int = 2, rrf_k: int = 60,
                 user_agent: str = "OneCoreV3GroundingEngine/1.0", enforce_session_urls: bool = True) -> None:
        self.providers, self.fetcher, self.resolver = list(providers), fetcher, resolver
        self.safety_fn, self.robots_checker = safety_fn, robots_checker
        self.max_results_per_domain, self.rrf_k = max(1, int(max_results_per_domain)), max(1, int(rrf_k))
        self.user_agent, self.enforce_session_urls = user_agent, bool(enforce_session_urls)
        self._session_urls: set[str] = set()
        self._robot_cache: dict[str, urllib.robotparser.RobotFileParser] = {}

    def _is_safe_text(self, value: Any) -> bool:
        return True if self.safety_fn is None else bool(self.safety_fn(value).get("allowed", True))

    def _allowed_by_robots(self, url: str) -> bool:
        if self.robots_checker is not None:
            return bool(self.robots_checker(url))
        p = urllib.parse.urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        rp = self._robot_cache.get(origin)
        if rp is None:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(f"{origin}/robots.txt")
            try:
                rp.read()
            except Exception:
                return True
            self._robot_cache[origin] = rp
        return rp.can_fetch(self.user_agent, url)

    def search(self, query: str, *, max_results: int = 10, language: str | None = None,
               include_domains: Sequence[str] = (), exclude_domains: Sequence[str] = (),
               max_snippet_chars: int = 500, explain: bool = False) -> list[SearchResult]:
        if not query or not query.strip():
            raise GroundingError("Search query must be non-empty.")
        if not self.providers:
            return []
        inc, exc = {d.lower() for d in include_domains}, {d.lower() for d in exclude_domains}
        fused: dict[str, dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(self.providers))) as pool:
            fmap = {pool.submit(p.search, query, max_results=max_results * 2, language=language): p.name for p in self.providers}
            for fut in concurrent.futures.as_completed(fmap):
                pname = fmap[fut]
                try:
                    items = list(fut.result())
                except Exception:
                    items = []
                for rank, item in enumerate(items, start=1):
                    try:
                        canon = canonicalize_url(item.url)
                    except GroundingSecurityError:
                        continue
                    domain = extract_domain(canon)
                    if (inc and domain not in inc) or domain in exc or not self._is_safe_text(f"{item.title} {item.snippet}"):
                        continue
                    contrib = 1.0 / (self.rrf_k + rank)
                    entry = fused.get(canon)
                    if entry is None:
                        fused[canon] = {"title": item.title, "url": canon, "snippet": enforce_payload_budget(item.snippet, max_chars=max_snippet_chars),
                                        "engines": [pname], "rrf": contrib, "scores": {pname: float(item.score)}, "ranks": {pname: rank},
                                        "domain": domain, "untrusted": bool(item.untrusted_external)}
                    else:
                        if pname not in entry["engines"]:
                            entry["engines"].append(pname)
                        entry["rrf"] += contrib
                        entry["scores"][pname], entry["ranks"][pname] = float(item.score), rank
        ordered = sorted(fused.values(), key=lambda e: (e["rrf"], len(e["engines"])), reverse=True)
        counts: dict[str, int] = collections.Counter()
        out: list[SearchResult] = []
        for e in ordered:
            if counts[e["domain"]] >= self.max_results_per_domain:
                continue
            counts[e["domain"]] += 1
            self._session_urls.add(e["url"])
            bd = {"rrf_k": self.rrf_k, "ranks": dict(e["ranks"]), "provider_scores": dict(e["scores"])} if explain else None
            out.append(SearchResult(e["title"], e["url"], e["snippet"], tuple(e["engines"]), float(e["rrf"]), e["domain"], e["untrusted"], bd))
            if len(out) >= max_results:
                break
        return out

    def _default_fetch(self, url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        with urllib.request.urlopen(req, timeout=10) as resp:
            validate_public_url(resp.geturl(), resolver=self.resolver)
            return resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")

    def scrape_page(self, url: str, *, max_payload_chars: int = 8000, max_payload_bytes: int | None = None,
                    max_payload_tokens: int | None = None, allow_outside_session: bool = False) -> ScrapedPage:
        canon = validate_public_url(url, resolver=self.resolver)
        if self.enforce_session_urls and not allow_outside_session and canon not in self._session_urls:
            raise GroundingSecurityError(f"URL '{canon}' was not returned by search() in this session.")
        if not self._allowed_by_robots(canon):
            raise GroundingSecurityError(f"Fetching '{canon}' is disallowed by robots.txt.")
        t0 = time.monotonic()
        html_text = self.fetcher(canon) if self.fetcher is not None else self._default_fetch(canon)
        title, md, links = extract_markdown_from_html(html_text, canon)
        if not self._is_safe_text(f"{title} {md}"):
            raise GroundingSecurityError(f"Extracted page content blocked by safety policy: {canon}")
        budgeted = enforce_payload_budget(md, max_chars=max_payload_chars, max_bytes=max_payload_bytes, max_tokens=max_payload_tokens)
        return ScrapedPage(canon, title, budgeted, links, _sha256_text(budgeted), (time.monotonic() - t0) * 1000.0, True)

    def read_page(self, url: str, *, query: str | None = None, max_chars: int = 4000, max_passages: int = 3,
                  allow_outside_session: bool = False) -> dict[str, Any]:
        page = self.scrape_page(url, max_payload_chars=max(max_chars, 20000), allow_outside_session=allow_outside_session)
        if not query:
            return {"url": page.url, "title": page.title, "text": enforce_payload_budget(page.markdown, max_chars=max_chars),
                    "fingerprint_sha256": page.fingerprint_sha256, "untrusted_external": True}
        qt = set(_tokenize(query))
        paras = [p.strip() for p in page.markdown.split("\n\n") if p.strip()]
        passages = sorted(paras, key=lambda p: len(qt.intersection(_tokenize(p))), reverse=True)[: max(1, max_passages)]
        return {"url": page.url, "title": page.title, "query": query, "passages": passages,
                "text": enforce_payload_budget("\n\n".join(passages), max_chars=max_chars),
                "fingerprint_sha256": page.fingerprint_sha256, "untrusted_external": True}

    def research(self, query: str, *, depth: int = 2, max_sources: int = 6, max_tokens: int = 2000,
                 language: str | None = None) -> dict[str, Any]:
        t0 = time.monotonic()
        sub_queries = [query.strip()] + ([f"{query.strip()} overview"] if depth >= 2 else [])
        seen: dict[str, SearchResult] = {}
        for sq in sub_queries:
            for item in self.search(sq, max_results=max_sources, language=language, explain=True):
                if item.url not in seen or item.score > seen[item.url].score:
                    seen[item.url] = item
        sources = sorted(seen.values(), key=lambda r: r.score, reverse=True)[:max_sources]
        evidence: list[dict[str, Any]] = []
        rem = max_tokens * 4
        for s in sources:
            ev: dict[str, Any] = {"title": s.title, "url": s.url, "domain": s.domain, "engines": list(s.engines),
                                  "score": round(s.score, 6), "snippet": s.snippet, "untrusted_external": s.untrusted_external}
            if depth >= 2 and self.fetcher is not None:
                try:
                    rd = self.read_page(s.url, query=query, max_chars=1200)
                    ev["excerpt"], ev["fingerprint_sha256"] = rd["text"], rd["fingerprint_sha256"]
                except GroundingSecurityError:
                    ev["excerpt"] = ""
            txt = ev.get("excerpt", ev["snippet"])[: max(0, rem)]
            ev["excerpt" if "excerpt" in ev else "snippet"] = txt
            rem = max(0, rem - len(txt))
            evidence.append(ev)
        return {"query": query, "depth": depth, "queries_run": sub_queries, "sources_count": len(sources),
                "independent_domains": len({s.domain for s in sources}), "evidence": evidence,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2)}
