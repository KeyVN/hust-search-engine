# HUST Search Engine

Công cụ tìm kiếm chuyên biệt cho `hust.edu.vn` và toàn bộ tên miền con (`*.hust.edu.vn`), kết hợp thu thập dữ liệu web/tài liệu đính kèm đa luồng (`Scrapy` + `Playwright` + `Apache Tika`), xử lý ngôn ngữ tiếng Việt (`PyVi` + `Gensim`), hàng đợi phân tán & đồ thị liên kết (`PostgreSQL 16`) và lập chỉ mục/truy hồi BM25 3 phần (`Java 21` + `Spring Boot` + `Apache Lucene 10.1.0`).

---

## 1. Kiến trúc hệ thống & Sơ đồ tương tác

Hệ thống vận hành gồm 4 dịch vụ Docker Compose:

| Dịch vụ | Công nghệ | Cổng gắn mặc định | Vai trò chính |
| :--- | :--- | :--- | :--- |
| `search-service` | Java 21, Spring Boot 3.4, Apache Lucene 10.1.0, Web UI tĩnh | `0.0.0.0:18080` *(LAN)* | Đánh chỉ mục BM25 3 phần, `is_hub` demotion, gợi ý từ khóa `/api/suggest`, đồng nghĩa query-time, PRF 2 bước qua `TermVectors`, highlight `<mark>` an toàn XSS và phục vụ Web UI trên LAN. |
| `crawler-nlp` | Python 3.12, Scrapy, Playwright, PyVi, Gensim, FastAPI, APScheduler | `127.0.0.1:8000` *(nội bộ)* | Khám phá subdomain (`crt.sh`/seed), thu hoạch sitemap IP-throttle, 4 worker crawl `SKIP LOCKED`, lọc rác/soft-404, tách từ tiếng Việt (`POST /tokenize`), đồng bộ lô sang Lucene và huấn luyện đồng nghĩa Gensim. |
| `postgres` | PostgreSQL 16 | `127.0.0.1:5432` *(nội bộ)* | Lưu 5 bảng: `crawled_documents`, `crawl_runs`, `document_links`, `discovered_subdomains`, `crawl_frontier`. |
| `tika` | Apache Tika 3.4.0 | `127.0.0.1:9998` *(nội bộ)* | Trích xuất văn bản và metadata từ tệp đính kèm (`pdf`, `docx`, `doc`, `xlsx`, `pptx`, `txt`), phát hiện PDF scan. |

### Sơ đồ kiến trúc & triển khai tương tác (Archify HTML — hỗ trợ Light/Dark, animation & xuất PNG/SVG)
- [01 — Triển khai tổng thể trên mạng nội bộ LAN](docs/diagrams/01-deployment-lan.html) — 4 container Docker, 3 volume, 5 bảng PostgreSQL, phân tách cổng LAN `0.0.0.0:18080` vs nội bộ `127.0.0.1`, xác thực `X-Internal-Api-Key` và số liệu thực tế.
- [02 — Kiến trúc Hệ thống Thu thập dữ liệu & NLP](docs/diagrams/02-crawler-nlp-architecture.html) — Discovery `crt.sh`/seed → Sitemap IP-throttle → Frontier `SKIP LOCKED` → 4 Workers Scrapy/Playwright + lọc rác/soft-404 → Tika Pool → PyVi + 3-part + `document_links` → Batch Sync & Gensim.
- [03 — Kiến trúc Hệ thống Tìm kiếm Apache Lucene 10.1.0](docs/diagrams/03-search-ir-architecture.html) — Web UI LAN → `/api/suggest` & `/api/search` → `/tokenize` (500 ms LRU/fallback) → `SynonymGraphFilter` → BM25 3 phần + `is_hub` demotion → PRF 2 bước `TermVectors` → Highlight `<mark>` & Query Debug.

### Cấu trúc tìm kiếm 3 phần & Tách từ tiếng Việt
- Chuẩn tách từ thống nhất giữa pha lập chỉ mục và pha truy vấn: **`NFC -> lowercase -> ViTokenizer.tokenize()`**, kèm ánh xạ tường minh `đ/Đ -> d/D` khi tạo bản không dấu.
- Chỉ mục Lucene 10.1.0 đánh trọng số BM25 trên 3 phần (có dấu và không dấu):
  - **Phần 1 — Tiêu đề**: `title` (`^3.0`), `title_ascii` (`^1.2`)
  - **Phần 2 — Nội dung giới thiệu** (*meta description/sapo + văn bản liên kết trỏ tới đã lọc nhiễu*): `intro` (`^1.8`), `intro_ascii` (`^0.7`)
  - **Phần 3 — Nội dung văn bản**: `content` (`^1.0`, lưu `TermVectors` phục vụ PRF), `content_ascii` (`^0.4`)
