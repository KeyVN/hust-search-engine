# Dàn ý Slide Thuyết trình — HUST Search Engine

> **Mục tiêu**: Bộ slide 12 trang chuẩn bị cho buổi bảo vệ đồ án Tìm kiếm Thông tin (IR), kết hợp số liệu thực nghiệm trên **5.087** tài liệu sạch (`APPROVED` & `SYNCED`) thuộc **56** tên miền con của `*.hust.edu.vn`, cổng kiểm duyệt nội dung 2 tầng, bảng đánh giá IR `TREC Blind Pooling` (độ phủ **100%**) và 3 sơ đồ kiến trúc tương tác trong `docs/diagrams/`.

---

## Slide 1 — Trang bìa & Bài toán
- **Tiêu đề**: *HUST Search Engine — Công cụ tìm kiếm chuyên biệt cho hệ sinh thái `*.hust.edu.vn`*
- **Bài toán thực tế**: Thông tin Đại học Bách khoa Hà Nội phân tán trên hơn 100 tên miền con (`soict`, `sme`, `seee`, `library`, `ts`, `fami`...) với cả trang HTML, SPA và hàng trăm văn bản quy chế PDF/Office; công cụ tìm kiếm chung khó lọc đúng tên miền con, thiếu tách từ tiếng Việt học thuật, dễ lẫn trang SEO spam và không hỗ trợ đồng nghĩa chuyên ngành Bách khoa.
- **Kết quả đạt được**: **5.087** tài liệu sạch trên **56** subdomain (**4.630** HTML + **457** tệp PDF/Office/TXT qua Apache Tika 3.4, gồm **18** PDF scan), **119.806** liên kết nội bộ sạch, **181** tài liệu xấu bị chặn tự động (**0** dương tính giả, **0** bài xấu lọt sau 2 giờ crawl thêm), **69** luật đồng nghĩa sạch (`28` thủ công + `41` Gensim trên `250.069` câu), truy vấn realtime **`13,92–45,08 ms`**, triển khai sẵn sàng trên mạng nội bộ LAN.

## Slide 2 — Kiến trúc tổng thể & Triển khai trên mạng nội bộ LAN
- **Minh họa trực tiếp**: Mở sơ đồ tương tác [docs/diagrams/01-deployment-lan.html](diagrams/01-deployment-lan.html) (chế độ Light/Dark + animation luồng dữ liệu).
- **4 Container Docker Compose**:
  1. `search-service` (Java 21 + Spring Boot + Lucene 10.1.0 + Web UI tĩnh) — mở cổng LAN `0.0.0.0:18080`.
  2. `crawler-nlp` (Python + Scrapy + Playwright + PyVi + Gensim + FastAPI `/tokenize`) — nội bộ `127.0.0.1:8000`.
  3. `postgres` (PostgreSQL 16, 5 bảng dữ liệu) — nội bộ `127.0.0.1:5432`.
  4. `tika` (Apache Tika 3.4.0) — nội bộ `127.0.0.1:9998`.
- **Bảo mật & Chia sẻ volume**: 3 volume bền vững (`postgres_data`, `lucene_data`, `synonyms_data`), bảo vệ API nội bộ (`/internal/*`) bằng `X-Internal-Api-Key`.

## Slide 3 — Hệ thống Thu thập dữ liệu (Crawler) & Khám phá Subdomain
- **Minh họa trực tiếp**: Mở sơ đồ [docs/diagrams/02-crawler-nlp-architecture.html](diagrams/02-crawler-nlp-architecture.html).
- **Khám phá đa nguồn**: Certificate Transparency (`crt.sh` / CertSpotter) + danh sách hạt giống (`seed`) → phát hiện **140** subdomain, kiểm tra sống **106** subdomain, phát hiện **32** sitemap và **10** host cần SSL fallback.
- **Hàng đợi phân tán PostgreSQL (`crawl_frontier`)**:
  - Cơ chế `FOR UPDATE SKIP LOCKED` cho phép **4** worker chạy song song không xung đột.
  - Chia hạn mức công bằng `--max-pages-per-subdomain` và IP-throttle cho sitemap.
  - Tự động phát sự kiện `SKIPPED` (**1.814** URL gồm rác/soft-404 và **439** mục `moderation_blocked`) để không nghẽn lease.

