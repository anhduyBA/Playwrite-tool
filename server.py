"""
server.py — HTTP API cho paper_reader, để n8n (node HTTP Request) hoặc AI agent gọi.

Chạy:  python server.py            (mặc định http://127.0.0.1:8765)
Docs:  http://127.0.0.1:8765/docs
Quản trị: http://127.0.0.1:8765/admin   (cần ADMIN_USERNAME / ADMIN_PASSWORD / SESSION_SECRET)

Xác thực: header  X-API-Key: <key>  — key do admin tạo trên trang /admin
(hoặc key "master" trong biến môi trường PAPER_READER_API_KEY).
Rate limit: số request / giây cho mỗi key, admin chỉnh trên trang /admin.
"""
from __future__ import annotations

import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

try:  # nạp .env khi chạy local (trên Vercel biến môi trường đặt trong dashboard)
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:  # pragma: no cover
    pass

import hmac

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Security
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

import admin
import paper_reader as pr
from admin_store import get_store

MASTER_KEY = os.getenv("PAPER_READER_API_KEY", "")
bm = pr.BrowserManager(headless=True)


def shared_bm() -> pr.BrowserManager | None:
    """Local/Docker: dùng chung 1 trình duyệt cho mọi request.
    Serverless (Vercel): trả None để mỗi request tự mở và đóng trình duyệt riêng, vì
    instance có thể bị đóng băng hoặc đổi event loop giữa các lần gọi."""
    return None if pr.serverless_chromium.is_serverless() else bm


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Trình duyệt được mở lazy ở request đầu tiên cần đến nó (/read, /pdf, search springer),
    # nên server vẫn khởi động được kể cả khi máy chưa có Chromium (vd. trên Vercel).
    yield
    await bm.close()


app = FastAPI(title="Paper Reader", version="1.1", lifespan=lifespan,
              description="Tìm, đọc và tải bài báo khoa học bằng Playwright headless cho AI agent. "
                          "Gửi header `X-API-Key` (bấm **Authorize** để nhập key).")
app.include_router(admin.router)


# ---------------------------------------------------------------------------
# Xác thực API key + rate limit
# ---------------------------------------------------------------------------
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="API key do admin cấp")


async def require_api(request: Request, x_api_key: str | None = Security(api_key_header)) -> dict:
    store = get_store()
    try:
        settings = await store.get_settings()
        if MASTER_KEY and x_api_key and hmac.compare_digest(x_api_key, MASTER_KEY):
            who = {"id": "master", "name": "master (env)", "rps": None}
        elif x_api_key:
            who = await store.lookup_key(x_api_key)
            if not who:
                raise HTTPException(401, "API key không hợp lệ hoặc đã bị khoá.")
        elif settings["require_api_key"]:
            raise HTTPException(401, "Thiếu header X-API-Key. Liên hệ quản trị viên để được cấp key.")
        else:
            who = {"id": "ip:" + admin.client_ip(request), "name": "anonymous", "rps": None}

        limit = int(who.get("rps") or settings["rate_limit_per_second"])
        allowed, count = await store.hit(who["id"], limit, 1)
        request.state.rate = (limit, max(0, limit - count))
        if not allowed:
            raise HTTPException(429, f"Vượt giới hạn {limit} request/giây. Thử lại sau 1 giây.",
                                headers={"Retry-After": "1", "X-RateLimit-Limit": str(limit),
                                         "X-RateLimit-Remaining": "0"})
        if not who["id"].startswith("ip:"):
            await store.count_usage(who["id"])
        return who
    except HTTPException:
        raise
    except Exception as e:  # lỗi kết nối Redis, ...
        raise HTTPException(503, f"Không kiểm tra được API key / rate limit: {type(e).__name__}")


@app.middleware("http")
async def rate_headers(request: Request, call_next):
    resp = await call_next(request)
    rate = getattr(request.state, "rate", None)
    if rate:
        resp.headers["X-RateLimit-Limit"] = str(rate[0])
        resp.headers["X-RateLimit-Remaining"] = str(rate[1])
    return resp


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
SORT_PATTERN = "^(relevance|citations|recent)$"


