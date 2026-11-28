# Paper Reader: tìm và đọc bài báo khoa học cho AI agent

Tool nhỏ chạy Playwright (Chromium headless) để các AI agent trong pipeline n8n tự tìm, lọc và đọc paper trên Springer, arXiv, IEEE, Elsevier, MDPI…

| Chức năng | Cách làm |
|---|---|
| `search` | OpenAlex API + arXiv API (nhanh, ổn định) và trang tìm kiếm Springer qua Playwright. Gộp kết quả, loại trùng theo DOI/tiêu đề, xếp hạng chung |
| `keywords` | Tìm theo danh sách từ khoá: AND/OR, nhóm từ đồng nghĩa, loại trừ (NOT), tìm trong tiêu đề / tiêu đề + tóm tắt / toàn văn, lọc năm, trích dẫn, loại bài, ngôn ngữ, sắp xếp, phân trang |
| `read` | Mở paper (URL / DOI / arXiv id) bằng Chromium headless, trích metadata (`citation_*`), abstract, các section, references. Không có toàn văn HTML thì tự đọc PDF. Thiếu metadata thì bổ sung từ OpenAlex |
| `pdf` | Tải và trích văn bản 1 file PDF công khai |
| `download` | Tìm và tải **file PDF gốc** của bài báo (URL / DOI / arXiv id): ưu tiên PDF của nhà xuất bản, rồi các bản open access hợp pháp do OpenAlex tìm được |

## Cài đặt (Windows)

```powershell
python -m venv "$env:USERPROFILE\.venvs\paper-reader"
```
```powershell
& "$env:USERPROFILE\.venvs\paper-reader\Scripts\python" -m pip install -r requirements.txt
```
```powershell
& "$env:USERPROFILE\.venvs\paper-reader\Scripts\python" -m playwright install chromium
```

> Đặt venv ở thư mục ngắn như trên. Đường dẫn quá dài có thể làm pip cài hỏng trên Windows (giới hạn MAX_PATH).
>
> Gặp lỗi `Executable doesn't exist ... chrome-headless-shell.exe` thì chạy lại lệnh `playwright install chromium` ở trên, **trên chính terminal sẽ chạy server**.

## Dùng qua CLI

```powershell
python paper_reader.py search "bearing fault diagnosis transfer learning" --limit 10 --year-from 2021 --oa-only --format md
python paper_reader.py search "graph neural network" --sources openalex,arxiv,springer
# Theo từ khoá: mỗi tham số là 1 nhóm, từ đồng nghĩa ngăn bằng "|"
python paper_reader.py keywords "bearing fault" "transfer learning|domain adaptation" --exclude survey,review --year-from 2020 --sort citations --format md
python paper_reader.py read 10.1007/s10462-023-10466-8 --format md
python paper_reader.py read 1706.03762 --max-chars 30000
python paper_reader.py read https://link.springer.com/article/10.1007/xxxx --pdf
python paper_reader.py pdf https://arxiv.org/pdf/1806.01512v1
python paper_reader.py download 10.1038/s41586-021-03819-2 --out ./papers
```

`--format md` trả Markdown để đưa thẳng vào prompt. `json` (mặc định) trả dữ liệu có cấu trúc.

## Dùng qua HTTP API (cho n8n)

```powershell
& "$env:USERPROFILE\.venvs\paper-reader\Scripts\python" server.py
```

Server chạy ở `http://127.0.0.1:8765`, có tài liệu Swagger ở `/docs`.

| Endpoint | Body JSON |
|---|---|
| `POST /search` | `{"query": "...", "limit": 10, "sources": ["openalex","arxiv","springer"], "year_from": 2021, "year_to": 2025, "oa_only": false, "sort": "relevance", "format": "json"}` |
| `POST /search/keywords` | **Tìm theo từ khoá**: `{"keywords": ["bearing fault", ["transfer learning","domain adaptation"]], "exclude": ["survey"], "field": "title_abstract", "mode": "all", "sort": "citations", "limit": 10}`. Chi tiết trong [API_PROMPT.md](API_PROMPT.md) |
| `POST /read` | `{"target": "10.1007/...", "max_chars": 60000, "include_pdf": false, "max_refs": 30, "format": "md"}` |
| `POST /pdf` | `{"url": "https://.../file.pdf", "max_chars": 60000}` |
| `POST /download` | `{"target": "10.1038/s41586-021-03819-2", "link_only": false}` |
| `GET /download?target=...` | Như trên, mở thẳng trên trình duyệt được, ví dụ `/download?target=1706.03762` |
| `POST /download/doi` | **Tải theo DOI**: `{"doi": "10.1038/s41586-021-03819-2", "link_only": false}` (chấp nhận cả `https://doi.org/...`) |
| `GET /download/doi/{doi}` | Ví dụ `/download/doi/10.1038/s41586-021-03819-2` |

