# Số liệu Dữ liệu & Chỉ số Kỹ thuật — HUST Search Engine

## 1. Dữ liệu đã thu thập (`*.hust.edu.vn`)

| Chỉ số | Giá trị |
| --- | --- |
| Tài liệu sạch đã lập chỉ mục (`APPROVED` & `SYNCED`) | **5.087** *(tăng `+1.123` từ `3.964`; lọc từ `5.268` bản ghi thô; khớp 100% PostgreSQL ↔ Lucene 10)* |
| Độ phủ tên miền con | **56** tên miền con sạch *(106 hoạt động / 140 phát hiện; trước lọc có 62 subdomain)* |
| Định dạng tài liệu | **4.630** HTML (`91,0%`) · **457** PDF/Office/TXT qua Tika (`9,0%`, gồm `426` PDF, `18` PDF scan, `9` docx, `8` xlsx, `6` doc, `4` pptx, `4` txt) |
| Chất lượng & siêu dữ liệu | TB **5.121** ký tự/tài liệu · `100,0%` tách từ · `93,9%` `intro` · `67,1%` ngày đăng · `66,2%` `inlink_text` |
| Đồ thị liên kết nội bộ | **119.806** cạnh liên kết sạch (`95,3%` có anchor text; `4.445` nguồn; `15.726` đích đã định danh) |
| Hàng đợi (`crawl_frontier`) | **23.634** URL (`16.107` chờ · `5.570` xong · `1.814` bỏ qua · `143` lỗi = **0,61%**) |

## 2. Chỉ số kỹ thuật hệ thống

| Hạng mục | Thông số thực tế |
| --- | --- |
| Hạ tầng & dịch vụ | **4 container** Docker (Java 21/Spring Boot 3.4/Lucene 10.1.0, Python 3.12/Scrapy/Playwright/PyVi/Gensim, PostgreSQL 16, Tika 3.4.0) · **3 volume** · cổng LAN `:18080` |
| Hiệu năng Crawler | **256,9 phút** tích lũy (`132,6` phút đợt 1 + `124,3` phút đợt nối tiếp commit `34bb9d9`) · **4 worker** + **6 luồng** Tika · tốc độ đợt 2: `+553 / +570` tài liệu sạch/chặng · RAM sau crawl **314,4 MiB** (`< 3 GiB`) |
| NLP & Xếp hạng BM25 | Tách từ PyVi (`/tokenize` timeout `500 ms`) · `PerFieldSimilarityWrapper` BM25 (`title` `0.8/0.30`, `intro` `1.0/0.50`, `content` `1.2/0.65`) · Term-level `DisjunctionMaxQuery` + `minimumShouldMatch` fallback · Phrase/Bigram & `"..."` exact boost · định tuyến `*_ascii` đối xứng cho truy vấn không dấu · `HubPenaltyQuery` (`0.15`) |
| Mở rộng truy vấn | **69** luật đồng nghĩa sạch (`28` thủ công + `41` Gensim trên `250.069` câu tách từ của **5.087** bài `APPROVED`, nạp nóng, gắn theo từng từ gốc `^0.38`) · PRF 2 bước kiểu RM3 (`1 + log(tf)`, `K=5`, `M=5`, `beta=0.45`, chặn drift bằng `MUST`) |
| Tốc độ & Đánh giá IR (`25` truy vấn) | **`qrels_live.json` (TREC Blind Pooling, độ phủ 100%)**: `+synonym` đạt `P@5 = 0.8160`, `P@10 = 0.8240`, `NDCG@10 = 0.6881` (`16,56 ms`); `+synonym+prf` đạt `MRR = 0.8780` (`45,08 ms`); `specialized` đạt `MRR = 1.0000` ở cả 4 cấu hình · **`qrels.json` cũ (độ phủ 28,2%)**: `+synonym+prf` tốt nhất (`NDCG@10 = 0.0458`, **+29,4%** vs `baseline` `0.0354`) |

### Kết quả Benchmark IR trên `evaluation/qrels_live.json` (TREC Blind Pooling — độ phủ 100%, `evaluation/results_live.csv`)

> Pool mù gồm **603** cặp `(query_id, url)` (hợp Top-15 × 4 cấu hình + 5 ứng viên trực tiếp PostgreSQL/truy vấn; `231` nhãn `2`, `222` nhãn `1`, `150` nhãn `0`; `0` URL chưa chấm trong Top-10).

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.7760 | 0.7920 | 0.4702 | 0.8713 | 0.6596 | 13.92 |
| **`+synonym`** | **0.8160** | **0.8240** | **0.4836** | 0.8747 | **0.6881** | **16.56** |
| `+prf` | 0.7760 | 0.7800 | 0.4643 | 0.8693 | 0.6389 | 36.08 |
| **`+synonym+prf`** | **0.8160** | 0.8160 | 0.4796 | **0.8780** | 0.6723 | 45.08 |

### Kết quả Benchmark IR trên tập cố định cũ `evaluation/qrels.json` (độ phủ 28,2% — so chiếu lịch sử, `evaluation/results.csv`)

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0320 | 0.0280 | 0.0214 | 0.0900 | 0.0354 | 13.88 |
| `+synonym` | 0.0320 | 0.0320 | 0.0243 | 0.1167 | 0.0424 | 17.48 |
| `+prf` | 0.0320 | 0.0280 | 0.0214 | 0.1140 | 0.0390 | 43.04 |
| **`+synonym+prf`** | **0.0400** | **0.0320** | **0.0259** | **0.1267** | **0.0458** | **49.68** |

## 3. Kết quả Kiểm duyệt Nội dung (Content Moderation Gate)

| Hạng mục | Kết quả |
| --- | --- |
| Tài liệu xấu đã lọc bỏ (tổng tích lũy) | **181** (`180 REJECTED` + `1 QUARANTINED` → `DELETED` trên cả PostgreSQL và Lucene 10) |
| Tài liệu xấu chặn tự động thêm trong đợt crawl nối tiếp | **+32** (`149 → 181`, toàn bộ thuộc ổ spam `bme.hust.edu.vn`: `129 → 161`, bị chặn ngay khi crawl) |
| Hậu kiểm toàn kho sau crawl (`moderate_docs --dry-run`) | **`0` tài liệu xấu mới lọt** · **`0` URL frontier xấu còn chờ** (quét `5.268` tài liệu & `16.250` URL frontier) |
| URL frontier xấu bị chặn (`moderation_blocked%`) | **439** mục *(tăng `+32` từ `407`; gồm `181` tài liệu đã gỡ + `258` URL chờ)* |
| Kiểm chứng truy vấn spam live | `"kubet"`, `"mostbet"`, `"nohu"`, `"1xbet"` đều trả về **`0` kết quả** (`totalHits = 0`) |
| Kiểm tra dương tính giả | **0 case** (giữ nguyên các bài học thuật nhạy cảm `bme`, `bkcs`, `asiaccs2025`, `khoa-xxxvi`, `chiem-slot`, `PKU-CS-Summer-School`, hồ sơ CJK/Cyrillic) |