- Mở rộng & xếp hạng truy vấn: Term-level `DisjunctionMaxQuery` (`tieBreaker=0.15`), `minimumShouldMatch` có fallback nới lỏng khi 0 kết quả, `Phrase`/`Bigram` proximity boost (`slop 1–2`) & cụm ngoặc kép `"..."`, định tuyến `*_ascii` đối xứng cho truy vấn không dấu, `PerFieldSimilarityWrapper` BM25 (`title` `0.8/0.30`, `intro` `1.0/0.50`, `content` `1.2/0.65`), `HubPenaltyQuery` (`0.15`), đồng nghĩa gắn theo từng từ gốc/cụm từ (`^0.38`, `69` quy tắc sạch) và PRF 2 bước kiểu RM3 (`1 + log(tf)`, `K=5`, `M=5`, `beta=0.35`, chặn drift bằng `MUST`).

---

## 2. Cấu trúc thư mục

```text
.
├── crawler-nlp/                 # Dịch vụ Python: discovery, sitemap, frontier, parallel crawler, Tika, PyVi /tokenize, Gensim
├── search-service/              # Dịch vụ Java 21 + Spring Boot + Lucene 10.1.0 + Web UI (src/main/resources/static/)
├── infra/postgres/init/         # Schema khởi tạo 5 bảng PostgreSQL (01-schema.sql)
├── evaluation/                  # Bộ đánh giá IR (25 truy vấn, qrels.json cũ, qrels_live.json TREC Pooling 100%, REPORT*.md, results*.csv)
├── docs/
│   ├── adr/                     # Hồ sơ Quyết định Kiến trúc (ADR-0001, ADR-0002)
│   ├── diagrams/                # 3 sơ đồ kiến trúc & triển khai tương tác (Archify standalone HTML)
│   ├── crawl-data-report.md     # Báo cáo thống kê dữ liệu thu thập thật (5,087 docs sạch / 56 subdomain)
│   ├── system-metrics-summary.md # Bảng tổng hợp số liệu dữ liệu, kiểm duyệt & benchmark IR
│   ├── presentation-outline.md  # Dàn ý 12 slide thuyết trình bảo vệ đồ án
│   └── demo-script.md           # Kịch bản demo 7 truy vấn sống & hướng dẫn chia sẻ mạng LAN
├── docker-compose.yml           # Điều phối 4 dịch vụ và 3 Docker volumes
├── .env.example                 # Mẫu biến môi trường
├── AGENTS.md                    # Quy chuẩn làm việc cho agent
└── GLOSSARY.md                  # Bảng thuật ngữ miền chuẩn
```

---

## 3. Khởi chạy nhanh & Chia sẻ mạng nội bộ LAN

1. Tạo file `.env` từ mẫu nếu chưa có:
   ```powershell
   Copy-Item .env.example .env
   ```
   *(Cổng đề xuất trong `.env`: `SEARCH_SERVICE_PORT=18080`, `CRAWLER_NLP_PORT=8000`, `TIKA_PORT=9998`, `POSTGRES_PORT=5432`.)*

2. Build và khởi chạy toàn bộ stack:
   ```powershell
   docker compose up -d --build
   docker compose ps
   ```

3. Kiểm tra dịch vụ sẵn sàng:
   ```powershell
   curl.exe -sS http://127.0.0.1:18080/api/health
   ```
   Truy cập Web UI cục bộ tại `http://127.0.0.1:18080/`.

