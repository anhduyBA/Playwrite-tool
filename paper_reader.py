"""
paper_reader.py — Công cụ cho AI agent tìm và đọc bài báo khoa học (Springer, Elsevier,
IEEE, MDPI, arXiv, ...) bằng trình duyệt headless Playwright.

Ba chức năng chính:
  - search : tìm paper qua OpenAlex + arXiv (API chính thống) và trang tìm kiếm Springer (Playwright)
  - read   : mở 1 paper (URL / DOI / arXiv id) bằng Chromium headless, trích metadata,
             abstract, các mục (section), tài liệu tham khảo; tự đọc PDF nếu truy cập được
  - pdf    : tải và trích văn bản từ 1 file PDF công khai
  - download: tìm và tải file PDF gốc của 1 paper (bản nhà xuất bản hoặc bản open access hợp pháp)

Nguyên tắc:
  - Chỉ đọc nội dung công khai / open access. KHÔNG vượt paywall, KHÔNG giải CAPTCHA.
    Gặp chặn bot -> trả về status="blocked" để agent chuyển sang nguồn khác.
  - Giãn cách request theo domain (mặc định 3 giây) để không làm phiền máy chủ nhà xuất bản.

Dùng CLI:
  python paper_reader.py search "graph neural network fault diagnosis" --limit 5
  python paper_reader.py read 10.1007/s10845-023-02100-1 --format md
  python paper_reader.py read https://arxiv.org/abs/1706.03762 --pdf
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx
from playwright.async_api import Browser, BrowserContext, Error as PWError, async_playwright

import serverless_chromium

# ---------------------------------------------------------------------------
# Cấu hình chung (có thể ghi đè bằng biến môi trường)
# ---------------------------------------------------------------------------
USER_AGENT = os.getenv(
    "PAPER_READER_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
# Email cho "polite pool" của OpenAlex (không bắt buộc, giúp request ổn định hơn)
OPENALEX_MAILTO = os.getenv("OPENALEX_MAILTO", "")
MIN_DELAY_PER_DOMAIN = float(os.getenv("PAPER_READER_DELAY", "3"))
NAV_TIMEOUT_MS = int(os.getenv("PAPER_READER_TIMEOUT_MS", "45000"))

BLOCK_PATTERNS = re.compile(
    r"just a moment|attention required|captcha|are you a robot|verify you are human|"
    r"access denied|unusual traffic|bot detection|pardon our interruption|"
    r"problem providing the content you requested|request could not be satisfied|client challenge",
    re.I,
)
PAYWALL_PATTERNS = re.compile(
    r"buy article|purchase (this )?article|access through your institution|get access|"
    r"rent this article|subscribe to (this )?journal|log in via an institution|"
    r"purchase pdf|buy this article|access options",
    re.I,
)

# ---------------------------------------------------------------------------
# Giãn cách request theo domain
# ---------------------------------------------------------------------------
_domain_last: dict[str, float] = {}
_domain_locks: dict[str, asyncio.Lock] = {}


async def _throttle(url: str) -> None:
    """Đảm bảo mỗi domain cách nhau ít nhất MIN_DELAY_PER_DOMAIN giây."""
    host = urlparse(url).netloc.lower()
    # Khoá gắn với event loop hiện tại (serverless có thể tạo loop mới cho mỗi request)
    lock = _domain_locks.setdefault(f"{id(asyncio.get_running_loop())}:{host}", asyncio.Lock())
    async with lock:
        wait = _domain_last.get(host, 0) + MIN_DELAY_PER_DOMAIN - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _domain_last[host] = time.monotonic()


# ---------------------------------------------------------------------------
# Chuẩn hoá đầu vào: DOI / arXiv id / URL
# ---------------------------------------------------------------------------
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)", re.I)
ARXIV_RE = re.compile(r"^(?:arxiv:)?(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})$", re.I)


def normalize_target(target: str) -> str:
    """Chuyển DOI / arXiv id thành URL đầy đủ để mở trên trình duyệt."""
    t = target.strip()
    if t.lower().startswith(("http://", "https://")):
        return t
    m = ARXIV_RE.match(t)
    if m:
        return f"https://arxiv.org/abs/{m.group(1)}"
    t = re.sub(r"^(doi:|https?://(dx\.)?doi\.org/)", "", t, flags=re.I)
    if DOI_RE.match(t):
        return f"https://doi.org/{t}"
    raise ValueError(f"Không nhận dạng được đầu vào: {target!r} (cần URL, DOI hoặc arXiv id)")


def extract_doi(text: str | None) -> str | None:
    if not text:
        return None
    m = DOI_RE.search(text)
    return m.group(1).rstrip(".,;)") if m else None


# ---------------------------------------------------------------------------
# Quản lý trình duyệt (dùng lại 1 Chromium cho nhiều request)
# ---------------------------------------------------------------------------
class BrowserManager:
    def __init__(self, headless: bool = True):
        self.headless = headless
        self._pw = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Mở trình duyệt khi cần (lazy). Có BROWSER_WS_ENDPOINT thì nối tới trình duyệt từ xa
        (Browserless, ...) qua CDP — bắt buộc khi chạy serverless như Vercel."""
        async with self._lock:
            if self._browser is not None and self._browser.is_connected():
                return
            ws = os.getenv("BROWSER_WS_ENDPOINT", "").strip()
            if not ws and serverless_chromium.is_serverless():
                # Node driver của Playwright cần libatomic.so.1 (kèm sẵn trong ./lib) — phải đặt
                # LD_LIBRARY_PATH TRƯỚC khi khởi động driver
                serverless_chromium.prepare_process_env()
            self._pw = self._pw or await async_playwright().start()
            try:
                if ws:
                    self._browser = await self._pw.chromium.connect_over_cdp(ws, timeout=30000)
                elif serverless_chromium.is_serverless():
                    # Vercel / Lambda: tải + giải nén Chromium serverless vào /tmp (chỉ ở cold start)
                    exe, args, env = await asyncio.to_thread(serverless_chromium.ensure_chromium)
                    self._browser = await self._pw.chromium.launch(
                        executable_path=exe, args=args, env=env, headless=True
                    )
                else:
                    self._browser = await self._pw.chromium.launch(headless=self.headless)
            except PWError as e:
                self._browser = None
                if "Executable doesn't exist" in str(e):
                    raise RuntimeError(
                        "Chưa cài Chromium cho Playwright. Chạy: python -m playwright install chromium "
                        "(hoặc đặt BROWSER_WS_ENDPOINT để dùng trình duyệt từ xa)."
                    ) from None
                raise RuntimeError(f"Không mở/kết nối được trình duyệt: {str(e).splitlines()[0]}") from None

    @property
    def mode(self) -> str:
        if os.getenv("BROWSER_WS_ENDPOINT", "").strip():
            return "remote"
        return "serverless" if serverless_chromium.is_serverless() else "local"

    async def new_context(self) -> BrowserContext:
        await self.start()
        assert self._browser is not None
        ctx = await self._browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            viewport={"width": 1366, "height": 900},
            accept_downloads=False,
        )
        # Chặn ảnh / font / media cho nhanh, chỉ cần HTML + JS
        await ctx.route(
            re.compile(r".*\.(png|jpe?g|gif|webp|svg|woff2?|ttf|mp4|mp3)(\?.*)?$", re.I),
            lambda route: route.abort(),
        )
        return ctx

    async def close(self) -> None:
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()
        self._browser = self._pw = None


