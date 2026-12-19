# HUST Search Engine

Công cụ tìm kiếm chuyên biệt cho `hust.edu.vn` và toàn bộ tên miền con (`*.hust.edu.vn`), kết hợp thu thập dữ liệu web/tài liệu đính kèm (`Scrapy` + `Playwright` + `Apache Tika`), xử lý ngôn ngữ tiếng Việt (`PyVi` + `Gensim`), lưu trữ trạng thái & đồ thị liên kết (`PostgreSQL`) và lập chỉ mục/truy hồi BM25 3 phần (`Java 21` + `Spring Boot` + `Apache Lucene 10.1.0`).

---

## 1. Kiến trúc hệ thống

Hệ thống vận hành gồm 4 dịch vụ Docker Compose:

| Dịch vụ | Công nghệ | Vai trò chính |
| :--- | :--- | :--- |
| `postgres` | PostgreSQL 16 | Lưu tài liệu thu thập, hàng đợi đồng bộ (`sync_status`), lịch sử phiên crawl và đồ thị liên kết `document_links`. |
| `tika` | Apache Tika 3.4.0 | Trích xuất văn bản và metadata từ tệp đính kèm (`pdf`, `docx`, `doc`, `xlsx`, `pptx`, `txt`). |
| `crawler-nlp` | Python 3.12, Scrapy, Playwright, PyVi, Gensim, FastAPI, APScheduler | Thu thập dữ liệu web/liên kết, lọc boilerplate, tách từ tiếng Việt (`POST /tokenize`), đồng bộ lô sang `search-service` và sinh từ điển đồng nghĩa. |
| `search-service` | Java 21, Spring Boot 3.4, Apache Lucene 10.1.0, Web UI tĩnh | Đánh chỉ mục BM25 3 phần, mở rộng đồng nghĩa tại query-time, PRF 2 bước qua `TermVectors`, highlight `<mark>` an toàn XSS và phục vụ Web UI. |

### Cấu trúc tìm kiếm 3 phần & Tách từ tiếng Việt
- Chuẩn tách từ cố định giữa lúc lập chỉ mục và lúc truy vấn: **`NFC -> lowercase -> ViTokenizer.tokenize()`**, kèm ánh xạ tường minh `đ/Đ -> d/D` khi tạo bản không dấu.
- Chỉ mục Lucene đánh trọng số BM25 trên 3 phần (có dấu và không dấu):
  - **Phần 1 — Tiêu đề**: `title` (`^3.0`), `title_ascii` (`^1.2`)
  - **Phần 2 — Nội dung giới thiệu** (*meta description/sapo + văn bản liên kết trỏ tới đã lọc nhiễu*): `intro` (`^1.8`), `intro_ascii` (`^0.7`)
  - **Phần 3 — Nội dung văn bản**: `content` (`^1.0`, lưu `TermVectors` phục vụ PRF), `content_ascii` (`^0.4`)
- Mở rộng truy vấn: `SynonymGraphFilter` tại query-time (`SHOULD^0.5`) và PRF 2 bước (`K=5`, `M=5`, `beta=0.35`).

---

## 2. Cấu trúc thư mục

```text
.
├── crawler-nlp/                 # Dịch vụ Python: spider, Tika client, PyVi /tokenize, crawl_sync, ingest_json, build_synonyms
├── search-service/              # Dịch vụ Java 21 + Spring Boot + Lucene 10.1.0 + giao diện Web UI (src/main/resources/static/)
├── infra/postgres/init/         # Schema khởi tạo PostgreSQL (01-schema.sql)
├── evaluation/                  # Bộ chuẩn đánh giá IR (25 truy vấn, 396 qrels, metrics.py, run_eval.py)
├── docs/adr/                    # Hồ sơ Quyết định Kiến trúc (ADR-0001, ADR-0002)
├── docker-compose.yml           # Điều phối 4 dịch vụ và Docker volumes
├── .env.example                 # Mẫu biến môi trường
├── AGENTS.md                    # Quy chuẩn làm việc cho agent
└── GLOSSARY.md                  # Bảng thuật ngữ miền chuẩn
```

---

## 3. Khởi chạy nhanh bằng Docker Compose

1. Tạo file `.env` từ mẫu nếu chưa có:
   ```powershell
   Copy-Item .env.example .env
   ```
   *(Cổng mặc định trong `.env.example`: `SEARCH_SERVICE_PORT=8080`, `CRAWLER_NLP_PORT=8000`, `TIKA_PORT=9998`, `POSTGRES_PORT=5432`. Nếu cổng `8080` trên máy đang bận, đổi `SEARCH_SERVICE_PORT` trong `.env`, ví dụ `18080`.)*

2. Build và khởi chạy toàn bộ stack:
   ```powershell
   docker compose up -d --build
   docker compose ps
   ```

3. Kiểm tra dịch vụ sẵn sàng (thay `<PORT>` theo `SEARCH_SERVICE_PORT` trong `.env`):
   ```powershell
   Invoke-RestMethod http://localhost:8080/api/health
   ```
   Truy cập giao diện tìm kiếm Web UI tại `http://localhost:<PORT>/`.

