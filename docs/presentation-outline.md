# Dàn ý Slide Thuyết trình — HUST Search Engine

> **Mục tiêu**: Bộ slide 12 trang chuẩn bị cho buổi bảo vệ đồ án Tìm kiếm Thông tin (IR), kết hợp số liệu thực nghiệm trên `4,113` tài liệu sạch của `*.hust.edu.vn`, bảng đánh giá IR 4 chế độ và 3 sơ đồ kiến trúc tương tác trong `docs/diagrams/`.

---

## Slide 1 — Trang bìa & Bài toán
- **Tiêu đề**: *HUST Search Engine — Công cụ tìm kiếm chuyên biệt cho hệ sinh thái `*.hust.edu.vn`*
- **Bài toán thực tế**: Thông tin Đại học Bách khoa Hà Nội phân tán trên hơn 100 tên miền con (`soict`, `sme`, `seee`, `library`, `ts`, `fami`...) với cả trang HTML, SPA và hàng trăm văn bản quy chế PDF/Office; công cụ tìm kiếm chung khó lọc đúng tên miền con, thiếu tách từ tiếng Việt học thuật và không hỗ trợ đồng nghĩa chuyên ngành Bách khoa.
- **Kết quả đạt được**: `4,113` tài liệu sạch trên `62` subdomain, `362` tệp PDF/Office trích xuất qua Tika, `328` luật đồng nghĩa, truy vấn realtime `13–29 ms`, triển khai sẵn sàng trên mạng nội bộ LAN.

## Slide 2 — Kiến trúc tổng thể & Triển khai trên mạng nội bộ LAN
- **Minh họa trực tiếp**: Mở sơ đồ tương tác [docs/diagrams/01-deployment-lan.html](diagrams/01-deployment-lan.html) (chế độ Light/Dark + animation luồng dữ liệu).
- **4 Container Docker Compose**:
  1. `search-service` (Java 21 + Spring Boot + Lucene 10.1.0 + Web UI tĩnh) — mở cổng LAN `0.0.0.0:18080`.
  2. `crawler-nlp` (Python + Scrapy + Playwright + PyVi + Gensim + FastAPI `/tokenize`) — nội bộ `127.0.0.1:8000`.
  3. `postgres` (PostgreSQL 16, 5 bảng dữ liệu) — nội bộ `127.0.0.1:5432`.
  4. `tika` (Apache Tika 3.4.0) — nội bộ `127.0.0.1:9998`.
- **Bảo mật & Chia sẻ volume**: 3 volume bền vững (`pgdata`, `lucene-index`, `synonyms-shared`), bảo vệ API nội bộ (`/internal/*`) bằng `X-Internal-Api-Key`.

## Slide 3 — Hệ thống Thu thập dữ liệu (Crawler) & Khám phá Subdomain
- **Minh họa trực tiếp**: Mở sơ đồ [docs/diagrams/02-crawler-nlp-architecture.html](diagrams/02-crawler-nlp-architecture.html).
- **Khám phá đa nguồn**: Certificate Transparency (`crt.sh` / CertSpotter) + danh sách hạt giống (`seed`) → phát hiện `140` subdomain, kiểm tra sống `106` subdomain, phát hiện `32` sitemap và `10` host cần SSL fallback.
- **Hàng đợi phân tán PostgreSQL (`crawl_frontier`)**:
  - Cơ chế `FOR UPDATE SKIP LOCKED` cho phép `4` worker chạy song song không xung đột.
  - Chia hạn mức công bằng `--max-pages-per-subdomain` và IP-throttle cho sitemap.
  - Tự động phát sự kiện `SKIPPED` (`1,105` URL rác/soft-404) để không nghẽn lease.

