# Paper Reader API: mô tả cho AI agent

> Tài liệu này dùng làm **system prompt / tool description** cho AI agent (n8n AI Agent, Claude, GPT…).
> Agent dùng 3 API:
> - **Search**: tìm nhanh bằng một câu tự do.
> - **Search by keywords**: tìm chính xác theo danh sách từ khoá, có từ đồng nghĩa, từ loại trừ và bộ lọc. **Nên dùng API này khi viết bài.**
> - **Download by DOI**: tải file PDF.

## Thông tin chung

| Mục | Giá trị |
|---|---|
| Base URL | `https://playwrite-tool.vercel.app` |
| Xác thực | Header `X-API-Key: <API_KEY>` (bắt buộc ở mọi request) |
| Định dạng gửi | `Content-Type: application/json` |
| Giới hạn | N request/giây cho mỗi key (do admin cấu hình). Vượt mức → `429` |
| Thời gian | Thường 3–15 giây/request; tối đa 60 giây. Đặt timeout client ≥ 90 giây |

Mã lỗi chung:

| HTTP | Ý nghĩa | Agent nên làm gì |
|---|---|---|
| `401` | Thiếu hoặc sai API key, hoặc key đã bị khoá | Dừng lại, báo người dùng kiểm tra key. Không thử lại |
| `429` | Vượt giới hạn request/giây | Chờ theo header `Retry-After` (giây) rồi thử lại, tối đa 3 lần |
| `400` | Dữ liệu gửi lên sai (ví dụ DOI sai định dạng) | Sửa input, không gửi lại y nguyên |
| `5xx` | Lỗi server hoặc quá thời gian | Thử lại 1 lần sau 5 giây |

---

## API 1: Search (tìm bài báo)

`POST /search`

Tìm bài báo khoa học trên OpenAlex và arXiv, có thể thêm Springer. Tool gộp kết quả các nguồn, bỏ bài trùng theo DOI hoặc tiêu đề, rồi xếp hạng chung theo mức độ liên quan.

### Request body

| Trường | Kiểu | Bắt buộc | Mặc định | Mô tả |
|---|---|---|---|---|
| `query` | string | ✅ | | Câu tìm kiếm, **nên viết bằng tiếng Anh** (ví dụ `"bearing fault diagnosis transfer learning"`) |
| `limit` | int (1–50) | | `10` | Số kết quả tối đa lấy từ **mỗi nguồn** |
| `sources` | string[] | | `["openalex","arxiv"]` | Nguồn: `openalex`, `arxiv`, `springer` (Springer chậm hơn vì dùng trình duyệt) |
| `year_from` / `year_to` | int | | | Khoảng năm xuất bản |
| `oa_only` | bool | | `false` | `true` = chỉ lấy bài open access (nên bật nếu định tải PDF) |
| `min_citations` | int | | | Số trích dẫn tối thiểu |
| `types` | string[] | | | Loại bài, ví dụ `["article","review"]`. Xem bảng ở API 2 |
| `language` | string | | | Mã ngôn ngữ, ví dụ `"en"` |
| `sort` | string | | `"relevance"` | `relevance` (liên quan), `citations` (trích dẫn nhiều nhất), `recent` (mới nhất) |
| `format` | `"json"` \| `"md"` | | `"json"` | `md` trả Markdown gọn để đọc; `json` trả dữ liệu có cấu trúc |

### Ví dụ

```http
POST /search
X-API-Key: <API_KEY>
Content-Type: application/json

{"query": "vision transformer remote sensing", "limit": 5, "year_from": 2021, "oa_only": true}
```

### Response `200` (format = json)

Đây là ví dụ minh hoạ cấu trúc dữ liệu; giá trị thực tế sẽ khác.

```json
{
  "query": "vision transformer remote sensing",
  "count": 8,
  "results": [
    {
      "source": "openalex",
      "title": "Vision Transformers for Remote Sensing Image Classification",
      "authors": ["Yakoub Bazi", "Laila Bashmal", "..."],
      "year": 2021,
      "venue": "Remote Sensing",
      "publisher": "MDPI",
      "doi": "10.3390/rs13030516",
      "url": "https://doi.org/10.3390/rs13030516",
      "is_oa": true,
      "pdf_url": "https://www.mdpi.com/2072-4292/13/3/516/pdf",
      "cited_by": 750,
      "abstract": "..."
    }
  ],
  "errors": {}
}
```