---

## 4. Hướng dẫn thu thập & nạp dữ liệu

### 4.1. Chạy crawl trực tiếp từ web (`crawler_nlp.run_crawl`)

Chạy một chu kỳ thu thập tăng trưởng (`Scrapy/Playwright -> Tika -> PostgreSQL -> search-service`) trong container `crawler-nlp`:

```powershell
# Chạy với cấu hình mặc định trong .env (MAX_PAGES=5000, MAX_DEPTH=4)
docker compose exec crawler-nlp python -m crawler_nlp.run_crawl

# Hoặc chạy thử / giới hạn số trang và URL hạt giống
docker compose exec crawler-nlp python -m crawler_nlp.run_crawl `
  --max-pages 50 `
  --max-depth 2 `
  --seeds https://hust.edu.vn/ `
  --seeds https://soict.hust.edu.vn/
```

Các cờ CLI chính của `crawler_nlp.run_crawl`:
- `--max-pages <N>`, `--max-depth <D>`: ghi đè `MAX_PAGES`, `MAX_DEPTH` cho chu kỳ hiện tại.
- `--seeds <URL>`: truyền URL hạt giống (lặp lại cờ hoặc phân cách bằng dấu phẩy; mặc định dùng `https://hust.edu.vn/`, `https://soict.hust.edu.vn/`, `https://ts.hust.edu.vn/`, `https://sv-ctt.hust.edu.vn/`).
- `--sync` *(mặc định)*: lưu PostgreSQL và đồng bộ lô (`<= 100` tài liệu/lô) sang `search-service`.
- `--db-only`: chỉ lưu vào PostgreSQL (`sync_status = 'PENDING_UPSERT'`), chưa đẩy sang Lucene.
- `--no-playwright`: tắt render Playwright cho SPA / trang HTML mỏng.
- `--search-url`, `--tika-url`, `--api-key`: ghi đè URL dịch vụ đích và khóa nội bộ `X-Internal-Api-Key`.

Nếu chạy từ `.venv` trên máy host (thay `<PORT>` theo `SEARCH_SERVICE_PORT`):
```powershell
crawler-nlp\.venv\Scripts\python.exe -m crawler_nlp.run_crawl `
  --max-pages 50 --max-depth 2 `
  --search-url http://localhost:<PORT> `
  --tika-url http://localhost:9998
```

### 4.2. Bật lịch crawl tự động (`APScheduler`)

Mặc định trong `crawler-nlp/src/crawler_nlp/config.py`, `ENABLE_SCHEDULER=false`. Để FastAPI tự động chạy crawl định kỳ theo chu kỳ:
1. Thêm biến môi trường cho service `crawler-nlp` trong `docker-compose.yml`:
   - `ENABLE_SCHEDULER=true`
   - `CRAWL_INTERVAL_MINUTES=360` *(mặc định 360 phút)*
   - `CRAWL_SEED_URLS=...` *(tùy chọn)*
2. Khởi động lại container:
   ```powershell
   docker compose up -d crawler-nlp
   ```

### 4.3. Nạp dữ liệu từ tệp JSON có sẵn (`crawler_nlp.ingest_json`)

Dùng để nạp bộ dữ liệu đã trích xuất sẵn (ví dụ `all_extracted_results.json` kèm trường `olinks`):

```powershell
# Copy tệp JSON vào container và nạp + đồng bộ sang Lucene
docker compose cp all_extracted_results.json crawler-nlp:/tmp/all_extracted_results.json
docker compose exec crawler-nlp python -m crawler_nlp.ingest_json `
  --input /tmp/all_extracted_results.json --sync
```

Các chế độ của `crawler_nlp.ingest_json`: `--sync` (mặc định khi truyền `--input`), `--db-only`, hoặc `--sync-only` (chỉ đẩy tiếp các bản ghi `PENDING_UPSERT`/`FAILED` từ PostgreSQL sang Lucene).

### 4.4. Sinh và nạp nóng từ điển đồng nghĩa

```powershell
docker compose exec crawler-nlp python -m crawler_nlp.build_synonyms --output /shared/synonyms/synonyms.txt
Invoke-RestMethod -Method Post `
  -Uri "http://localhost:<PORT>/internal/synonyms/reload" `
  -Headers @{ "X-Internal-Api-Key" = "changeme_internal_api_key" }
```

---

## 5. Dữ liệu được lưu vào đâu?

Hệ thống **không xuất dữ liệu crawl ra các tệp Markdown hay HTML rời trên máy host**; toàn bộ dữ liệu được lưu trong các Docker volumes:

| Kho lưu trữ | Docker Volume / Đường dẫn | Dữ liệu lưu trữ |
| :--- | :--- | :--- |
| **PostgreSQL** (`postgres`) | `postgres_data` → `/var/lib/postgresql/data` | • **`crawled_documents`**: `doc_id`, `canonical_url`, `subdomain`, `doc_type`, `title_raw`, `intro_raw`, `intro_segmented`, `inlink_text_raw`, `structured_search_text`, `content_raw`, `content_segmented`, `etag`, `last_modified`, `content_hash`, `sync_status`, `published_at`, `crawled_at`.<br>• **`document_links`**: đồ thị liên kết (`source_doc_id`, `target_doc_id`, `target_url`, `anchor_text`, `extended_text`).<br>• **`crawl_runs`**: nhật ký từng phiên crawl (`run_id`, `status`, `pages_crawled`, `docs_upserted`, `docs_deleted`, `errors_count`). |
| **Chỉ mục Lucene 10** (`search-service`) | `lucene_data` → `/data/lucene-index` *(local: `./data/lucene-index`)* | Chỉ mục tìm kiếm 3 phần (`title*`, `intro*`, `content*` kèm `TermVectors`), facet (`subdomain`, `doc_type`) và trường ngày (`published_at`, `crawled_at`). |
| **Từ điển đồng nghĩa** | `synonyms_data` → `/shared/synonyms/synonyms.txt` | Tập quy tắc định dạng Solr do `build_synonyms` sinh từ dữ liệu PostgreSQL và được `search-service` nạp vào bộ nhớ. |

**Lưu ý về tệp đính kèm (`PDF`, `DOCX`, `DOC`, `XLSX`, `PPTX`):** Crawler tải nhị phân trong bộ nhớ, gửi qua Apache Tika để trích xuất nội dung/metadata rồi chỉ lưu văn bản và metadata vào PostgreSQL + Lucene, không lưu tệp nhị phân gốc trên ổ đĩa.

Kiểm tra nhanh dữ liệu trong PostgreSQL:
```powershell
docker compose exec postgres psql -U hust_search -d hust_search -c `
  "SELECT COUNT(*) AS docs, COUNT(*) FILTER (WHERE sync_status='SYNCED') AS synced FROM crawled_documents; SELECT COUNT(*) AS links FROM document_links; SELECT run_id, status, pages_crawled, docs_upserted, started_at FROM crawl_runs ORDER BY started_at DESC LIMIT 5;"
```

---

## 6. Các API chính

### Public API (`search-service`)
- `GET /api/search`: tìm kiếm đa trường BM25.
  - Tham số: `q`, `subdomain`, `docType`, `fromDate`, `toDate`, `page` (mặc định `0`), `size` (mặc định `10`, tối đa `50`), `useSynonyms` (`true`), `usePrf` (`false`), `prfK` (`5`), `prfM` (`5`), `debug` (`false`).
  - Mỗi phần tử trong `items[]` gồm `docId`, `url`, `subdomain`, `docType`, `title`, `titleHighlighted`, `introSnippet`, `snippet`, `score`, `publishedAt`, `crawledAt`, `isScanned`.
- `GET /api/facets`: thống kê số lượng tài liệu theo `subdomains` và `docTypes`.
- `GET /api/health`: trạng thái dịch vụ, `docCount`, `synonymRuleCount`, `tokenizerReachable`.

### Internal API (`X-Internal-Api-Key`)
- `POST /internal/documents/batch`: nhận tối đa `100` tài liệu/lô (`doc_id`, `url`, `subdomain`, `doc_type`, `title_*`, `intro_*`, `content_*`, `is_scanned`, `published_at`, `crawled_at`).
- `DELETE /internal/documents/batch`: xóa tối đa `100` `doc_ids`/lô khỏi Lucene.
- `POST /internal/synonyms/reload`: kiểm tra cú pháp và nạp nóng nguyên tử `synonyms.txt`.
- `POST /tokenize` (`crawler-nlp`, cổng `8000`): tách từ PyVi theo pipeline chuẩn cho truy vấn.

---

## 7. Kiểm thử & Đánh giá IR

```powershell
# Kiểm thử Python (crawler-nlp + evaluation)
crawler-nlp\.venv\Scripts\python.exe -m pytest -v crawler-nlp evaluation

# Kiểm thử Java / Lucene 10 (search-service)
Push-Location search-service
.\mvnw.cmd test
Pop-Location

# Chạy benchmark IR 4 chế độ (baseline, +synonym, +prf, +synonym+prf)
crawler-nlp\.venv\Scripts\python.exe evaluation/run_eval.py `
  --base-url http://localhost:<PORT> `
  --output-md .scratch/hust-search-engine/ir-eval-report.md `
  --output-csv .scratch/hust-search-engine/ir-eval-report.csv
```

---

## 8. Tài liệu tham chiếu

- [AGENTS.md](AGENTS.md) & [GLOSSARY.md](GLOSSARY.md) — Quy chuẩn dự án và bảng thuật ngữ miền.
- [docs/adr/0001-hybrid-lucene10-pyvi-architecture.md](docs/adr/0001-hybrid-lucene10-pyvi-architecture.md) — Kiến trúc lai Python PyVi + Java 21 / Lucene 10.1.0.
- [docs/adr/0002-service-contracts-postgres-and-prf.md](docs/adr/0002-service-contracts-postgres-and-prf.md) — Hợp đồng đồng bộ theo lô, trạng thái PostgreSQL và thiết kế Synonym/PRF.