class SearchReq(BaseModel):
    query: str
    limit: int = Field(10, ge=1, le=50, description="Số kết quả tối đa lấy từ MỖI nguồn")
    sources: list[str] = ["openalex", "arxiv"]
    year_from: int | None = None
    year_to: int | None = None
    oa_only: bool = False
    min_citations: int | None = Field(None, ge=0)
    types: list[str] | None = Field(None, description="Loại bài (OpenAlex): article, review, preprint, "
                                                      "book-chapter, conference-paper…")
    language: str | None = Field(None, description="Mã ngôn ngữ ISO, vd. en")
    sort: str = Field("relevance", pattern=SORT_PATTERN)
    format: str = Field("json", pattern="^(json|md)$")


class KeywordSearchReq(BaseModel):
    keywords: list[str | list[str]] = Field(
        ..., min_length=1, max_length=20,
        description='Mỗi phần tử là 1 từ/cụm từ, hoặc 1 mảng từ đồng nghĩa (OR). '
                    'Vd. ["bearing fault", ["transfer learning", "domain adaptation"]]',
        examples=[["bearing fault diagnosis", ["transfer learning", "domain adaptation"]]],
    )
    mode: str = Field("all", pattern="^(all|any)$", description="all = chứa mọi nhóm (AND); any = ít nhất 1 nhóm (OR)")
    exclude: list[str] = Field([], max_length=20, description="Từ khoá loại trừ (NOT), vd. [\"survey\"]")
    field: str = Field("title_abstract", pattern="^(title|title_abstract|fulltext)$",
                       description="Tìm trong: title | title_abstract | fulltext")
    limit: int = Field(10, ge=1, le=50, description="Tổng số kết quả trả về sau khi gộp các nguồn")
    page: int = Field(1, ge=1, le=50)
    sources: list[str] = ["openalex", "arxiv"]
    year_from: int | None = None
    year_to: int | None = None
    oa_only: bool = False
    min_citations: int | None = Field(None, ge=0)
    types: list[str] | None = None
    language: str | None = None
    sort: str = Field("relevance", pattern=SORT_PATTERN)
    strict: bool = Field(False, description="Chỉ giữ bài có đủ mọi nhóm từ khoá trong tiêu đề/tóm tắt")
    format: str = Field("json", pattern="^(json|md)$")


class ReadReq(BaseModel):
    target: str = Field(..., description="URL, DOI hoặc arXiv id")
    max_chars: int = Field(60000, ge=1000, le=400000)
    include_pdf: bool = False
    max_refs: int = Field(30, ge=0, le=500)
    format: str = Field("json", pattern="^(json|md)$")


class PdfReq(BaseModel):
    url: str
    max_chars: int = Field(60000, ge=1000, le=400000)


class DownloadReq(BaseModel):
    target: str = Field(..., description="URL, DOI hoặc arXiv id")
    link_only: bool = Field(False, description="Chỉ trả link PDF tải được (JSON), không trả file")


class DoiDownloadReq(BaseModel):
    doi: str = Field(..., description="DOI, vd. 10.1038/s41586-021-03819-2 (chấp nhận cả https://doi.org/...)",
                     examples=["10.1038/s41586-021-03819-2"])
    link_only: bool = Field(False, description="Chỉ trả link PDF tải được (JSON), không trả file")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
@app.get("/health")
async def health():
    return {"ok": True, "service": "paper-reader", "browser_mode": bm.mode, "docs": "/docs", "admin": "/admin",
            "endpoints": ["/search", "/search/keywords", "/read", "/pdf", "/download", "/download/doi/{doi}"]}


@app.get("/health/browser", dependencies=[Depends(require_api)])
async def health_browser():
    """Kiểm tra trình duyệt có mở/kết nối được không."""
    t0 = time.monotonic()
    mgr = shared_bm() or pr.BrowserManager()
    try:
        await mgr.start()
        return {"ok": True, "browser_mode": mgr.mode, "startup_seconds": round(time.monotonic() - t0, 2)}
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    finally:
        if mgr is not bm:
            await mgr.close()