- **`doi`:** dùng làm đầu vào cho API 3. Có thể `null` (thường gặp với bài arXiv); khi đó lấy `url`.
- **`is_oa`:** `true` nghĩa là bài có bản open access, khả năng tải được PDF cao.
- **`cited_by`:** số lượt trích dẫn, dùng để xếp mức độ quan trọng. Nguồn arXiv không có trường này.
- **`errors`:** nguồn nào lỗi sẽ được liệt kê ở đây. Kết quả của các nguồn còn lại vẫn dùng được.
- **`found_in`:** các nguồn có bài này. Ví dụ `["openalex","arxiv"]` là bài có cả bản chính thức lẫn preprint.
- **`score`:** điểm liên quan do tool tính. Điểm cao hơn khi từ khoá nằm trong tiêu đề, khi khớp đủ các từ khoá, khi bài đứng đầu ở nguồn gốc, và có cộng nhẹ theo số trích dẫn.
- **`total_available`:** tổng số bài khớp trên từng nguồn, dùng để biết chủ đề rộng hay hẹp.

---

## API 2: Search by keywords (tìm theo từ khoá)

`POST /search/keywords`

Dùng khi đã biết các khái niệm chính cần tìm. Mỗi phần tử trong `keywords` là một **nhóm**:
- Phần tử là chuỗi: một từ hoặc cụm từ, ví dụ `"bearing fault"`. Cụm từ được tìm nguyên cụm.
- Phần tử là mảng: các **từ đồng nghĩa**, bài chỉ cần chứa một trong số đó, ví dụ `["transfer learning", "domain adaptation"]`.

Với `mode = "all"`, bài phải khớp **mọi nhóm**. Ví dụ trên tương đương:
`"bearing fault" AND ("transfer learning" OR "domain adaptation")`

Mặc định tool chỉ tìm trong tiêu đề và tóm tắt, nên kết quả bám chủ đề hơn API 1. Tool tự bỏ các bản ghi không phải bài báo (dataset, erratum, phần mềm…) và bản ghi có ngày xuất bản ở tương lai.

### Request body

| Trường | Kiểu | Bắt buộc | Mặc định | Mô tả |
|---|---|---|---|---|
| `keywords` | (string \| string[])[] | ✅ | | 1–20 nhóm từ khoá tiếng Anh, như mô tả ở trên |
| `mode` | `"all"` \| `"any"` | | `"all"` | `all` = chứa mọi nhóm (AND); `any` = chứa ít nhất 1 nhóm (OR) |
| `exclude` | string[] | | `[]` | Từ khoá loại trừ. Ví dụ `["survey","review"]` để bỏ bài tổng quan |
| `field` | string | | `"title_abstract"` | Phạm vi tìm: `title` (chỉ tiêu đề, chặt nhất), `title_abstract`, `fulltext` (toàn văn, rộng và dễ lạc đề) |
| `limit` | int (1–50) | | `10` | **Tổng** số kết quả trả về sau khi gộp các nguồn |
| `page` | int (1–50) | | `1` | Trang kết quả. Tăng lên để lấy thêm bài |
| `sources` | string[] | | `["openalex","arxiv"]` | `openalex`, `arxiv`, `springer` |
| `year_from` / `year_to` | int | | | Khoảng năm xuất bản |
| `oa_only` | bool | | `false` | Chỉ lấy bài open access |
| `min_citations` | int | | | Số trích dẫn tối thiểu. Bài chỉ có trên arXiv không có số trích dẫn nên sẽ bị loại |
| `types` | string[] | | | Loại bài: `article`, `review`, `preprint`, `book-chapter`, `conference-paper`, `dissertation`… Nếu không có `preprint` thì nguồn arXiv bị bỏ qua |
| `language` | string | | | Ví dụ `"en"` |
| `sort` | string | | `"relevance"` | `relevance`, `citations`, `recent` |
| `strict` | bool | | `false` | `true`: chỉ giữ bài mà tiêu đề hoặc tóm tắt chứa đủ mọi nhóm từ khoá |
| `format` | `"json"` \| `"md"` | | `"json"` | |

### Ví dụ

```http
POST /search/keywords
X-API-Key: <API_KEY>
Content-Type: application/json

{
  "keywords": ["bearing fault diagnosis", ["transfer learning", "domain adaptation"]],
  "exclude": ["survey", "review"],
  "year_from": 2020,
  "language": "en",
  "sort": "relevance",
  "limit": 10
}
```