4. **Chia sẻ truy cập trong mạng nội bộ LAN** (chỉ `search-service` gắn `0.0.0.0:18080`, các dịch vụ nội bộ khóa trên `127.0.0.1`):
   - Lấy địa chỉ IP LAN máy chủ:
     ```powershell
     Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet' -and $_.IPAddress -notlike '169.254.*' }
     ```
   - Mở cổng TCP `18080` trên Windows Firewall (PowerShell quyền Administrator):
     ```powershell
     New-NetFirewallRule -DisplayName "HUST Search Engine LAN (TCP 18080)" -Direction Inbound -Protocol TCP -LocalPort 18080 -Action Allow -Profile Private,Domain
     ```
   - Máy khác trong cùng Wi-Fi/LAN truy cập `http://<IP-LAN>:18080/`. Xem kịch bản demo đầy đủ tại [docs/demo-script.md](docs/demo-script.md).

---

## 4. Hướng dẫn thu thập & nạp dữ liệu

### 4.1. Khám phá Subdomain, Sitemap & Chạy crawl song song (`crawler_nlp.run_crawl`)

```powershell
# Bước 1: Khám phá *.hust.edu.vn, thu hoạch sitemap (IP-throttle) và nạp hàng đợi crawl_frontier
docker compose exec crawler-nlp python -m crawler_nlp.run_crawl `
  --discover-subdomains --harvest-sitemaps --seed-from-links --stats

# Bước 2: Chạy crawl song song 4 worker x 5 wave (160 URL/wave), chia đều subdomain và đồng bộ sang Lucene
docker compose exec crawler-nlp python -m crawler_nlp.run_crawl `
  --workers 4 --waves 5 --wave-size 160 `
  --max-pages 0 --max-pages-per-subdomain 1000 `
  --sync --stats
```

Các cờ CLI chính của `crawler_nlp.run_crawl`:
- **Khám phá & nạp hàng đợi**:
  - `--discover-subdomains`: dò và kiểm tra sống toàn bộ `*.hust.edu.vn` (`crt.sh`/seed, tự phát hiện SSL fallback), lưu `discovered_subdomains` và nạp `crawl_frontier`.
  - `--harvest-sitemaps`: thu hoạch `robots.txt` và XML sitemap (có điều tiết theo IP thực).
  - `--seed-from-links`: nạp các `target_url` chưa crawl từ bảng `document_links` vào `crawl_frontier`.
- **Chế độ thu thập song song (`crawl_frontier` + `FOR UPDATE SKIP LOCKED`)**:
  - `--workers <N>`: số worker chạy song song (mặc định `CRAWL_WORKERS=4`).
  - `--waves <W>`, `--wave-size <S>`: số wave và số URL thuê mỗi wave.
  - `--continuous`: chạy liên tục cho đến khi cạn `crawl_frontier` hoặc chạm `--max-pages`.
  - `--max-pages-per-subdomain <N>`: giới hạn trang trên mỗi subdomain để cân bằng độ phủ (`0` = không giới hạn).
  - `--tika-concurrency <N>`: số luồng trích xuất tệp đính kèm song song tới Apache Tika (mặc định `6`).
  - `--stats`: in thống kê tổng hợp `crawl_frontier` và độ phủ theo từng subdomain.
- **Điều khiển chung**:
  - `--max-pages <N>` (`0` = không giới hạn trong chế độ wave), `--max-depth <D>`, `--seeds <URL>`.
  - `--sync` *(mặc định)* / `--db-only`: đồng bộ lô sang Lucene hoặc chỉ ghi PostgreSQL.
  - `--no-playwright`: tắt render Playwright cho SPA / trang HTML mỏng.
  - `--search-url`, `--tika-url`, `--api-key`: ghi đè endpoint dịch vụ và khóa `X-Internal-Api-Key`.

### 4.2. Bật lịch crawl tự động (`APScheduler`)

Mặc định `ENABLE_SCHEDULER=false`. Để tự động crawl định kỳ, đặt `ENABLE_SCHEDULER=true` và `CRAWL_INTERVAL_MINUTES=360` cho dịch vụ `crawler-nlp` trong `docker-compose.yml` rồi chạy `docker compose up -d crawler-nlp`.

### 4.3. Sinh và nạp nóng từ điển đồng nghĩa (`Gensim` + `reload`)

```powershell
docker compose exec crawler-nlp python -m crawler_nlp.build_synonyms --output /shared/synonyms/synonyms.txt
curl.exe -sS -X POST -H "X-Internal-Api-Key: changeme_internal_api_key" http://127.0.0.1:18080/internal/synonyms/reload
```

### 4.4. Kiểm duyệt nội dung & hậu kiểm link xấu (`crawler_nlp.moderate_docs`)