# ---------------------------------------------------------------------------
# SEARCH
# ---------------------------------------------------------------------------
SORTS = ("relevance", "citations", "recent")
FIELDS = ("title", "title_abstract", "fulltext")
_OA_SORT = {"relevance": None, "citations": "cited_by_count:desc", "recent": "publication_date:desc"}
_OA_FIELD = {"title": "title", "title_abstract": "title_and_abstract", "fulltext": "fulltext"}
_AX_SORT = {"relevance": "relevance", "citations": "relevance", "recent": "submittedDate"}
_AX_FIELD = {"title": ("ti",), "title_abstract": ("ti", "abs"), "fulltext": ("all",)}
# Loại bản ghi không phải bài báo khi người dùng không chỉ định `types`
NON_PAPER_TYPES = ("dataset", "paratext", "erratum", "peer-review", "software")
_STOPWORDS = set(
    "a an and are as at be by for from in into is it of on or the to with using based via towards toward "
    "new novel study approach method methods".split()
)


def _openalex_abstract(inv: dict | None) -> str:
    """OpenAlex lưu abstract dạng inverted index -> ghép lại thành văn bản."""
    if not inv:
        return ""
    pos = [(i, w) for w, idxs in inv.items() for i in idxs]
    return " ".join(w for _, w in sorted(pos))


def _openalex_record(w: dict) -> dict:
    loc = w.get("primary_location") or {}
    src = loc.get("source") or {}
    best = w.get("best_oa_location") or {}
    doi = (w.get("doi") or "").replace("https://doi.org/", "") or None
    return {
        "source": "openalex",
        "title": w.get("display_name"),
        "authors": [a["author"]["display_name"] for a in w.get("authorships", [])][:15],
        "year": w.get("publication_year"),
        "type": w.get("type"),
        "venue": src.get("display_name"),
        "publisher": src.get("host_organization_name"),
        "doi": doi,
        "url": loc.get("landing_page_url") or (f"https://doi.org/{doi}" if doi else None),
        "is_oa": (w.get("open_access") or {}).get("is_oa"),
        "pdf_url": best.get("pdf_url"),
        "cited_by": w.get("cited_by_count"),
        "abstract": _openalex_abstract(w.get("abstract_inverted_index"))[:1500],
    }


async def search_openalex(
    client: httpx.AsyncClient,
    query: str | None,
    limit: int,
    year_from: int | None = None,
    oa_only: bool = False,
    *,
    expr: str | None = None,
    field: str = "title_abstract",
    year_to: int | None = None,
    min_citations: int | None = None,
    types: list[str] | None = None,
    language: str | None = None,
    sort: str = "relevance",
    page: int = 1,
) -> tuple[list[dict], int | None]:
    """Trả (kết quả, tổng số bài khớp trên OpenAlex).
    `expr` = biểu thức boolean (từ search_keywords) tìm trong `field`; không có thì tìm tự do theo `query`."""
    filters = []
    if expr:
        filters.append(f"{_OA_FIELD[field]}.search:{expr}")
    if year_from:
        filters.append(f"from_publication_date:{year_from}-01-01")
    # Không lấy bản ghi ghi ngày tương lai (OpenAlex có dataset/preprint đặt ngày sai)
    today = time.strftime("%Y-%m-%d")
    filters.append(f"to_publication_date:{min(f'{year_to}-12-31', today) if year_to else today}")
    if oa_only:
        filters.append("is_oa:true")
    if min_citations:
        filters.append(f"cited_by_count:>{min_citations - 1}")
    if types:
        filters.append("type:" + "|".join(re.sub(r"[^\w\-]", "", t) for t in types))
    else:
        filters += [f"type:!{t}" for t in NON_PAPER_TYPES]
    if language:
        filters.append(f"language:{language}")
    params: dict[str, Any] = {"per-page": min(limit, 50), "page": page}
    if not expr:
        params["search"] = query
    if filters:
        params["filter"] = ",".join(filters)
    if _OA_SORT.get(sort):
        params["sort"] = _OA_SORT[sort]
    if OPENALEX_MAILTO:
        params["mailto"] = OPENALEX_MAILTO
    r = await client.get("https://api.openalex.org/works", params=params)
    r.raise_for_status()
    j = r.json()
    return [_openalex_record(w) for w in j.get("results", [])], (j.get("meta") or {}).get("count")


async def search_arxiv(
    client: httpx.AsyncClient,
    query: str | None,
    limit: int,
    *,
    expr: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    sort: str = "relevance",
    page: int = 1,
) -> tuple[list[dict], int | None]:
    # Tìm tự do: bắt buộc mọi từ khoá đều xuất hiện, tránh kết quả lạc đề
    q = expr or " AND ".join(f"all:{w}" for w in re.findall(r"[\w\-]+", query or ""))
    if year_from or year_to:
        q = f"({q}) AND submittedDate:[{year_from or 1991}01010000 TO {year_to or 2100}12312359]"
    params = {
        "search_query": q,
        "max_results": min(limit, 50),
        "start": (page - 1) * min(limit, 50),
        "sortBy": _AX_SORT[sort],
        "sortOrder": "descending",
    }
    r = await client.get("https://export.arxiv.org/api/query", params=params)
    r.raise_for_status()
    ns = {
        "a": "http://www.w3.org/2005/Atom",
        "arxiv": "http://arxiv.org/schemas/atom",
        "os": "http://a9.com/-/spec/opensearch/1.1/",
    }
    root = ET.fromstring(r.text)
    total = root.findtext("os:totalResults", None, ns)
    out = []
    for e in root.findall("a:entry", ns):
        abs_url = (e.findtext("a:id", default="", namespaces=ns) or "").strip()
        pdf = next(
            (l.get("href") for l in e.findall("a:link", ns) if l.get("title") == "pdf"), None
        )
        out.append(
            {
                "source": "arxiv",
                "title": re.sub(r"\s+", " ", e.findtext("a:title", "", ns)).strip(),
                "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)][:15],
                "year": int((e.findtext("a:published", "", ns) or "0000")[:4] or 0) or None,
                "type": "preprint",
                "venue": "arXiv",
                "publisher": "arXiv",
                "doi": e.findtext("arxiv:doi", None, ns),
                "url": abs_url,
                "is_oa": True,
                "pdf_url": pdf,
                "cited_by": None,
                "abstract": re.sub(r"\s+", " ", e.findtext("a:summary", "", ns)).strip()[:1500],
            }
        )
    return out, int(total) if total and total.isdigit() else None