Một số cách dùng hay gặp:
- **Tìm bài kinh điển của chủ đề:** `"sort": "citations"`, kèm `"min_citations": 100`.
- **Tìm công trình mới nhất (related work):** `"sort": "recent"`, kèm `"year_from": <năm hiện tại - 2>`.
- **Tìm bài tổng quan (survey):** thêm nhóm `["survey","review"]` vào `keywords`, hoặc dùng `"types": ["review"]`.
- **Kết quả quá ít:** chuyển `mode` sang `"any"`, thêm từ đồng nghĩa vào nhóm, hoặc dùng `"field": "fulltext"`.
- **Kết quả lạc đề:** dùng `"field": "title"` hoặc `"strict": true`.

### Response `200`

Giống API 1, thêm các trường sau:

```json
{
  "query": "(\"bearing fault diagnosis\" AND (\"transfer learning\" OR \"domain adaptation\")) NOT survey NOT review",
  "keywords": [["bearing fault diagnosis"], ["transfer learning", "domain adaptation"]],
  "mode": "all",
  "page": 1,
  "expressions": {"openalex": "title_and_abstract.search:...", "arxiv": "(ti:... OR abs:...) AND ..."},
  "count": 10,
  "total_available": {"openalex": 1083, "arxiv": 14},
  "results": [
    {
      "title": "...",
      "year": 2021,
      "type": "article",
      "doi": "10.xxxx/yyyy",
      "cited_by": 155,
      "found_in": ["openalex"],
      "matched_keywords": ["bearing fault diagnosis", "domain adaptation"],
      "score": 12.6
    }
  ],
  "errors": {}
}
```

- **`matched_keywords`:** nhóm từ khoá nào thực sự xuất hiện trong tiêu đề hoặc tóm tắt (ghi từ đồng nghĩa đã khớp). Nếu thiếu một nhóm, có thể nhóm đó chỉ xuất hiện trong toàn văn.
- **`expressions`:** câu truy vấn thực tế đã gửi tới từng nguồn, dùng để kiểm tra khi kết quả lạ.

---

## API 3: Download by DOI (tải file PDF)

`POST /download/doi` (hoặc `GET /download/doi/{doi}`)

Tìm và tải **file PDF gốc** của bài báo theo DOI. Tool thử lần lượt:
1. PDF của nhà xuất bản;
2. các bản open access hợp pháp (kho lưu trữ của trường, preprint) mà OpenAlex tìm được.

Tool **không vượt paywall hay cơ chế chống bot**.

### Request body

| Trường | Kiểu | Bắt buộc | Mặc định | Mô tả |
|---|---|---|---|---|
| `doi` | string | ✅ | | DOI, ví dụ `10.1038/s41586-021-03819-2`. Chấp nhận cả `https://doi.org/...` và `doi:...` |
| `link_only` | bool | | `false` | `true`: chỉ trả JSON chứa link PDF tải được, **không** trả file. Agent không xử lý được file nhị phân thì nên dùng `true` |

### Ví dụ

```http
POST /download/doi
X-API-Key: <API_KEY>
Content-Type: application/json

{"doi": "10.1038/s41586-021-03819-2", "link_only": true}
```

```http
GET /download/doi/10.1038/s41586-021-03819-2
X-API-Key: <API_KEY>
```

### Response thành công

**`link_only = false`:** `200`, `Content-Type: application/pdf`, body là file PDF.
- `Content-Disposition: attachment; filename="10.1038_s41586-021-03819-2.pdf"`
- `X-PDF-Source`: nguồn của file (`publisher`, `arxiv`, `openalex: <tên kho>`)
- `X-PDF-Url`: link gốc của file
- File lớn hơn khoảng 4,4MB: server trả `307` chuyển hướng tới `X-PDF-Url`. Client cần bật tự đi theo redirect

**`link_only = true`:** `200` JSON:

```json
{
  "ok": true,
  "doi": "10.1038/s41586-021-03819-2",
  "title": "Highly accurate protein structure prediction with AlphaFold",
  "pdf_url": "https://www.nature.com/articles/s41586-021-03819-2.pdf",
  "source": "publisher",
  "version": null,
  "size": 3651992,
  "filename": "10.1038_s41586-021-03819-2.pdf",
  "tried": []
}
```

### Response không tải được: `404` JSON