Mọi endpoint (trừ `/health`) cần header **`X-API-Key`**. Key do admin tạo ở trang `/admin` (xem mục [Trang quản trị](#trang-quản-trị-admin)). Trên `/docs`, bấm **Authorize** để nhập key.

Mô tả 2 API chính (Search, Download by DOI) dành cho AI agent nằm ở [API_PROMPT.md](API_PROMPT.md), dùng được làm system prompt hoặc tool definition.

**`/download` trả về gì:**

- **Thành công:** trả file `application/pdf` (header `Content-Disposition` có tên file). Header `X-PDF-Source` và `X-PDF-Url` cho biết file lấy từ đâu.
- **`link_only: true`:** chỉ trả JSON gồm `pdf_url`, `source`, `size` và `filename`, không trả nội dung file.
- **Không tải được:** trả `404` kèm JSON, gồm `error` (lý do), `tried` (các link đã thử) và `manual_links` (để tải tay).
- **File lớn hơn khoảng 4,4MB trên Vercel:** do Vercel giới hạn kích thước response, server trả `307` chuyển hướng tới link PDF gốc. Client cần bật tự đi theo redirect.
- **Trong n8n:** ở node HTTP Request, đặt *Response Format* = `File` để nhận file PDF dạng binary.

Thử thật ngày 27/11/2026:

| Bài | Kết quả |
|---|---|
| arXiv, Nature (open access) | ✅ Tải được PDF gốc trong 4–6 giây |
| Springer open access, MDPI, PubMed Central | ⛔ Có bản công khai nhưng nguồn chặn tải tự động (Client Challenge / 403), trả `manual_links` |
| Bài trả phí, Elsevier | ⛔ Không có bản công khai |

Biến môi trường (xem mẫu ở [.env.example](.env.example); chạy local thì chép thành `.env`):

| Biến | Ý nghĩa | Mặc định |
|---|---|---|
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | Tài khoản đăng nhập trang `/admin` | trống (tắt trang admin) |
| `SESSION_SECRET` | Chuỗi bí mật ≥ 32 ký tự để ký cookie đăng nhập | sinh tạm (phiên mất khi restart) |
| `KV_REST_API_URL`, `KV_REST_API_TOKEN` | Upstash Redis: lưu API key, cấu hình, bộ đếm rate limit. **Bắt buộc trên Vercel** | trống (local: `data/store.json`) |
| `PAPER_READER_API_KEY` | Key "master" luôn hợp lệ, không cần tạo trên `/admin` | trống |
| `HOST`, `PORT` | Địa chỉ lắng nghe | `127.0.0.1`, `8765` |
| `PAPER_READER_DELAY` | Số giây tối thiểu giữa 2 request vào cùng 1 domain | `3` |
| `OPENALEX_MAILTO` | Email cho "polite pool" của OpenAlex, request ổn định hơn | trống |
| `BROWSER_WS_ENDPOINT` | URL WebSocket (CDP) của trình duyệt từ xa; đặt thì không cần Chromium cục bộ | trống (dùng Chromium local) |

**n8n chạy trong Docker?** Đặt `HOST=0.0.0.0` khi chạy server và trong n8n gọi `http://host.docker.internal:8765`.

## Trang quản trị (/admin)

Mở `/admin/login`, đăng nhập bằng `ADMIN_USERNAME` / `ADMIN_PASSWORD` cùng mã CAPTCHA trong ảnh.

| Chức năng | Mô tả |
|---|---|
| **Giới hạn request** | Số request tối đa **mỗi giây cho mỗi API key**. Vượt mức, API trả `429` kèm `Retry-After: 1`. Mọi response có header `X-RateLimit-Limit` / `X-RateLimit-Remaining` |
| **Bắt buộc API key** | Bật (mặc định): không có key thì `401`. Tắt: ai cũng gọi được, giới hạn tính theo IP |
| **Tạo API key** | Mỗi bên thứ 3 một key, có thể đặt giới hạn riêng (req/s). Key dạng `pr_…` **chỉ hiện 1 lần**; server chỉ lưu SHA-256 |
| **Khoá / Mở / Xoá key** | Khoá là chặn ngay, không cần deploy lại. Cột "Số request" đếm lượt gọi của từng key |

Bảo mật:
- **Đăng nhập:** thông tin so sánh với biến môi trường bằng thời gian hằng, giới hạn 10 lần thử mỗi 5 phút cho mỗi IP.
- **CAPTCHA:** ảnh SVG tự sinh, mỗi mã dùng được 1 lần và hết hạn sau 5 phút. Đây là CAPTCHA cơ bản, chủ yếu chặn script dò mật khẩu đơn giản.
- **Phiên đăng nhập:** cookie `HttpOnly` + `SameSite=Strict`, ký HMAC và sống 8 giờ. Mọi form có CSRF token.
- **Header bảo mật:** trang admin gửi `Cache-Control: no-store`, `X-Frame-Options: DENY` và CSP chặt.

### Gắn vào n8n

**Cách 1: workflow cố định.** Import file [n8n_workflow_example.json](n8n_workflow_example.json): Manual Trigger → Search → tách từng bài → Read (Markdown) → đưa sang node AI viết bài.

**Cách 2: cho AI Agent tự gọi.** Trong node *AI Agent*, thêm các tool *HTTP Request Tool*:

- `search_papers`: POST `http://127.0.0.1:8765/search`, body `{"query": "{query}", "limit": 8, "oa_only": true, "format": "md"}`
- `read_paper`: POST `http://127.0.0.1:8765/read`, body `{"target": "{doi_or_url}", "max_chars": 40000, "format": "md"}`
- (tuỳ chọn) `find_pdf`: POST `http://127.0.0.1:8765/download`, body `{"target": "{doi_or_url}", "link_only": true}` → trả link PDF tải được

Gợi ý đoạn system prompt cho agent "nghiên cứu viên":

```
Bạn có 2 công cụ: search_papers và read_paper.
1. Dùng search_papers để tìm 5–10 paper liên quan; ưu tiên bài có nhiều trích dẫn, năm gần đây, is_oa = True.
2. Gọi read_paper với DOI hoặc URL của bài chọn đọc.
3. Nếu kết quả có "Trạng thái: blocked" hoặc "Truy cập: abstract_only", KHÔNG cố truy cập lại trang đó.
   Gọi read_paper với link trong mục "Bản open access thay thế" (nếu có), hoặc chỉ dùng abstract.
4. Chỉ trích dẫn nội dung bạn thực sự đọc được; ghi rõ DOI cho mọi trích dẫn.
```

## Đọc kết quả `read`

| Trường | Ý nghĩa |
|---|---|
| `status` | `ok` / `blocked` (trang chặn bot) / `error` |
| `access` | `full_text`: có toàn văn (HTML hoặc PDF); `partial`: chỉ một phần; `abstract_only`: bài trả phí |
| `metadata` | title, authors, doi, journal, publisher, date, pdf_url… |
| `sections` | `[{heading, text}]`, đã bỏ mục rác (Buy Now, Cite this article…) và references |
| `pdf` | Văn bản trích từ PDF (khi HTML không có toàn văn hoặc khi gửi `include_pdf`) |
| `references` | Danh sách tài liệu tham khảo (giới hạn bởi `max_refs`); tổng số ở `references_total` |
| `oa_alternatives` | Bản open access hợp pháp (repository, preprint) do OpenAlex tìm theo DOI |

## Kết quả thử thật (27/11/2026)

| Nguồn | Kết quả |
|---|---|
| Springer, bài OA | ✅ Toàn văn HTML, 169k ký tự, 310 references |
| Springer, bài trả phí | ✅ Metadata + abstract + references, `access=abstract_only` |
| arXiv | ✅ Toàn văn qua bản HTML `/html/<id>`; PDF cũng đọc được |
| IEEE Xplore | ⚠️ Trang render JS nên metadata lấy từ OpenAlex; có trỏ sang bản OA ở repository |
| ScienceDirect (Elsevier) | ⛔ Elsevier chặn truy cập tự động, trả `blocked` kèm metadata từ OpenAlex |
| MDPI | ⛔ Trả 403 cho trình duyệt headless, trả `blocked` |

Với nguồn bị chặn, hãy để agent dùng `search` (OpenAlex có `pdf_url` của bản OA) hoặc `oa_alternatives`.

## Deploy

### Vercel: Chromium headless chạy ngay trong hàm

Hàm Python trên Vercel không có sẵn Chromium, nên tool tự lo phần này (module `serverless_chromium.py`):

1. Khi phát hiện biến `VERCEL`, ở cold start tool tải bản Chromium đóng gói cho serverless của dự án [@sparticuz/chromium](https://github.com/Sparticuz/chromium) (v158, khoảng 78MB, có kiểm tra SHA-256).
2. Giải nén vào `/tmp`: binary Chromium, font, SwiftShader và thư viện hệ thống Amazon Linux 2023.
3. `lib/libatomic.so.1` (lấy từ gói `libatomic` chính thức của Amazon Linux 2023) được kèm theo cho Node driver của Playwright.
4. Mỗi request mở và đóng trình duyệt riêng. Các request sau trên cùng instance không phải tải lại Chromium.

Kết quả thử trong container `amazonlinux:2023` có đặt `VERCEL=1`:

| Thao tác | Thời gian |
|---|---|
| Cold start (tải + giải nén Chromium + đọc bài Springer) | khoảng 23 giây |
| Đọc arXiv / search kèm Springer / đọc PDF | 6 / 4 / 1 giây |
| RAM | khoảng 235MB |

Các bước deploy:

```powershell
npx vercel login
```
```powershell
npx vercel
```

Cấu hình trên Vercel (Project → Settings):

1. **Storage → Create Database → Upstash (Redis) → Connect** vào project `playwrite-tool`. Vercel sẽ tự thêm `KV_REST_API_URL` và `KV_REST_API_TOKEN`. Nên chọn region gần `iad1` (Washington, D.C.) để rate limit nhanh. Thiếu Redis thì API key và cấu hình sẽ **mất** mỗi khi instance khởi động lại.
2. **Environment Variables:** thêm `ADMIN_USERNAME`, `ADMIN_PASSWORD` và `SESSION_SECRET`. Tạo `SESSION_SECRET` bằng `python -c "import secrets; print(secrets.token_hex(32))"`.
3. **Deployments → Redeploy** để biến môi trường mới có hiệu lực.
4. Vào `/admin`, tạo API key cho từng bên thứ 3.

Một số lưu ý:

- `maxDuration` đang đặt 60 giây (xem `vercel.json`). Bài dài kèm PDF có thể vượt mức này; khi đó giảm `max_chars` hoặc bỏ `include_pdf`.
- Chromium serverless (158) cũ hơn bản Playwright 1.65 mong đợi (159) một phiên bản. Đã chạy ổn khi test; nếu sau này lỗi, đổi `SERVERLESS_CHROMIUM_URL` và `SERVERLESS_CHROMIUM_SHA256` sang bản mới hơn.
- Nếu Chromium trong hàm không chạy được, có thể đặt `BROWSER_WS_ENDPOINT` để dùng trình duyệt từ xa (Browserless…). Biến này được ưu tiên hơn Chromium trong hàm.

### Render / Railway / Fly.io (khuyên dùng cho chạy thật)

Dùng `Dockerfile` có sẵn, đã cài Chromium cùng thư viện hệ thống nên chạy đầy đủ mọi chức năng, không cần trình duyệt từ xa:

```powershell
docker build -t paper-reader .
```
```powershell
docker run -p 8765:8765 -e PAPER_READER_API_KEY=doi-key-nay paper-reader
```

### Kiểm tra sau khi deploy

- `GET /health`: server sống, trả về `browser_mode` (`local`, `serverless` hoặc `remote`)
- `GET /health/browser`: thử mở hoặc kết nối trình duyệt; trả 503 kèm lý do nếu không được

## Cấu trúc thư mục

```
paper-reader/
├── paper_reader.py            # lõi + CLI
├── server.py                  # FastAPI (local / Docker; Vercel tự nhận entrypoint này)
├── admin.py                   # trang quản trị HTML (/admin)
├── admin_store.py             # lưu API key / cấu hình / rate limit (Upstash Redis hoặc file JSON)
├── security.py                # session, CAPTCHA, CSRF
├── API_PROMPT.md              # mô tả 2 API (Search, Download by DOI) cho AI agent
├── .env.example               # mẫu biến môi trường
├── serverless_chromium.py     # tải + chạy Chromium trong hàm Vercel
├── lib/libatomic.so.1         # thư viện cho Node driver trên Vercel
├── vercel.json, .vercelignore
├── Dockerfile
├── requirements.txt
└── n8n_workflow_example.json
```

## Giới hạn và nguyên tắc

- Tool **không vượt paywall, không giải CAPTCHA, không giả lập né chống bot**. Gặp chặn thì báo `blocked` để agent chuyển nguồn.
- Mỗi domain được giãn cách 3 giây. Đừng hạ xuống quá thấp vì nhà xuất bản có thể chặn IP.
- Điều khoản của một số nhà xuất bản (Elsevier, Springer Nature…) hạn chế text-and-data-mining và dùng nội dung để huấn luyện AI. Chỉ đọc để tóm tắt, trích dẫn và nghiên cứu. Ưu tiên bài open access và ghi nguồn đầy đủ.
- Cần đọc nhiều bài Elsevier hay Springer một cách chính thống thì dùng API TDM chính thức của họ (Elsevier API, Springer Nature API), đăng ký key miễn phí cho mục đích nghiên cứu.