## Slide 4 — Trích xuất đa định dạng & Kiểm duyệt nội dung 2 tầng
- **HTML & SPA**: Scrapy xử lý trang tĩnh tốc độ cao; tự động chuyển Playwright khi gặp trang render bằng JS.
- **Lọc chất lượng (`dbc99d8`)**: Loại URL rác (login, print, calendar trap), phát hiện soft-404, loại boilerplate menu/footer và chuẩn hóa tiêu đề Tika.
- **Cổng kiểm duyệt nội dung 2 tầng (Content Moderation Gate)**:
  - Tầng 1 chặn sớm theo URL/anchor tại frontier & spider (**439** mục `moderation_blocked`).
  - Tầng 2 chấm điểm trọng số 4 nhóm luật (SEO spam cờ bạc/18+, keyword hack đa ngôn ngữ, deface/server mặc định, link farm ngoài `*.hust.edu.vn`) có giảm điểm ngữ cảnh học thuật → chặn **181** tài liệu xấu (**180** `REJECTED` + **1** `QUARANTINED`), xóa **4.993** liên kết xấu 2 chiều, **0** dương tính giả, **0** bài xấu mới lọt sau 2 giờ crawl nối tiếp.
- **Apache Tika Pool**: Trích xuất toàn văn **426** PDF (**18** scan gắn cờ `is_scanned = true`) + **31** tệp Office/TXT (`9` `docx`, `8` `xlsx`, `6` `doc`, `4` `pptx`, `4` `txt`) = **457** tệp đính kèm.
- **Đồ thị liên kết (`document_links`)**: Thu được **119.806** cạnh liên kết sạch (**95,3%** có `anchor_text`), tạo trường `inlink_text_raw` cho **66,2%** tài liệu (chỉ lấy từ nguồn `APPROVED`).

## Slide 5 — Thống kê dữ liệu thu thập thật & Hiệu quả kiểm duyệt
- Trích bảng số liệu từ [docs/crawl-data-report.md](crawl-data-report.md):
  - **5.087** tài liệu sạch (`APPROVED` & `SYNCED`) trên **56** subdomain (đã lọc bỏ **181** tài liệu spam/lỗi từ **5.268** bản ghi thô).
  - Độ phủ siêu dữ liệu: **100%** `structured_search_text`, **93,9%** `intro_raw`, **67,1%** `published_at`, **66,2%** `inlink_text_raw`.
  - Hàng đợi `crawl_frontier`: **23.634** URL (**16.107** `PENDING`, **5.570** `DONE`, **1.814** `SKIPPED`, **143** `FAILED`).
  - Hiệu năng ổn định: `RAM crawler-nlp = 314,4 MiB` (`< 3 GiB`), `+1.123` tài liệu sạch mới trong 124,3 phút crawl nối tiếp (4 worker).

## Slide 6 — Xử lý tiếng Việt (PyVi) & Trích xuất cấu trúc 3 phần
- **Tách từ tiếng Việt**: Dùng `PyVi` ghép từ ghép (`học_bổng`, `sinh_viên`, `đánh_giá`, `tư_duy`) ở cả pha lập chỉ mục (offline) lẫn pha truy vấn (online qua FastAPI `/tokenize` có timeout `500 ms` + LRU cache + fallback tách khoảng trắng).
- **Lập chỉ mục song song có dấu / không dấu**: Mỗi phần lưu cặp trường có dấu và không dấu (`title`/`title_ascii`, `intro`/`intro_ascii`, `content`/`content_ascii`) với định tuyến `*_ascii` đối xứng cho truy vấn không dấu (`isDiacriticFreeQuery`).
- **Cấu trúc 3 phần**: Tách riêng `Title` (boost `3.0×`), `Intro` (boost `1.8×`), và `Content` (boost `1.0×`).