async def search_springer(bm: BrowserManager, query: str, limit: int) -> list[dict]:
    """Tìm trực tiếp trên link.springer.com bằng trình duyệt headless."""
    url = f"https://link.springer.com/search?new-search=true&query={quote_plus(query)}"
    await _throttle(url)
    ctx = await bm.new_context()
    try:
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        try:
            await page.wait_for_selector("a[href*='/article/10.'], a[href*='/chapter/10.']", timeout=15000)
        except PWError:
            pass
        title = await page.title()
        if BLOCK_PATTERNS.search(title):
            return [{"source": "springer", "error": f"blocked: {title}"}]
        items = await page.evaluate(
            """() => {
              const seen = new Set(), out = [];
              document.querySelectorAll("a[href*='/article/10.'], a[href*='/chapter/10.']").forEach(a => {
                const href = a.href.split('#')[0].split('?')[0];
                const t = a.innerText.trim();
                if (!t || t.length < 15 || seen.has(href)) return;
                seen.add(href);
                const card = a.closest('li, article, div[class*="result"]') || a.parentElement;
                out.push({title: t, url: href, snippet: card ? card.innerText.slice(0, 600) : ''});
              });
              return out;
            }"""
        )
    finally:
        await ctx.close()
    return [
        {
            "source": "springer",
            "title": it["title"],
            "url": it["url"],
            "doi": extract_doi(it["url"]),
            "snippet": re.sub(r"\s+", " ", it["snippet"]),
        }
        for it in items[:limit]
    ]


# --- Biểu thức từ khoá ------------------------------------------------------
def _clean_term(t: Any) -> str:
    """Bỏ ký tự làm hỏng cú pháp truy vấn (dấu phẩy tách filter của OpenAlex, ngoặc, nháy)."""
    t = re.sub(r'[",()\[\]{}:|]', " ", str(t))
    return re.sub(r"\s+", " ", t).strip()


def keyword_groups(keywords: list) -> list[list[str]]:
    """["a", ["b", "c"]] -> [["a"], ["b", "c"]]: mỗi nhóm là các từ đồng nghĩa (OR)."""
    groups = []
    for k in keywords or []:
        alts = [c for c in map(_clean_term, k if isinstance(k, (list, tuple)) else [k]) if c]
        if alts:
            groups.append(alts)
    return groups


def _quote(t: str) -> str:
    return f'"{t}"' if re.search(r"[\s\-/]", t) else t


def openalex_expr(groups: list[list[str]], mode: str = "all", exclude: list[str] | None = None) -> str:
    parts = [_quote(g[0]) if len(g) == 1 else "(" + " OR ".join(map(_quote, g)) + ")" for g in groups]
    e = (" AND " if mode == "all" else " OR ").join(parts)
    if exclude:
        e = (f"({e})" if len(parts) > 1 else e) + "".join(f" NOT {_quote(t)}" for t in exclude)
    return e


def arxiv_expr(groups: list[list[str]], mode: str = "all", exclude: list[str] | None = None,
               field: str = "title_abstract") -> str:
    def term(t: str) -> str:
        alts = [f"{p}:{_quote(t)}" for p in _AX_FIELD[field]]
        return alts[0] if len(alts) == 1 else "(" + " OR ".join(alts) + ")"

    parts = []
    for g in groups:
        ts = [term(t) for t in g]
        parts.append(ts[0] if len(ts) == 1 else "(" + " OR ".join(ts) + ")")
    e = (" AND " if mode == "all" else " OR ").join(parts)
    if exclude:
        e = f"({e})" + "".join(f" ANDNOT {term(t)}" for t in exclude)
    return e


def _query_groups(query: str) -> list[list[str]]:
    """Tách câu tìm kiếm tự do thành từ khoá (bỏ stopword) để chấm điểm liên quan."""
    words = [w for w in re.findall(r"[\w\-]+", (query or "").lower()) if len(w) > 2 and w not in _STOPWORDS]
    return [[w] for w in dict.fromkeys(words)]


# --- Gộp, chấm điểm, xếp hạng ---------------------------------------------
def _norm(s: str | None) -> str:
    return re.sub(r"[\W_]+", " ", (s or "").lower()).strip()


def _matches(term: str, text: str) -> bool:
    t = _norm(term)
    # khớp đầu từ: "fault" khớp "faults", "learn" khớp "learning"
    return bool(t) and re.search(r"\b" + re.escape(t), text) is not None


def _merge(results: list[dict]) -> list[dict]:
    """Loại trùng theo DOI / tiêu đề; bản trùng được dùng để bổ sung trường còn thiếu."""
    index: dict[str, dict] = {}
    out: list[dict] = []
    for r in results:
        keys = [k for k in ((r.get("doi") or "").lower(), re.sub(r"\W+", "", (r.get("title") or "").lower())[:80]) if k]
        hit = next((index[k] for k in keys if k in index), None)
        if hit is None:
            r["found_in"] = [r["source"]]
            out.append(r)
            hit = r
        else:
            for f in ("doi", "year", "type", "venue", "publisher", "authors", "abstract", "is_oa", "pdf_url", "cited_by"):
                if not hit.get(f) and r.get(f):
                    hit[f] = r[f]
            if r["source"] not in hit["found_in"]:
                hit["found_in"].append(r["source"])
            hit["_rank"] = min(hit["_rank"], r["_rank"])
        for k in keys:
            index[k] = hit
    return out


def _score(r: dict, groups: list[list[str]]) -> tuple[float, list[str]]:
    title = _norm(r.get("title"))
    body = _norm(r.get("abstract") or r.get("snippet"))
    s, matched = 0.0, []
    for g in groups:
        in_title = next((t for t in g if _matches(t, title)), None)
        hit = in_title or next((t for t in g if _matches(t, body)), None)
        if hit:
            matched.append(hit)
            s += 3 if in_title else 1
    if groups:
        s += 4 * len(matched) / len(groups)
    s += 2 * r["_rank"]  # thứ hạng gốc của nguồn (1 = đứng đầu)
    s += 0.5 * min(math.log10((r.get("cited_by") or 0) + 1), 4)
    return round(s, 2), matched


def _finalize(
    raw: list[dict],
    groups: list[list[str]],
    *,
    sort: str = "relevance",
    year_from: int | None = None,
    year_to: int | None = None,
    min_citations: int | None = None,
    exclude: list[str] | None = None,
    strict: bool = False,
    limit: int | None = None,
) -> list[dict]:
    merged = _merge(raw)
    out = []
    for r in merged:
        y = r.get("year")
        if y and ((year_from and y < year_from) or (year_to and y > year_to)):
            continue
        if min_citations and (r.get("cited_by") or 0) < min_citations:
            continue
        text = _norm(r.get("title")) + " " + _norm(r.get("abstract") or r.get("snippet"))
        if exclude and any(_matches(t, text) for t in exclude):
            continue
        r["score"], r["matched_keywords"] = _score(r, groups)
        if strict and groups and len(r["matched_keywords"]) < len(groups):
            continue
        out.append(r)
    if sort == "citations":
        out.sort(key=lambda r: (r.get("cited_by") or -1, r["score"]), reverse=True)
    elif sort == "recent":
        out.sort(key=lambda r: (r.get("year") or 0, r["score"]), reverse=True)
    else:
        out.sort(key=lambda r: r["score"], reverse=True)
    for r in out:
        r.pop("_rank", None)
    return out[:limit] if limit else out


async def _gather(tasks: dict[str, Any]) -> tuple[list[dict], dict[str, int | None], dict[str, str]]:
    """Chạy các nguồn song song. Mỗi task trả list hoặc (list, total)."""
    raw: list[dict] = []
    totals: dict[str, int | None] = {}
    errors: dict[str, str] = {}
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for name, res in zip(tasks.keys(), done):
        if isinstance(res, Exception):
            errors[name] = f"{type(res).__name__}: {res}"
            continue
        items, total = res if isinstance(res, tuple) else (res, None)
        if total is not None:
            totals[name] = total
        for r in items:
            if r.get("error"):
                errors[name] = r["error"]
        items = [r for r in items if not r.get("error")]
        n = max(len(items), 1)
        for i, r in enumerate(items):
            r["_rank"] = 1 - i / n
        raw.extend(items)
    return raw, totals, errors