@app.post("/search", dependencies=[Depends(require_api)])
async def search(req: SearchReq):
    """Tìm tự do trên OpenAlex, arXiv (và Springer nếu thêm vào sources); kết quả gộp, bỏ trùng, xếp hạng chung."""
    data = await pr.search(req.query, req.limit, req.sources, req.year_from, req.oa_only, bm=shared_bm(),
                           year_to=req.year_to, sort=req.sort, min_citations=req.min_citations,
                           types=req.types, language=req.language)
    return PlainTextResponse(pr.to_markdown(data)) if req.format == "md" else data


@app.post("/search/keywords", dependencies=[Depends(require_api)])
async def search_keywords(req: KeywordSearchReq):
    """Tìm theo danh sách từ khoá: AND/OR, nhóm từ đồng nghĩa, loại trừ, lọc năm/trích dẫn/loại bài, xếp hạng."""
    try:
        data = await pr.search_keywords(
            req.keywords, req.mode, req.exclude, req.field, req.limit, req.page, req.sources, req.year_from,
            req.year_to, req.oa_only, req.min_citations, req.types, req.language, req.sort, req.strict,
            bm=shared_bm(),
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    return PlainTextResponse(pr.to_markdown(data)) if req.format == "md" else data


@app.post("/read", dependencies=[Depends(require_api)])
async def read(req: ReadReq):
    """Mở bài báo bằng trình duyệt headless, trả metadata + abstract + các mục + references."""
    try:
        data = await pr.read_paper(req.target, req.max_chars, req.include_pdf, req.max_refs, bm=shared_bm())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return PlainTextResponse(pr.to_markdown(data)) if req.format == "md" else data


@app.post("/pdf", dependencies=[Depends(require_api)])
async def pdf(req: PdfReq):
    """Tải 1 file PDF công khai và trích văn bản."""
    return await pr.read_pdf(req.url, req.max_chars, bm=shared_bm())


# Vercel giới hạn body response ~4.5MB -> file lớn hơn thì chuyển hướng tới link PDF gốc
VERCEL_MAX_RESPONSE = 4_400_000


async def _download(target: str, link_only: bool):
    try:
        res = await pr.download_pdf(target, bm=shared_bm(), link_only=link_only)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not res.get("ok"):
        return JSONResponse(res, status_code=404)
    if link_only:
        return res
    content = res.pop("content")
    headers = {
        "Content-Disposition": f'attachment; filename="{res["filename"]}"',
        "X-PDF-Source": res["source"].encode("ascii", "ignore").decode(),
        "X-PDF-Url": res["pdf_url"],
    }
    if pr.serverless_chromium.is_serverless() and len(content) > VERCEL_MAX_RESPONSE:
        return RedirectResponse(res["pdf_url"], status_code=307, headers=headers)
    return Response(content, media_type="application/pdf", headers=headers)


@app.post("/download", dependencies=[Depends(require_api)])
async def download(req: DownloadReq):
    """Tìm và tải file PDF của bài báo (URL / DOI / arXiv id). Thành công: trả file application/pdf.
    Không có bản công khai: 404 kèm danh sách link đã thử."""
    return await _download(req.target, req.link_only)


@app.get("/download", dependencies=[Depends(require_api)])
async def download_get(target: str, link_only: bool = False):
    """Như POST /download: /download?target=1706.03762"""
    return await _download(target, link_only)


def _clean_doi(raw: str) -> str:
    doi = re.sub(r"^(doi:|https?://(dx\.)?doi\.org/)", "", raw.strip(), flags=re.I)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise HTTPException(400, f"DOI không hợp lệ: {raw!r}. Ví dụ đúng: 10.1038/s41586-021-03819-2")
    return doi


@app.get("/download/doi/{doi:path}", dependencies=[Depends(require_api)], tags=["download by DOI"])
async def download_by_doi_get(doi: str, link_only: bool = False):
    """Tải PDF theo DOI: `GET /download/doi/10.1038/s41586-021-03819-2`"""
    return await _download(_clean_doi(doi), link_only)


@app.post("/download/doi", dependencies=[Depends(require_api)], tags=["download by DOI"])
async def download_by_doi(req: DoiDownloadReq):
    """Tải PDF theo DOI. Body: `{"doi": "10.1038/s41586-021-03819-2"}`"""
    return await _download(_clean_doi(req.doi), req.link_only)


if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8765")))