## Slide 4 — Trích xuất đa định dạng (Scrapy / Playwright / Apache Tika)
- **HTML & SPA**: Scrapy xử lý trang tĩnh tốc độ cao; tự động chuyển Playwright khi gặp trang render bằng JS.
- **Lọc chất lượng (`dbc99d8`)**: Loại URL rác (login, print, calendar trap), phát hiện soft-404, loại boilerplate menu/footer và chuẩn hóa tiêu đề Tika.
- **Apache Tika Pool**: Trích xuất toàn văn `336` PDF + `26` tệp Office/TXT (`docx`, `doc`, `xlsx`, `pptx`, `txt`), phát hiện `18` PDF scan (`is_scanned = true`) để cảnh báo trên UI.
- **Đồ thị liên kết (`document_links`)**: Thu được `94,338` cạnh liên kết (`95.5%` có `anchor_text`), tạo trường `inlink_text_raw` cho `61.5%` tài liệu.

## Slide 5 — Thống kê dữ liệu thu thập thật trong 2 giờ
- Trích bảng số liệu từ [docs/crawl-data-report.md](crawl-data-report.md):
  - `4,113` tài liệu sạch trên `62` subdomain (Top 16 subdomain cân bằng đều `176–216` trang/subdomain).
  - Độ phủ siêu dữ liệu: `100%` `structured_search_text`, `90.5%` `intro_raw`, `67.5%` `published_at`, `61.5%` `inlink_text_raw`.
  - Hiệu năng ổn định: `RAM crawler-nlp = 269.2 MiB`, tỷ lệ `FAILED` chỉ `0.40%` (`90 / 22,237` URL).

## Slide 6 — Xử lý tiếng Việt (PyVi) & Trích xuất cấu trúc 3 phần
- **Tách từ tiếng Việt**: Dùng `PyVi` ghép từ ghép (`học_bổng`, `sinh_viên`, `đánh_giá`, `tư_duy`) ở cả pha lập chỉ mục (offline) lẫn pha truy vấn (online qua FastAPI `/tokenize` có timeout `500 ms` + LRU cache + fallback tách khoảng trắng).
- **Lập chỉ mục song ngữ dấu/không dấu**: Mỗi phần lưu cặp trường có dấu và không dấu (`title`/`title_ascii`, `intro`/`intro_ascii`, `content`/`content_ascii`) giúp tìm kiếm không dấu (`tuyen sinh dai hoc`) đạt độ trễ `5 ms`.
- **Cấu trúc 3 phần**: Tách riêng `Title` (boost `3.0×`), `Intro` (boost `1.8×`), và `Content` (boost `1.0×`).

## Slide 7 — Huấn luyện từ điển đồng nghĩa tự động (Gensim) & Nạp nóng
- **Quy trình lai (Hybrid)**: Kết hợp `28` nhóm đồng nghĩa thủ công đặc thù HUST (`đhbk` ↔ `bách_khoa`, `cntt` ↔ `soict`, `sv` ↔ `sinh_viên`, `hb` ↔ `học_bổng`...) với `300` luật khai phá tự động bằng **Gensim Word2Vec** trên toàn bộ `4,113` tài liệu đã tách từ.
- **Tổng cộng**: `328` luật đồng nghĩa ghi ra `/shared/synonyms/synonyms.txt`.
- **Hot-reload không gián đoạn**: Gọi `POST /internal/synonyms/reload` (bảo vệ bằng `X-Internal-Api-Key`) để Lucene nạp lại `SynonymGraphFilter` ngay lập tức mà không cần khởi động lại container.

## Slide 8 — Kiến trúc Tìm kiếm Apache Lucene 10.1.0
- **Minh họa trực tiếp**: Mở sơ đồ [docs/diagrams/03-search-ir-architecture.html](diagrams/03-search-ir-architecture.html).
- **Xếp hạng BM25 3 phần + Hub Demotion**:
  - Trọng số đa trường: `title (3.0)`, `title_ascii (1.2)`, `intro (1.8)`, `intro_ascii (0.7)`, `content (1.0)`, `content_ascii (0.4)`.
  - Giảm điểm trang điều hướng/danh mục (`is_hub`) để ưu tiên bài viết và văn bản quy chế chi tiết.
- **Highlight `<mark>` & Query Debug**: Trả về `titleHighlighted`, `introSnippet`, `snippet` và bảng `debug` minh bạch quá trình tách từ, đồng nghĩa và mở rộng PRF.