def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=30, headers={"User-Agent": "paper-reader/1.0 (research tool)"}, follow_redirects=True
    )


async def search(
    query: str,
    limit: int = 10,
    sources: list[str] | None = None,
    year_from: int | None = None,
    oa_only: bool = False,
    bm: BrowserManager | None = None,
    *,
    year_to: int | None = None,
    sort: str = "relevance",
    min_citations: int | None = None,
    types: list[str] | None = None,
    language: str | None = None,
) -> dict:
    """Tìm tự do trên nhiều nguồn song song, gộp, loại trùng và xếp hạng chung.
    `limit` = số kết quả tối đa lấy từ MỖI nguồn."""
    sources = sources or ["openalex", "arxiv"]
    own_bm = bm is None and "springer" in sources
    if own_bm:
        bm = BrowserManager()
    skip_arxiv = bool(types) and "preprint" not in types
    async with _http_client() as client:
        tasks: dict[str, Any] = {}
        if "openalex" in sources:
            tasks["openalex"] = search_openalex(
                client, query, limit, year_from, oa_only, year_to=year_to, min_citations=min_citations,
                types=types, language=language, sort=sort,
            )
        if "arxiv" in sources and not skip_arxiv:
            tasks["arxiv"] = search_arxiv(client, query, limit, year_from=year_from, year_to=year_to, sort=sort)
        if "springer" in sources and bm is not None:
            tasks["springer"] = search_springer(bm, query, limit)
        try:
            raw, totals, errors = await _gather(tasks)
        finally:
            if own_bm and bm:
                await bm.close()
    results = _finalize(raw, _query_groups(query), sort=sort, year_from=year_from, year_to=year_to,
                        min_citations=min_citations)
    return {"query": query, "count": len(results), "total_available": totals, "results": results, "errors": errors}