```json
{
  "ok": false,
  "doi": "10.3390/s23052500",
  "title": "...",
  "error": "Bài có bản PDF công khai nhưng các nguồn đều chặn tải tự động hoặc đang lỗi. ...",
  "manual_links": ["https://www.mdpi.com/...pdf", "https://pmc.ncbi.nlm.nih.gov/...pdf"],
  "tried": [{"url": "...", "source": "openalex: Sensors", "status": 403, "error": "..."}]
}
```

Có 3 trường hợp `404`:
- **Bài trả phí, không có bản công khai:** `manual_links` rỗng hoặc chỉ có link của nhà xuất bản.
- **Có bản công khai nhưng nguồn chặn tải tự động:** thường gặp với Springer, MDPI, PubMed Central. `manual_links` chứa link để người dùng tự tải trên trình duyệt.
- **Không tìm thấy link PDF nào.**

---

## Quy trình khuyến nghị cho agent

1. Tách chủ đề thành 2–4 khái niệm chính, kèm từ đồng nghĩa tiếng Anh. Gọi **Search by keywords**. Bật `oa_only: true` nếu mục tiêu là tải PDF.
   Chỉ dùng **Search** (câu tự do) khi chưa rõ chủ đề và cần dò rộng.
2. Chọn bài liên quan nhất: ưu tiên `matched_keywords` đủ các nhóm, đúng chủ đề, năm gần đây, `cited_by` cao và `is_oa = true`.
3. Với mỗi bài đã chọn có `doi`, gọi **Download by DOI**. Gọi **tuần tự** từng bài, không gọi song song, để không vượt rate limit.
4. Nếu nhận `404`:
   - **không** thử lại cùng DOI;
   - báo cho người dùng `error` và `manual_links`;
   - chuyển sang bài tiếp theo.
5. Khi trích dẫn, luôn ghi **DOI** và **tiêu đề**. Chỉ dùng thông tin thực sự có trong kết quả API, không tự bịa DOI, tác giả hay số liệu.

## Mẫu tool definition (JSON Schema)

```json
[
  {
    "name": "search_papers",
    "description": "Tìm bài báo khoa học (OpenAlex, arXiv, Springer). Trả danh sách có title, authors, year, doi, is_oa, pdf_url, cited_by, abstract.",
    "input_schema": {
      "type": "object",
      "properties": {
        "query": {"type": "string", "description": "Từ khoá tiếng Anh"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        "year_from": {"type": "integer"},
        "oa_only": {"type": "boolean", "default": false},
        "sources": {"type": "array", "items": {"type": "string", "enum": ["openalex", "arxiv", "springer"]}}
      },
      "required": ["query"]
    }
  },
  {
    "name": "search_papers_by_keywords",
    "description": "Tìm bài báo khoa học theo danh sách từ khoá (POST /search/keywords). Mỗi phần tử của keywords là 1 cụm từ hoặc 1 mảng từ đồng nghĩa. mode=all nghĩa là phải khớp mọi nhóm. Trả danh sách đã gộp, bỏ trùng và xếp hạng, kèm matched_keywords và score.",
    "input_schema": {
      "type": "object",
      "properties": {
        "keywords": {
          "type": "array",
          "items": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
          "description": "Ví dụ [\"bearing fault diagnosis\", [\"transfer learning\", \"domain adaptation\"]]"
        },
        "mode": {"type": "string", "enum": ["all", "any"], "default": "all"},
        "exclude": {"type": "array", "items": {"type": "string"}},
        "field": {"type": "string", "enum": ["title", "title_abstract", "fulltext"], "default": "title_abstract"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        "page": {"type": "integer", "minimum": 1, "default": 1},
        "year_from": {"type": "integer"},
        "year_to": {"type": "integer"},
        "oa_only": {"type": "boolean", "default": false},
        "min_citations": {"type": "integer"},
        "types": {"type": "array", "items": {"type": "string"}},
        "language": {"type": "string"},
        "sort": {"type": "string", "enum": ["relevance", "citations", "recent"], "default": "relevance"},
        "strict": {"type": "boolean", "default": false}
      },
      "required": ["keywords"]
    }
  },
  {
    "name": "download_paper_by_doi",
    "description": "Tìm link/tải file PDF hợp pháp của bài báo theo DOI. 404 nghĩa là không tải tự động được; khi đó báo manual_links cho người dùng.",
    "input_schema": {
      "type": "object",
      "properties": {
        "doi": {"type": "string", "description": "DOI dạng 10.xxxx/yyyy"},
        "link_only": {"type": "boolean", "default": true}
      },
      "required": ["doi"]
    }
  }
]
```