## Slide 9 — Mở rộng truy vấn (Synonym + PRF 2 bước) & Gợi ý từ khóa
- **SynonymGraphFilter**: Mở rộng từ đồng nghĩa ngay tại pha truy vấn (query-time) giữ nguyên vị trí cụm từ.
- **Pseudo-Relevance Feedback (PRF 2 bước)**:
  - Bước 1: Chạy truy vấn gốc lấy Top-`K` (`K=5`) tài liệu đầu tiên.
  - Bước 2: Trích xuất TermVectors của `content`, chọn Top-`M` (`M=5`) thuật ngữ đặc trưng theo trọng số TF-IDF để bổ sung vào truy vấn lần 2.
- **Gợi ý từ khóa realtime (`GET /api/suggest`)**: Kết hợp tiền tố tiêu đề có dấu/không dấu, phản hồi dưới `30 ms` khi người dùng gõ trên thanh tìm kiếm.

## Slide 10 — Đánh giá Truy hồi Thông tin (IR Evaluation — 4 chế độ)
- Trích bảng kết quả thực nghiệm chính thức từ [evaluation/REPORT.md](../evaluation/REPORT.md) (`25` truy vấn chuẩn trên `4,113` tài liệu thật, độ phủ qrels `28.9%` tổng / `28.2%` liên quan):

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0240 | 0.0360 | 0.0280 | 0.0736 | 0.0376 | 17.16 |
| `+synonym` | 0.0240 | 0.0320 | 0.0235 | 0.0666 | 0.0308 | 13.00 |
| **`+prf`** | **0.0400** | **0.0400** | **0.0308** | **0.0966** | **0.0453** | **26.36** |
| `+synonym+prf` | 0.0320 | 0.0320 | 0.0251 | 0.0868 | 0.0392 | 28.96 |

- **Phân tích**: `+prf` cải thiện toàn diện (`P@5 +66.7%`, `MRR +31.3%`, `NDCG@10 +20.5%`), đặc biệt ở truy vấn chuyên ngành (`specialized` MRR = `0.3000`). Độ phủ qrels `28.2%` phản ánh sự biến động của web thật so với snapshot lịch sử.

## Slide 11 — Demo trực tiếp trên mạng nội bộ LAN
- Thực hiện kịch bản 6 truy vấn sống trong [docs/demo-script.md](demo-script.md) ngay trên giao diện Web UI (`http://192.168.88.155:18080/`):
  1. Câu tự do tiếng Việt tách từ (`học bổng doanh nghiệp cho sinh viên bách khoa`)
  2. Tìm kiếm không dấu (`tuyen sinh dai hoc bach khoa`)
  3. Viết tắt + đồng nghĩa (`CNTT trí tuệ nhân tạo`)
  4. PRF 2 bước có Query Debug (`đánh giá tư duy TSA`)
  5. Gợi ý từ khóa realtime (`hoc bong`)
  6. Lọc tệp PDF trích xuất Tika (`quy chế đào tạo`, `docType=pdf`)

## Slide 12 — Tổng kết & Hướng phát triển
- **Điểm mạnh đã hoàn thiện**: Pipeline khép kín từ thu thập diện rộng (`62` subdomain) → lọc rác/Tika → NLP tiếng Việt → Lucene 10 BM25 + Synonym + PRF + Suggest → triển khai 1 lệnh Docker Compose chia sẻ qua LAN.
- **Hướng phát triển tiếp theo**:
  - Bổ sung OCR (Tesseract/PaddleOCR) cho `18` tệp PDF scan (`is_scanned = true`).
  - Lọc tinh hơn luật đồng nghĩa mined (nâng ngưỡng cosine similarity + whitelist chuyên ngành) để `+synonym+prf` vượt trội ở mọi nhóm truy vấn.
  - Kết hợp tín hiệu PageRank nội bộ từ đồ thị `94,338` cạnh `document_links` và mở rộng tập qrels gắn nhãn mới trên kho `4,113` tài liệu.