## Slide 7 — Huấn luyện từ điển đồng nghĩa tự động (Gensim) & Nạp nóng
- **Quy trình lai (Hybrid)**: Kết hợp **28** nhóm đồng nghĩa thủ công đặc thù HUST (`đhbk` ↔ `bách_khoa`, `cntt` ↔ `soict`, `sv` ↔ `sinh_viên`, `hb` ↔ `học_bổng`...) với **41** luật khai phá tự động bằng **Gensim Word2Vec** đã lọc tên riêng/nhiễu trên **250.069** câu tách từ của **5.087** bài `APPROVED`.
- **Tổng cộng**: **69** luật đồng nghĩa sạch ghi ra `/shared/synonyms/synonyms.txt` (chỉ học từ tài liệu `APPROVED`, gắn theo từng từ gốc `^0.38`).
- **Hot-reload không gián đoạn**: Gọi `POST /internal/synonyms/reload` (bảo vệ bằng `X-Internal-Api-Key`) để Lucene nạp lại `SynonymGraphFilter` ngay lập tức mà không cần khởi động lại container.

## Slide 8 — Kiến trúc Tìm kiếm Apache Lucene 10.1.0
- **Minh họa trực tiếp**: Mở sơ đồ [docs/diagrams/03-search-ir-architecture.html](diagrams/03-search-ir-architecture.html).
- **Xếp hạng BM25F 3 phần & tối ưu độ chính xác**:
  - `PerFieldSimilarityWrapper` BM25: `title` (`0.8/0.30`), `intro` (`1.0/0.50`), `content` (`1.2/0.65`).
  - Trọng số đa trường: `title (3.0)`, `title_ascii (1.2)`, `intro (1.8)`, `intro_ascii (0.7)`, `content (1.0)`, `content_ascii (0.4)`.
  - Term-level `DisjunctionMaxQuery` + `minimumShouldMatch` fallback, `Phrase`/`Bigram` proximity boost (`slop 1–2`) & cụm ngoặc kép `"..."`, định tuyến `*_ascii` đối xứng cho truy vấn không dấu (`isDiacriticFreeQuery`).
  - `HubPenaltyQuery` (`0.15`) giảm điểm trang điều hướng/trang chủ (`is_hub`) để ưu tiên bài viết và văn bản quy chế chi tiết.
- **Highlight `<mark>` & Query Debug**: Trả về `titleHighlighted`, `introSnippet`, `snippet` và bảng `debug` minh bạch quá trình tách từ, đồng nghĩa và mở rộng PRF.

## Slide 9 — Mở rộng truy vấn (Synonym + RM3 PRF) & Gợi ý từ khóa
- **SynonymGraphFilter**: Mở rộng từ đồng nghĩa ngay tại pha truy vấn (query-time), ràng buộc theo từng từ gốc (`^0.38`) giữ nguyên vị trí cụm từ và không gây nhiễu.
- **Pseudo-Relevance Feedback (PRF 2 bước kiểu RM3)**:
  - Bước 1: Chạy truy vấn gốc lấy Top-`K` (`K=5`) tài liệu đầu tiên.
  - Bước 2: Trích xuất `TermVectors` của `content`, chọn Top-`M` (`M=5`) thuật ngữ đặc trưng bằng `1 + log(tf)` có trọng số (`beta=0.35`), giữ `MUST` trên truy vấn gốc để chặn query drift.
- **Gợi ý từ khóa realtime (`GET /api/suggest`)**: Kết hợp tiền tố tiêu đề có dấu/không dấu và từ điển đồng nghĩa, phản hồi nhanh khi người dùng gõ trên thanh tìm kiếm.