async def search_keywords(
    keywords: list,
    mode: str = "all",
    exclude: list[str] | None = None,
    field: str = "title_abstract",
    limit: int = 10,
    page: int = 1,
    sources: list[str] | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    oa_only: bool = False,
    min_citations: int | None = None,
    types: list[str] | None = None,
    language: str | None = None,
    sort: str = "relevance",
    strict: bool = False,
    bm: BrowserManager | None = None,
) -> dict:
    """Tìm theo danh sách từ khoá.
    - keywords: mỗi phần tử là 1 từ/cụm từ, hoặc 1 mảng từ đồng nghĩa (nối bằng OR)
    - mode: "all" = bài phải chứa mọi nhóm (AND), "any" = chứa ít nhất 1 nhóm (OR)
    - exclude: từ khoá loại trừ (NOT)
    - field: "title" | "title_abstract" | "fulltext" (fulltext chỉ OpenAlex; arXiv dùng all:)
    - limit: tổng số kết quả trả về sau khi gộp các nguồn
    """
    if mode not in ("all", "any"):
        raise ValueError("mode phải là 'all' hoặc 'any'")
    if field not in FIELDS:
        raise ValueError(f"field phải là một trong {FIELDS}")
    if sort not in SORTS:
        raise ValueError(f"sort phải là một trong {SORTS}")
    groups = keyword_groups(keywords)
    if not groups:
        raise ValueError("Cần ít nhất 1 từ khoá")
    exclude = [t for t in map(_clean_term, exclude or []) if t]
    sources = sources or ["openalex", "arxiv"]
    oa_e = openalex_expr(groups, mode, exclude)
    ax_e = arxiv_expr(groups, mode, exclude, field)
    expressions: dict[str, str] = {}
    errors: dict[str, str] = {}
    own_bm = bm is None and "springer" in sources
    if own_bm:
        bm = BrowserManager()
    async with _http_client() as client:
        tasks: dict[str, Any] = {}
        if "openalex" in sources:
            expressions["openalex"] = f"{_OA_FIELD[field]}.search:{oa_e}"
            tasks["openalex"] = search_openalex(
                client, None, limit, year_from, oa_only, expr=oa_e, field=field, year_to=year_to,
                min_citations=min_citations, types=types, language=language, sort=sort, page=page,
            )
        if "arxiv" in sources:
            if types and "preprint" not in types:
                errors["arxiv"] = "bỏ qua: arXiv chỉ có preprint, không khớp bộ lọc types"
            else:
                expressions["arxiv"] = ax_e
                tasks["arxiv"] = search_arxiv(client, None, limit, expr=ax_e, year_from=year_from,
                                              year_to=year_to, sort=sort, page=page)
        if "springer" in sources and bm is not None:
            expressions["springer"] = oa_e
            tasks["springer"] = search_springer(bm, oa_e, limit)
        try:
            raw, totals, errs = await _gather(tasks)
        finally:
            if own_bm and bm:
                await bm.close()
    errors.update(errs)
    results = _finalize(raw, groups, sort=sort, year_from=year_from, year_to=year_to,
                        min_citations=min_citations, exclude=exclude, strict=strict, limit=limit)
    return {
        "query": oa_e,
        "keywords": groups,
        "mode": mode,
        "exclude": exclude,
        "field": field,
        "page": page,
        "expressions": expressions,
        "count": len(results),
        "total_available": totals,
        "results": results,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# READ
# ---------------------------------------------------------------------------
EXTRACT_JS = r"""
(maxRefs) => {
  const metas = {};
  document.querySelectorAll('meta[name], meta[property]').forEach(m => {
    const k = (m.getAttribute('name') || m.getAttribute('property') || '').toLowerCase();
    const v = (m.getAttribute('content') || '').trim();
    if (k && v) (metas[k] = metas[k] || []).push(v);
  });
  const clean = s => (s || '').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
  const txt = el => el ? clean(el.innerText) : '';

  // ---- Abstract
  const absSel = ['section[data-title="Abstract"]', '#Abs1-content', 'section#abstract', 'div#abstract',
    '#abstracts', '.abstract.author', 'div.abstract', 'blockquote.abstract', 'section.abstract',
    '.html-abstract', '[class*="abstract" i]'];
  let abstract = '';
  for (const s of absSel) {
    for (const el of document.querySelectorAll(s)) {
      const t = txt(el);
      if (t.length > 100 && t.length < 8000) { abstract = t.replace(/^abstract[:\s]*/i, ''); break; }
    }
    if (abstract) break;
  }

  // ---- Thân bài theo section
  const rootSel = ['.c-article-body', 'div#body', '#bodymatter', '.html-body', 'div.article-section',
    'article .article-body', 'div.ltx_page_content', 'article', 'main', '#content'];
  let root = null;
  for (const s of rootSel) {
    const el = document.querySelector(s);
    if (el && el.innerText.length > 800) { root = el; break; }
  }
  root = root || document.body;
  const skip = 'nav, header, footer, aside, figure, table, .c-article-references, #references, .references, ' +
               '.ref-list, .ltx_bibliography, [data-test="references"], script, style, noscript';
  const sections = [];
  let cur = {heading: 'Front matter', text: []};
  let inRefs = false;
  root.querySelectorAll('h2, h3, h4, p, div.ltx_para').forEach(el => {
    if (el.closest(skip)) return;
    if (el.matches('div.ltx_para') && el.querySelector('p')) return;
    const t = clean(el.innerText);
    if (!t) return;
    if (/^H[234]$/.test(el.tagName)) {
      if (/^(\d+\.?\s*)?(references|bibliography|literature cited)$/i.test(t)) { inRefs = true; return; }
      if (/^(\d+\.?\s*)?(acknowledg|funding|author information|authors and affiliations|ethics|ethical statement|rights and permissions|about this article|additional information|declarations|buy now|access this article|cite this article|share this article|corresponding author|conflict of interest|competing interests|publisher'?s note|contributions|data availability|bookmark|similar content|explore related|search$|navigation$)/i.test(t)) { inRefs = true; return; }
      inRefs = false;
      if (cur.text.length) sections.push(cur);
      cur = {heading: t.slice(0, 200), text: []};
    } else if (!inRefs && t.length > 30) {
      cur.text.push(t);
    }
  });
  if (cur.text.length) sections.push(cur);

  // ---- Tài liệu tham khảo
  const refSel = ['li.c-article-references__item', '[data-test="references"] li', '#references li',
    'ol.references li', '.ref-list li', 'li.ltx_bibitem', '#ref-list li', 'ul.references li', '.html-references li'];
  let refs = [];
  for (const s of refSel) {
    const els = document.querySelectorAll(s);
    if (els.length) { refs = Array.from(els).map(e => clean(e.innerText)).filter(Boolean); break; }
  }

  const pdfLink = Array.from(document.querySelectorAll('a[href]'))
    .map(a => a.href).find(h => /\.pdf($|\?)|\/pdf\//i.test(h)) || null;

  return {
    title: document.title,
    metas,
    abstract,
    sections: sections.map(s => ({heading: s.heading, text: s.text.join('\n\n')})),
    references_total: refs.length,
    references: refs.slice(0, maxRefs),
    pdf_link_guess: pdfLink,
    body_text_len: document.body ? document.body.innerText.length : 0,
    body_sample: document.body ? document.body.innerText.slice(0, 6000) : '',
    final_url: location.href,
  };
}
"""


def _first(metas: dict, *keys: str) -> str | None:
    for k in keys:
        v = metas.get(k)
        if v:
            return v[0]
    return None


MAX_PDF_BYTES = int(os.getenv("PAPER_READER_MAX_PDF_MB", "50")) * 1024 * 1024
DOWNLOAD_BUDGET_S = float(os.getenv("PAPER_READER_DOWNLOAD_BUDGET_S", "45"))


async def _fetch_pdf_bytes(ctx: BrowserContext, url: str, timeout_ms: int = NAV_TIMEOUT_MS) -> dict:
    """Tải file qua context của trình duyệt (dùng chung cookie). Chỉ nhận khi đúng là PDF thật.
    Lỗi mạng / timeout trả về ok=False (không raise) để còn thử link khác."""
    await _throttle(url)
    try:
        resp = await ctx.request.get(url, timeout=timeout_ms, max_redirects=10)
        body = await resp.body()
    except PWError as e:
        return {"ok": False, "url": url, "status": None, "error": f"Lỗi mạng: {str(e).splitlines()[0]}"}
    ctype = resp.headers.get("content-type", "")
    if resp.status >= 400 or (b"%PDF" not in body[:1024]):
        head = body[:4000].decode("utf-8", "ignore")
        blocked = bool(BLOCK_PATTERNS.search(head))
        return {"ok": False, "url": url, "status": resp.status, "content_type": ctype, "blocked": blocked,
                "error": "Bị chặn bởi lớp kiểm tra chống bot (không vượt)." if blocked
                else "Không lấy được file PDF (có thể bị paywall hoặc chặn)."}
    if len(body) > MAX_PDF_BYTES:
        return {"ok": False, "url": url, "status": resp.status,
                "error": f"File PDF quá lớn ({len(body) // 1048576}MB > {MAX_PDF_BYTES // 1048576}MB)."}
    return {"ok": True, "url": url, "final_url": resp.url, "content": body}


async def _fetch_pdf_text(ctx: BrowserContext, url: str, max_chars: int) -> dict:
    """Tải PDF rồi trích văn bản bằng pypdf."""
    from pypdf import PdfReader  # import muộn để không bắt buộc khi chỉ search

    got = await _fetch_pdf_bytes(ctx, url)
    if not got["ok"]:
        return got
    body = got["content"]
    reader = PdfReader(io.BytesIO(body))
    parts, total = [], 0
    for p in reader.pages:
        t = p.extract_text() or ""
        parts.append(t)
        total += len(t)
        if total >= max_chars:
            break
    text = re.sub(r"[ \t]+", " ", "\n".join(parts))
    return {"ok": True, "url": url, "pages": len(reader.pages), "text": text[:max_chars],
            "truncated": total > max_chars}


async def _openalex_work(doi: str) -> dict | None:
    params = {"mailto": OPENALEX_MAILTO} if OPENALEX_MAILTO else {}
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(f"https://api.openalex.org/works/doi:{doi}", params=params)
            return r.json() if r.status_code == 200 else None
    except httpx.HTTPError:
        return None


async def _openalex_oa_by_doi(doi: str, work: dict | None = None) -> list[dict]:
    """Tìm bản open access hợp pháp (repository, preprint) của 1 DOI qua OpenAlex."""
    work = work or await _openalex_work(doi)
    locs = (work or {}).get("locations", [])
    return [
        {"url": l.get("landing_page_url"), "pdf_url": l.get("pdf_url"),
         "version": l.get("version"), "host": (l.get("source") or {}).get("display_name")}
        for l in locs if l.get("is_oa")
    ]


async def _settle(page) -> None:
    """Chờ trang render xong, kể cả các bước chuyển hướng bằng JS (vd. Elsevier linkinghub)."""
    try:
        await page.wait_for_load_state("networkidle", timeout=12000)
    except PWError:
        pass
    for _ in range(3):  # tối đa 3 lần chuyển hướng JS
        if not re.search(r"linkinghub\.elsevier\.com|doi\.org/|/retrieve/pii/", page.url):
            break
        try:
            await page.wait_for_url(lambda u: page.url != u and "linkinghub" not in u, timeout=15000)
            await page.wait_for_load_state("networkidle", timeout=12000)
        except PWError:
            break


def _clip_sections(raw: list[dict], max_chars: int, abstract: str) -> tuple[list[dict], int]:
    """Bỏ section trùng abstract, cắt tổng độ dài theo max_chars. Trả về (sections, tổng ký tự gốc)."""
    raw = [s for s in raw if not (abstract and s["heading"].strip().lower() == "abstract")]
    total = sum(len(s["text"]) for s in raw)
    out, used = [], 0
    for s in raw:
        if used >= max_chars:
            break
        t = s["text"][: max_chars - used]
        used += len(t)
        out.append({"heading": s["heading"], "text": t})
    return out, total


async def read_paper(
    target: str,
    max_chars: int = 60000,
    include_pdf: bool = False,
    max_refs: int = 30,
    bm: BrowserManager | None = None,
) -> dict:
    """Mở 1 paper bằng Chromium headless và trả về nội dung có cấu trúc."""
    url = normalize_target(target)
    own_bm = bm is None
    bm = bm or BrowserManager()
    result: dict[str, Any] = {"input": target, "url": url, "status": "ok"}
    try:
        ctx = await bm.new_context()
    except RuntimeError as e:  # không có trình duyệt -> trả lỗi rõ ràng thay vì crash
        if own_bm:
            await bm.close()
        result.update({"status": "error", "error": str(e)})
        return result
    try:
        # Link PDF trực tiếp -> đọc PDF luôn
        if re.search(r"\.pdf($|\?)", url, re.I) or "arxiv.org/pdf/" in url:
            pdf = await _fetch_pdf_text(ctx, url, max_chars)
            result.update({"status": "ok" if pdf["ok"] else "error", "pdf": pdf})
            return result

        await _throttle(url)
        page = await ctx.new_page()
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except PWError as e:
            if "Download is starting" in str(e):  # URL thực ra là file PDF
                pdf = await _fetch_pdf_text(ctx, url, max_chars)
                result.update({"status": "ok" if pdf["ok"] else "error", "pdf": pdf})
                return result
            raise
        await _settle(page)
        data = await page.evaluate(EXTRACT_JS, max_refs)
        m = data["metas"]
        result["final_url"] = data["final_url"]
        result["http_status"] = resp.status if resp else None

        # Bị chặn bot / CAPTCHA -> báo về, không cố vượt
        if BLOCK_PATTERNS.search(data["title"]) or (
            data["body_text_len"] < 2000 and BLOCK_PATTERNS.search(data["body_sample"])
        ):
            result["status"] = "blocked"
            result["message"] = ("Trang yêu cầu xác minh người dùng / chặn bot. Tool không vượt qua "
                                 "cơ chế này; hãy thử bản open access hoặc nguồn khác.")
            doi = extract_doi(target) or extract_doi(url) or extract_doi(data["final_url"])
            if doi:
                # Vẫn lấy metadata + abstract từ OpenAlex để agent không phải về tay trắng
                work = await _openalex_work(doi)
                if work:
                    result["metadata"] = {
                        "title": work.get("display_name"),
                        "authors": [a["author"]["display_name"] for a in work.get("authorships", [])],
                        "doi": doi,
                        "journal": ((work.get("primary_location") or {}).get("source") or {}).get("display_name"),
                        "date": work.get("publication_date"),
                        "source_of_metadata": "openalex",
                    }
                    result["abstract"] = _openalex_abstract(work.get("abstract_inverted_index"))
                result["oa_alternatives"] = await _openalex_oa_by_doi(doi, work)
            return result

        doi = _first(m, "citation_doi", "dc.identifier", "prism.doi") or extract_doi(data["final_url"]) \
            or extract_doi(url)
        doi = extract_doi(doi) if doi else None
        result["metadata"] = {
            "title": _first(m, "citation_title", "dc.title", "og:title") or data["title"],
            "authors": m.get("citation_author") or m.get("dc.creator") or [],
            "doi": doi,
            "journal": _first(m, "citation_journal_title", "citation_conference_title",
                              "citation_inbook_title", "prism.publicationname"),
            "publisher": _first(m, "citation_publisher", "dc.publisher", "og:site_name"),
            "date": _first(m, "citation_publication_date", "citation_online_date", "citation_date",
                           "dc.date", "prism.publicationdate"),
            "volume": _first(m, "citation_volume"),
            "issue": _first(m, "citation_issue"),
            "pages": "-".join(filter(None, [_first(m, "citation_firstpage"), _first(m, "citation_lastpage")])) or None,
            "keywords": m.get("citation_keywords") or m.get("keywords") or [],
            "pdf_url": _first(m, "citation_pdf_url") or data["pdf_link_guess"],
        }
        abstract = data["abstract"] or _first(m, "citation_abstract", "dc.description", "description", "og:description") or ""

        # Trang thiếu metadata (vd. IEEE Xplore render JS) -> bổ sung từ OpenAlex theo DOI
        work = None
        meta = result["metadata"]
        if doi and (not _first(m, "citation_title") or not meta["authors"] or len(abstract) < 100):
            work = await _openalex_work(doi)
            if work:
                if not _first(m, "citation_title"):
                    meta["title"] = work.get("display_name") or meta["title"]
                if not meta["authors"]:
                    meta["authors"] = [a["author"]["display_name"] for a in work.get("authorships", [])]
                meta["journal"] = meta["journal"] or ((work.get("primary_location") or {}).get("source") or {}).get("display_name")
                meta["date"] = meta["date"] or work.get("publication_date")
                if len(abstract) < 100:
                    abstract = _openalex_abstract(work.get("abstract_inverted_index")) or abstract
                meta["enriched_from"] = "openalex"
        result["abstract"] = abstract

        # Cắt thân bài theo giới hạn ký tự
        sections, body_chars = _clip_sections(data["sections"], max_chars, abstract)
        result["sections"] = sections
        result["full_text_chars"] = body_chars
        result["truncated"] = body_chars > max_chars
        result["references_total"] = data["references_total"]
        result["references"] = data["references"]

        # Nhận diện paywall: có dấu hiệu "mua bài" và thân bài quá ngắn
        paywalled = bool(PAYWALL_PATTERNS.search(data["body_sample"])) and body_chars < 4000
        result["access"] = "abstract_only" if paywalled else ("full_text" if body_chars >= 4000 else "partial")

        # arXiv: trang /abs chỉ có abstract -> thử bản HTML toàn văn /html/<id>
        if result["access"] != "full_text" and "arxiv.org/abs/" in data["final_url"]:
            html_url = data["final_url"].replace("/abs/", "/html/")
            await _throttle(html_url)
            p2 = await ctx.new_page()
            r2 = await p2.goto(html_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            if r2 and r2.ok:
                await _settle(p2)
                d2 = await p2.evaluate(EXTRACT_JS, max_refs)
                secs2, chars2 = _clip_sections(d2["sections"], max_chars, abstract)
                if chars2 > body_chars:
                    result.update(sections=secs2, full_text_chars=chars2, truncated=chars2 > max_chars,
                                  references_total=d2["references_total"], references=d2["references"],
                                  access="full_text" if chars2 >= 4000 else "partial", fulltext_url=html_url)

        # Đọc PDF khi được yêu cầu (include_pdf) hoặc tự động khi HTML không có toàn văn.
        # Bài trả phí sẽ không tải được PDF -> trả lỗi nhẹ, không cố vượt.
        pdf_url = result["metadata"]["pdf_url"]
        if pdf_url and (include_pdf or result["access"] != "full_text"):
            result["pdf"] = await _fetch_pdf_text(ctx, pdf_url, max_chars)
            if result["pdf"].get("ok"):
                result["access"] = "full_text"

        if result["access"] != "full_text" and doi:
            result["oa_alternatives"] = await _openalex_oa_by_doi(doi, work)
            if result["oa_alternatives"]:
                result["hint"] = ("Bài không có toàn văn công khai tại đây. Có bản open access hợp pháp "
                                  "trong 'oa_alternatives' — gọi read lại với pdf_url/url đó.")
        return result
    except Exception as e:  # trả lỗi dạng JSON để agent tự xử lý
        result.update({"status": "error", "error": f"{type(e).__name__}: {e}"})
        return result
    finally:
        await ctx.close()
        if own_bm:
            await bm.close()


async def read_pdf(url: str, max_chars: int = 60000, bm: BrowserManager | None = None) -> dict:
    own_bm = bm is None
    bm = bm or BrowserManager()
    try:
        ctx = await bm.new_context()
    except RuntimeError as e:
        if own_bm:
            await bm.close()
        return {"ok": False, "url": url, "error": str(e)}
    try:
        return await _fetch_pdf_text(ctx, url, max_chars)
    finally:
        await ctx.close()
        if own_bm:
            await bm.close()


# ---------------------------------------------------------------------------
# DOWNLOAD: tải file PDF gốc của bài báo
# ---------------------------------------------------------------------------
def _safe_filename(doi: str | None, title: str | None, url: str) -> str:
    """Tên file ASCII an toàn: ưu tiên DOI, rồi tiêu đề, rồi đoạn cuối URL."""
    base = doi or title or urlparse(url).path.rstrip("/").rsplit("/", 1)[-1] or "paper"
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base.replace("/", "_")).strip("._")[:120] or "paper"
    return base if base.lower().endswith(".pdf") else base + ".pdf"


async def _pdf_candidates(ctx: BrowserContext, url: str, target: str) -> tuple[list[dict], dict]:
    """Liệt kê các link PDF có thể tải (theo thứ tự ưu tiên) + metadata cơ bản."""
    meta: dict[str, Any] = {"doi": extract_doi(target) or extract_doi(url), "title": None}
    cands: list[dict] = []

    if re.search(r"\.pdf($|\?)", url, re.I) or "arxiv.org/pdf/" in url:
        return [{"url": url, "source": "direct"}], meta
    if "arxiv.org/abs/" in url:
        cands.append({"url": url.replace("/abs/", "/pdf/"), "source": "arxiv"})

    # 1) Link PDF do chính nhà xuất bản khai báo trên trang bài báo
    try:
        await _throttle(url)
        page = await ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        if re.search(r"linkinghub\.elsevier\.com|/retrieve/pii/", page.url):
            await _settle(page)  # chỉ chờ khi có chuyển hướng bằng JS; thẻ meta có sẵn ngay khi DOM tải xong
        info = await page.evaluate(
            """() => {
              const m = n => document.querySelector(`meta[name="${n}"]`)?.content || null;
              return {pdf: m('citation_pdf_url'), doi: m('citation_doi') || m('dc.identifier'),
                      title: m('citation_title') || document.title, final: location.href,
                      body: document.body ? document.body.innerText.slice(0, 3000) : ''};
            }"""
        )
        if not BLOCK_PATTERNS.search(info["title"] or "") and not (
            len(info["body"]) < 2000 and BLOCK_PATTERNS.search(info["body"])
        ):
            meta["title"] = info["title"]
            meta["doi"] = meta["doi"] or extract_doi(info["doi"]) or extract_doi(info["final"])
            if info["pdf"]:
                cands.append({"url": info["pdf"], "source": "publisher"})
        else:
            meta["blocked"] = True
    except PWError as e:
        meta["page_error"] = str(e).splitlines()[0]

    # 2) Bản open access hợp pháp (repository, preprint) từ OpenAlex
    if meta["doi"]:
        work = await _openalex_work(meta["doi"])
        if work:
            meta["title"] = meta["title"] or work.get("display_name")
            locs = [work.get("best_oa_location") or {}] + (work.get("locations") or [])
            for loc in locs:
                if loc.get("is_oa") and loc.get("pdf_url"):
                    host = (loc.get("source") or {}).get("display_name") or "open access"
                    cands.append({"url": loc["pdf_url"], "source": f"openalex: {host}",
                                  "version": loc.get("version")})

    seen, uniq = set(), []
    for c in cands:
        if c["url"] not in seen:
            seen.add(c["url"])
            uniq.append(c)
    return uniq, meta


async def download_pdf(target: str, bm: BrowserManager | None = None, link_only: bool = False) -> dict:
    """Tìm và tải file PDF của 1 bài báo (URL / DOI / arXiv id).

    Trả về {"ok": True, "content": bytes, "filename", "pdf_url", "source", "size", ...}
    hoặc {"ok": False, "error", "tried": [...]} — chỉ tải bản công khai, không vượt paywall.
    link_only=True: chỉ tìm link PDF tải được, không trả nội dung file.
    """
    url = normalize_target(target)
    own_bm = bm is None
    bm = bm or BrowserManager()
    try:
        ctx = await bm.new_context()
    except RuntimeError as e:
        if own_bm:
            await bm.close()
        return {"ok": False, "input": target, "error": str(e)}
    tried: list[dict] = []
    deadline = time.monotonic() + DOWNLOAD_BUDGET_S
    try:
        cands, meta = await _pdf_candidates(ctx, url, target)
        for c in cands:
            left = deadline - time.monotonic()
            if left < 5:  # hết ngân sách thời gian (Vercel giới hạn 60s/request)
                tried.append({"url": c["url"], "source": c["source"], "status": None,
                              "error": "Bỏ qua: hết thời gian cho phép."})
                continue
            got = await _fetch_pdf_bytes(ctx, c["url"], timeout_ms=int(min(20, left) * 1000))
            if got["ok"]:
                content = got["content"]
                res = {
                    "ok": True, "input": target, "pdf_url": c["url"], "source": c["source"],
                    "version": c.get("version"), "doi": meta["doi"], "title": meta["title"],
                    "size": len(content), "filename": _safe_filename(meta["doi"], meta["title"], c["url"]),
                    "tried": tried,
                }
                if not link_only:
                    res["content"] = content
                return res
            tried.append({"url": c["url"], "source": c["source"], "status": got.get("status"),
                          "error": got.get("error")})
        # Nguồn open access (OpenAlex) hoặc nguồn trả lỗi kiểu chặn bot -> bài có bản công khai nhưng
        # không tải tự động được; trả link để người dùng tự tải trên trình duyệt thường.
        blocked = [t for t in tried if t.get("status") in (403, 418, 429, 503) or "chống bot" in (t.get("error") or "")]
        oa_links = [t["url"] for t in tried if t["source"].startswith(("openalex", "arxiv", "direct"))]
        if not cands:
            err = ("Trang bài báo chặn truy cập tự động và không tìm thấy bản open access."
                   if meta.get("blocked") else "Không tìm thấy link PDF nào cho bài này.")
        elif blocked or oa_links:
            err = ("Bài có bản PDF công khai nhưng các nguồn đều chặn tải tự động hoặc đang lỗi. "
                   "Tool không vượt lớp chặn — hãy tải tay qua 'manual_links', hoặc dùng /read để đọc nội dung HTML.")
        else:
            err = "Không tìm được bản PDF công khai cho bài này (có thể là bài trả phí)."
        return {"ok": False, "input": target, "doi": meta["doi"], "title": meta["title"], "error": err,
                "manual_links": [t["url"] for t in tried], "tried": tried}
    finally:
        await ctx.close()
        if own_bm:
            await bm.close()


# ---------------------------------------------------------------------------
# Xuất Markdown cho LLM đọc
# ---------------------------------------------------------------------------
def to_markdown(data: dict) -> str:
    if "results" in data:  # kết quả search
        lines = [f"# Kết quả tìm kiếm: {data['query']} ({data['count']} bài)"]
        if data.get("total_available"):
            lines.append(f"Tổng số bài khớp trên từng nguồn: {data['total_available']}")
        lines.append("")
        for i, r in enumerate(data["results"], 1):
            authors = ", ".join((r.get("authors") or [])[:4])
            lines.append(f"## {i}. {r.get('title')}")
            lines.append(f"- Nguồn: {', '.join(r.get('found_in') or [r.get('source')])} | Năm: {r.get('year')} "
                         f"| Loại: {r.get('type')} | Venue: {r.get('venue')}")
            if r.get("matched_keywords") is not None:
                lines.append(f"- Từ khoá khớp: {', '.join(r['matched_keywords']) or '(không có trong tiêu đề/tóm tắt)'}"
                             f" | Điểm liên quan: {r.get('score')}")
            if authors:
                lines.append(f"- Tác giả: {authors}")
            lines.append(f"- DOI: {r.get('doi')} | URL: {r.get('url')} | OA: {r.get('is_oa')} | PDF: {r.get('pdf_url')}")
            if r.get("cited_by") is not None:
                lines.append(f"- Trích dẫn: {r['cited_by']}")
            if r.get("abstract") or r.get("snippet"):
                lines.append(f"\n> {(r.get('abstract') or r.get('snippet'))[:600]}\n")
        if data.get("errors"):
            lines.append(f"\n_Lỗi nguồn: {data['errors']}_")
        return "\n".join(lines)

    md = data.get("metadata") or {}
    lines = [f"# {md.get('title') or data.get('url')}", ""]
    lines.append(f"- Trạng thái: {data.get('status')} | Truy cập: {data.get('access')}")
    for k in ("authors", "journal", "publisher", "date", "doi", "pdf_url"):
        v = md.get(k)
        if v:
            lines.append(f"- {k}: {', '.join(v) if isinstance(v, list) else v}")
    lines.append(f"- URL: {data.get('final_url') or data.get('url')}")
    if data.get("message"):
        lines.append(f"\n**{data['message']}**")
    if data.get("error"):
        lines.append(f"\n**Lỗi:** {data['error']}")
    if data.get("abstract"):
        lines += ["", "## Abstract", data["abstract"]]
    for s in data.get("sections", []):
        lines += ["", f"## {s['heading']}", s["text"]]
    if data.get("pdf", {}).get("ok"):
        lines += ["", f"## Toàn văn từ PDF ({data['pdf']['pages']} trang)", data["pdf"]["text"]]
    if data.get("references"):
        lines += ["", f"## References ({data.get('references_total')} mục, hiển thị {len(data['references'])})"]
        lines += [f"{i}. {r}" for i, r in enumerate(data["references"], 1)]
    if data.get("oa_alternatives"):
        lines += ["", "## Bản open access thay thế"]
        lines += [f"- {a['host']} ({a['version']}): {a['pdf_url'] or a['url']}" for a in data["oa_alternatives"]]
    if data.get("hint"):
        lines.append(f"\n_{data['hint']}_")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Tìm và đọc bài báo khoa học bằng Playwright headless")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="Tìm paper")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--sources", default="openalex,arxiv", help="openalex,arxiv,springer")
    s.add_argument("--year-from", type=int)
    s.add_argument("--oa-only", action="store_true", help="Chỉ lấy bài open access")
    s.add_argument("--year-to", type=int)
    s.add_argument("--sort", choices=SORTS, default="relevance")
    s.add_argument("--min-citations", type=int)

    k = sub.add_parser("keywords", help="Tìm theo danh sách từ khoá (AND/OR, từ đồng nghĩa, loại trừ)")
    k.add_argument("keywords", nargs="+", help='Mỗi tham số là 1 nhóm; đồng nghĩa ngăn bằng "|", vd. "transfer learning|domain adaptation"')
    k.add_argument("--mode", choices=["all", "any"], default="all")
    k.add_argument("--exclude", default="", help="Từ loại trừ, ngăn bằng dấu phẩy")
    k.add_argument("--field", choices=FIELDS, default="title_abstract")
    k.add_argument("--limit", type=int, default=10)
    k.add_argument("--page", type=int, default=1)
    k.add_argument("--sources", default="openalex,arxiv")
    k.add_argument("--year-from", type=int)
    k.add_argument("--year-to", type=int)
    k.add_argument("--oa-only", action="store_true")
    k.add_argument("--min-citations", type=int)
    k.add_argument("--types", default="", help="vd. article,review")
    k.add_argument("--language", help="vd. en")
    k.add_argument("--sort", choices=SORTS, default="relevance")
    k.add_argument("--strict", action="store_true", help="Chỉ giữ bài chứa đủ mọi nhóm từ khoá trong tiêu đề/tóm tắt")

    r = sub.add_parser("read", help="Đọc 1 paper (URL / DOI / arXiv id)")
    r.add_argument("target")
    r.add_argument("--max-chars", type=int, default=60000)
    r.add_argument("--pdf", action="store_true", help="Đọc thêm file PDF nếu truy cập được")
    r.add_argument("--max-refs", type=int, default=30)

    p = sub.add_parser("pdf", help="Đọc 1 file PDF công khai")
    p.add_argument("url")
    p.add_argument("--max-chars", type=int, default=60000)

    d = sub.add_parser("download", help="Tải file PDF của 1 paper (URL / DOI / arXiv id)")
    d.add_argument("target")
    d.add_argument("--out", default=".", help="Thư mục lưu file (mặc định: thư mục hiện tại)")

    for x in (s, k, r, p):
        x.add_argument("--format", choices=["json", "md"], default="json")
    a = ap.parse_args()

    if a.cmd == "download":
        res = asyncio.run(download_pdf(a.target))
        if res.get("ok"):
            os.makedirs(a.out, exist_ok=True)
            path = os.path.join(a.out, res["filename"])
            with open(path, "wb") as f:
                f.write(res.pop("content"))
            res["saved_to"] = os.path.abspath(path)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0 if res.get("ok") else 1)

    if a.cmd == "search":
        data = asyncio.run(search(a.query, a.limit, a.sources.split(","), a.year_from, a.oa_only,
                                  year_to=a.year_to, sort=a.sort, min_citations=a.min_citations))
    elif a.cmd == "keywords":
        data = asyncio.run(search_keywords(
            [kw.split("|") for kw in a.keywords], a.mode, [t for t in a.exclude.split(",") if t], a.field,
            a.limit, a.page, a.sources.split(","), a.year_from, a.year_to, a.oa_only, a.min_citations,
            [t for t in a.types.split(",") if t] or None, a.language, a.sort, a.strict))
    elif a.cmd == "read":
        data = asyncio.run(read_paper(a.target, a.max_chars, a.pdf, a.max_refs))
    else:
        data = asyncio.run(read_pdf(a.url, a.max_chars))
        data.setdefault("status", "ok" if data.get("ok") else "error")

    print(to_markdown(data) if a.format == "md" and a.cmd != "pdf" else
          (data.get("text", "") if a.format == "md" else json.dumps(data, ensure_ascii=False, indent=2)))


if __name__ == "__main__":
    main()