```powershell
# Quét chỉ đọc toàn bộ kho tài liệu và hàng đợi frontier (không sửa dữ liệu)
docker compose exec crawler-nlp python -m crawler_nlp.moderate_docs --dry-run

# Áp dụng thực tế: cập nhật PostgreSQL, xóa liên kết xấu 2 chiều, skip frontier và gỡ khỏi Lucene 10
docker compose exec crawler-nlp python -m crawler_nlp.moderate_docs --apply
```

---

## 5. Kho lưu trữ dữ liệu (3 Docker Volumes)

Toàn bộ dữ liệu nằm bền vững trong 3 Docker volumes (không ghi file crawl rời ra thư mục làm việc):

| Kho lưu trữ | Docker Volume / Đường dẫn | Dữ liệu lưu trữ |
| :--- | :--- | :--- |
| **PostgreSQL 16** (`postgres`) | `postgres_data` → `/var/lib/postgresql/data` | 5 bảng: `crawled_documents`, `document_links`, `crawl_runs`, `discovered_subdomains`, `crawl_frontier`. |
| **Chỉ mục Lucene 10** (`search-service`) | `lucene_data` → `/data/lucene-index` | Chỉ mục tìm kiếm 3 phần (`title*`, `intro*`, `content*` kèm `TermVectors`), facet (`subdomain`, `doc_type`), `is_hub` và ngày (`published_at`, `crawled_at`). |
| **Từ điển đồng nghĩa** | `synonyms_data` → `/shared/synonyms/synonyms.txt` | Tập quy tắc định dạng Solr (`28` curated + `41` mined = `69` luật sạch) do `build_synonyms` sinh và `search-service` nạp nóng. |

---

## 6. Các API chính

### Public API (`search-service` — cổng `18080`)
- `GET /api/search`: tìm kiếm đa trường BM25 3 phần (`q`, `subdomain`, `docType`, `fromDate`, `toDate`, `page`, `size`, `useSynonyms`, `usePrf`, `prfK`, `prfM`, `debug`).
- `GET /api/suggest`: gợi ý từ khóa/tiêu đề thời gian thực (`q`, `limit`) hỗ trợ cả gõ không dấu.
- `GET /api/facets`: thống kê số lượng tài liệu theo `subdomains` và `docTypes`.
- `GET /api/health`: trạng thái dịch vụ, `docCount`, `synonymRuleCount`, `tokenizerReachable`.

### Internal API (`X-Internal-Api-Key`)
- `POST /internal/documents/batch` & `DELETE /internal/documents/batch`: đồng bộ/xóa theo lô `<= 100` tài liệu.
- `POST /internal/synonyms/reload`: kiểm tra cú pháp và nạp nóng nguyên tử `synonyms.txt`.
- `POST /tokenize` (`crawler-nlp`, cổng nội bộ `8000`): tách từ PyVi theo pipeline chuẩn cho truy vấn (timeout `500 ms` + LRU cache + fallback).

---

## 7. Kiểm thử & Kết quả Đánh giá IR mới nhất

### Chạy bộ kiểm thử tự động
```powershell
# Kiểm thử Python (crawler-nlp + evaluation)
crawler-nlp\.venv\Scripts\python.exe -m pytest -v crawler-nlp evaluation

# Kiểm thử Java / Lucene 10 (search-service)
Push-Location search-service; .\mvnw.cmd test; Pop-Location

# Kiểm tra cú pháp JavaScript Web UI
node --check search-service/src/main/resources/static/app.js

# Chạy benchmark IR 4 chế độ
python evaluation/run_eval.py --base-url http://127.0.0.1:18080 --output-md evaluation/REPORT.md --output-csv evaluation/results.csv
```

### Kết quả Benchmark IR chính thức (trên kho thực tế `5.087` tài liệu sạch / `56` subdomain / `69` luật đồng nghĩa)

#### 1. Bộ nhãn chuẩn mới `evaluation/qrels_live.json` — TREC Blind Pooling (độ phủ **100%**)