## Slide 10 — Đánh giá Truy hồi Thông tin (IR Evaluation — 4 chế độ)
- Bảng chính thức theo chuẩn **TREC Blind Pooling** từ [evaluation/REPORT_LIVE.md](../evaluation/REPORT_LIVE.md) (`25` truy vấn, `603` cặp URL–nhãn `0/1/2` ẩn cấu hình trên **5.087** tài liệu sạch, độ phủ **100%**):

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.7760 | 0.7920 | 0.4702 | 0.8713 | 0.6596 | 13.92 |
| **`+synonym`** | **0.8160** | **0.8240** | **0.4836** | 0.8747 | **0.6881** | **16.56** |
| `+prf` | 0.7760 | 0.7800 | 0.4643 | 0.8693 | 0.6389 | 36.08 |
| **`+synonym+prf`** | **0.8160** | 0.8160 | 0.4796 | **0.8780** | 0.6723 | 45.08 |

- **Phân tích chính**:
  - **`+synonym`** dẫn đầu `P@5` (`0.8160`), `P@10` (`0.8240`), `Recall@10` (`0.4836`) và `NDCG@10` (`0.6881`, **+4,3%** vs `baseline`) với độ trễ chỉ **`16,56 ms`**; riêng nhóm `abbreviation` tăng **`0.4045 → 0.5109`** (**+26,3%**).
  - **`+synonym+prf`** dẫn đầu `MRR` (**`0.8780`**), tăng nhóm `unaccented` lên **`0.8093 / 0.9167`** (**+4,9%** vs `baseline`); nhóm `specialized` đạt **`MRR = 1.0000`** ở cả 4 cấu hình.
  - *So chiếu tập cố định cũ [evaluation/REPORT.md](../evaluation/REPORT.md) (độ phủ `28,2%`)*: `baseline` `0.0354` → `+synonym` `0.0424` (`+19,8%`) → `+prf` `0.0390` → `+synonym+prf` **`0.0458`** (`+29,4%`, `MRR 0.1267`).

## Slide 11 — Demo trực tiếp trên mạng nội bộ LAN
- Thực hiện kịch bản **7** truy vấn sống trong [docs/demo-script.md](demo-script.md) ngay trên giao diện Web UI (`http://<IP-LAN>:18080/`):
  1. Câu tự do tiếng Việt tách từ (`học bổng doanh nghiệp cho sinh viên bách khoa`)
  2. Tìm kiếm không dấu định tuyến `*_ascii` (`hoc bong khuyen khich hoc tap sinh vien`)
  3. Viết tắt + đồng nghĩa sạch (`tsa bkhn` / `cntt soict`)
  4. PRF 2 bước kiểu RM3 có Query Debug (`tuyển sinh đại học`)
  5. Gợi ý từ khóa realtime (`hoc bong`)
  6. Lọc tệp PDF qua Apache Tika (`học bổng`, `docType=pdf`) & cụm ngoặc kép (`"học bổng trần đại nghĩa"`)
  7. Kiểm chứng Cổng kiểm duyệt nội dung (`kubet`, `mostbet` → **`0`** kết quả)

## Slide 12 — Tổng kết & Hướng phát triển
- **Điểm mạnh đã hoàn thiện**: Pipeline khép kín từ thu thập diện rộng (**56** subdomain, **5.087** tài liệu sạch) → kiểm duyệt nội dung 2 tầng (**181** tài liệu xấu bị chặn, **0** dương tính giả) → Apache Tika (**457** tệp đính kèm) → NLP tiếng Việt & **69** luật đồng nghĩa sạch → Lucene 10 BM25F + DisMax + RM3 PRF + Suggest (**`P@5 = 81,6%`, `MRR = 0.8780`**, `13,92–45,08 ms`) → triển khai 1 lệnh Docker Compose chia sẻ qua LAN.
- **Hướng phát triển tiếp theo**:
  - Bổ sung OCR tiếng Việt (Tesseract/PaddleOCR) cho **18** tệp PDF scan (`is_scanned = true`).
  - Khai thác tín hiệu PageRank nội bộ từ đồ thị **119.806** cạnh `document_links` trong xếp hạng.
  - Đánh giá IR đa giám khảo (đo độ đồng thuận Cohen's Kappa), mở rộng vận hành đa nút với Reverse Proxy HTTPS và bật lịch `APScheduler` định kỳ.
