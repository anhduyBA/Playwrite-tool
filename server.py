"""
server.py — HTTP API cho paper_reader, để n8n (node HTTP Request) hoặc AI agent gọi.

Chạy:  python server.py            (mặc định http://127.0.0.1:8765)
Docs:  http://127.0.0.1:8765/docs

Bảo vệ bằng API key (tuỳ chọn): đặt biến môi trường PAPER_READER_API_KEY,
khi đó mọi request phải gửi header  X-API-Key: <key>.
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

import paper_reader as pr

API_KEY = os.getenv("PAPER_READER_API_KEY", "")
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


app = FastAPI(title="Paper Reader", version="1.0", lifespan=lifespan,
              description="Tìm & đọc bài báo khoa học bằng Playwright headless cho AI agent")


def check_key(x_api_key: str | None = Header(default=None)) -> None:
    if API_KEY and x_api_key != API_KEY:
        raise HTTPException(401, "Sai hoặc thiếu X-API-Key")


class SearchReq(BaseModel):
    query: str
    limit: int = Field(10, ge=1, le=50)
    sources: list[str] = ["openalex", "arxiv"]
    year_from: int | None = None
    oa_only: bool = False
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


@app.get("/")
@app.get("/health")
async def health():
    return {"ok": True, "service": "paper-reader", "browser_mode": bm.mode,
            "docs": "/docs", "endpoints": ["/search", "/read", "/pdf", "/download"]}


@app.get("/health/browser", dependencies=[Depends(check_key)])
async def health_browser():
    """Kiểm tra trình duyệt có mở/kết nối được không."""
    import time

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


@app.post("/search", dependencies=[Depends(check_key)])
async def search(req: SearchReq):
    data = await pr.search(req.query, req.limit, req.sources, req.year_from, req.oa_only, bm=shared_bm())
    return PlainTextResponse(pr.to_markdown(data)) if req.format == "md" else data


@app.post("/read", dependencies=[Depends(check_key)])
async def read(req: ReadReq):
    try:
        data = await pr.read_paper(req.target, req.max_chars, req.include_pdf, req.max_refs, bm=shared_bm())
    except ValueError as e:
        raise HTTPException(400, str(e))
    return PlainTextResponse(pr.to_markdown(data)) if req.format == "md" else data


@app.post("/pdf", dependencies=[Depends(check_key)])
async def pdf(req: PdfReq):
    return await pr.read_pdf(req.url, req.max_chars, bm=shared_bm())


class DownloadReq(BaseModel):
    target: str = Field(..., description="URL, DOI hoặc arXiv id")
    link_only: bool = Field(False, description="Chỉ trả link PDF tải được (JSON), không trả file")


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
        "X-PDF-Source": res["source"],
        "X-PDF-Url": res["pdf_url"],
    }
    if pr.serverless_chromium.is_serverless() and len(content) > VERCEL_MAX_RESPONSE:
        return RedirectResponse(res["pdf_url"], status_code=307, headers=headers)
    return Response(content, media_type="application/pdf", headers=headers)


@app.post("/download", dependencies=[Depends(check_key)])
async def download(req: DownloadReq):
    """Tìm và tải file PDF của bài báo. Thành công: trả file application/pdf.
    Không có bản công khai: 404 kèm danh sách link đã thử."""
    return await _download(req.target, req.link_only)


@app.get("/download", dependencies=[Depends(check_key)])
async def download_get(target: str, link_only: bool = False):
    """Như POST /download, tiện để mở thẳng trên trình duyệt: /download?target=1706.03762"""
    return await _download(target, link_only)


if __name__ == "__main__":
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8765")))