> Chi tiết đầy đủ tại [evaluation/REPORT_LIVE.md](evaluation/REPORT_LIVE.md) và [evaluation/results_live.csv](evaluation/results_live.csv). Pool mù gồm **603** cặp `(query_id, url)` (hợp Top-15 × 4 cấu hình + 5 ứng viên trực tiếp PostgreSQL/truy vấn; `231` nhãn `2`, `222` nhãn `1`, `150` nhãn `0`; `0` URL chưa chấm trong Top-10).

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.7760 | 0.7920 | 0.4702 | 0.8713 | 0.6596 | 13.92 | 25 |
| **`+synonym`** | **0.8160** | **0.8240** | **0.4836** | 0.8747 | **0.6881** | **16.56** | 25 |
| `+prf` | 0.7760 | 0.7800 | 0.4643 | 0.8693 | 0.6389 | 36.08 | 25 |
| **`+synonym+prf`** | **0.8160** | 0.8160 | 0.4796 | **0.8780** | 0.6723 | 45.08 | 25 |

- **`+synonym`** dẫn đầu `P@5` (`0.8160`), `P@10` (`0.8240`), `Recall@10` (`0.4836`) và `NDCG@10` (`0.6881`, **+4,3%** vs `baseline` `0.6596`) với độ trễ **`16,56 ms`**; riêng nhóm `abbreviation` tăng **`0.4045 → 0.5109`** (**+26,3%**).
- **`+synonym+prf`** dẫn đầu `MRR` (`0.8780`), đồng hạng `P@5` (`0.8160`) và tăng nhóm `unaccented` lên **`0.8093 / 0.9167`** (**+4,9%** vs `baseline`); nhóm `specialized` đạt **`MRR = 1.0000`** ở cả 4 cấu hình.

#### 2. Bộ nhãn cố định cũ `evaluation/qrels.json` (độ phủ `28,2%` — so chiếu lịch sử)

> Chi tiết tại [evaluation/REPORT.md](evaluation/REPORT.md) và [evaluation/results.csv](evaluation/results.csv). Độ phủ URL qrels trong kho `5.087` tài liệu: `66/228` URL duy nhất (`28,9%`), `60/213` URL liên quan (`28,2%`), `112/396` cặp `(q, url)` (`28,3%`).

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0320 | 0.0280 | 0.0214 | 0.0900 | 0.0354 | 13.88 | 25 |
| `+synonym` | 0.0320 | 0.0320 | 0.0243 | 0.1167 | 0.0424 | 17.48 | 25 |
| `+prf` | 0.0320 | 0.0280 | 0.0214 | 0.1140 | 0.0390 | 43.04 | 25 |
| **`+synonym+prf`** | **0.0400** | **0.0320** | **0.0259** | **0.1267** | **0.0458** | **49.68** | 25 |

---

## 8. Bộ hồ sơ bảo vệ & Tài liệu tham chiếu

- [docs/crawl-data-report.md](docs/crawl-data-report.md) — Báo cáo thống kê đầy đủ dữ liệu thu thập thật (`5.087` docs sạch, `56` subdomain, `426` PDF, `119.806` liên kết sạch, `181` tài liệu xấu bị chặn).
- [docs/system-metrics-summary.md](docs/system-metrics-summary.md) — Bảng tổng hợp số liệu dữ liệu, kiểm duyệt và benchmark IR (`qrels_live.json` + `qrels.json`).
- [docs/presentation-outline.md](docs/presentation-outline.md) — Dàn ý 12 slide thuyết trình trọn vẹn cho hệ thống Crawler/NLP và Search/IR.
- [docs/demo-script.md](docs/demo-script.md) — Kịch bản demo 7 truy vấn sống và hướng dẫn mở Windows Firewall chia sẻ mạng LAN.
- [evaluation/REPORT_LIVE.md](evaluation/REPORT_LIVE.md) & [evaluation/REPORT.md](evaluation/REPORT.md) — Báo cáo đánh giá IR trên bộ TREC Blind Pooling (`100%` độ phủ) và tập lịch sử `qrels.json`.
- [AGENTS.md](AGENTS.md) & [GLOSSARY.md](GLOSSARY.md) — Quy chuẩn dự án và bảng thuật ngữ miền.
- [docs/adr/0001-hybrid-lucene10-pyvi-architecture.md](docs/adr/0001-hybrid-lucene10-pyvi-architecture.md) & [docs/adr/0002-service-contracts-postgres-and-prf.md](docs/adr/0002-service-contracts-postgres-and-prf.md) — Hồ sơ Quyết định Kiến trúc.
