# Số liệu Dữ liệu & Chỉ số Kỹ thuật — HUST Search Engine

## 1. Dữ liệu đã thu thập (`*.hust.edu.vn`)

| Chỉ số | Giá trị |
| --- | --- |
| Tài liệu sạch đã lập chỉ mục (`APPROVED` & `SYNCED`) | **3.964** *(lọc từ 4.113 bản ghi thô; khớp 100% PostgreSQL ↔ Lucene 10)* |
| Độ phủ tên miền con | **55** tên miền con sạch *(trước lọc: 62 / 106 hoạt động / 140 phát hiện)* |
| Định dạng tài liệu | **3.602** HTML (`90,9%`) · **362** PDF/Office/TXT qua Tika (`9,1%`, gồm `336` PDF, `18` PDF scan) |
| Chất lượng & siêu dữ liệu | TB **5.331** ký tự/tài liệu · `100%` tách từ · `93,8%` `intro` · `66,6%` ngày đăng · `63,8%` `inlink_text` |
| Đồ thị liên kết nội bộ | **89.345** cạnh liên kết sạch (`95,3%` có anchor text; đã xóa **4.993** liên kết xấu) |
| Hàng đợi (`crawl_frontier`) | **22.237** URL (`16.245` chờ · `4.390` xong · `1.512` bỏ qua · `90` lỗi = **0,40%**) |

## 2. Chỉ số kỹ thuật hệ thống

| Hạng mục | Thông số thực tế |
| --- | --- |
| Hạ tầng & dịch vụ | **4 container** Docker (Java 21/Spring Boot 3.4/Lucene 10.1.0, Python 3.12/Scrapy/Playwright/PyVi/Gensim, PostgreSQL 16, Tika 3.4.0) · **3 volume** · cổng LAN `:18080` |
| Hiệu năng Crawler | **132,6 phút** (4 chặng) · **4 worker** + **6 luồng** Tika · tốc độ `+534..+589` tài liệu/chặng · RAM **269,2 MiB** (`< 300 MiB`) |
| NLP & Xếp hạng BM25 | Tách từ PyVi (`/tokenize` timeout `500 ms`) · `PerFieldSimilarityWrapper` BM25 (`title` `0.8/0.30`, `intro` `1.0/0.50`, `content` `1.2/0.65`) · Term-level `DisjunctionMaxQuery` + `minimumShouldMatch` fallback · Phrase/Bigram & `"..."` exact boost · định tuyến `*_ascii` đối xứng cho truy vấn không dấu · `HubPenaltyQuery` (`0.15`) |
| Mở rộng truy vấn | **63** luật đồng nghĩa sạch (`28` thủ công + `35` Gensim lọc nhiễu trên **3.964** bài `APPROVED`, nạp nóng, gắn theo từng từ gốc `^0.38`) · PRF 2 bước kiểu RM3 (`1 + log(tf)`, `K=5`, `M=5`, `beta=0.35`, chặn drift bằng `MUST`) |
| Tốc độ & Đánh giá IR (`25` truy vấn) | **`+synonym+prf` tốt nhất**: `P@5 = 0.0560`, `MRR = 0.1438`, `NDCG@10 = 0.0569` · `+synonym` vượt `baseline` (`0.0482` vs `0.0396`, **+21,7%**) · `unaccented` tăng `0.0000 → 0.0206 / 0.0417` ở cả 4 cấu hình · độ trễ **`11,96–36,04 ms`** |

### Kết quả Benchmark IR 4 cấu hình (`evaluation/results.csv`)

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0480 | 0.0320 | 0.0243 | 0.0973 | 0.0396 | 11.96 |
| `+synonym` | 0.0560 | 0.0360 | 0.0287 | 0.1253 | 0.0482 | 14.60 |
| `+prf` | 0.0400 | 0.0360 | 0.0272 | 0.1291 | 0.0466 | 32.08 |
| **`+synonym+prf`** | **0.0560** | **0.0440** | **0.0345** | **0.1438** | **0.0569** | **36.04** |

## 3. Kết quả Kiểm duyệt Nội dung (Content Moderation Gate)

| Hạng mục | Kết quả |
| --- | --- |
| Tài liệu xấu đã lọc bỏ | **149** (`148 REJECTED` + `1 QUARANTINED` → `DELETED` trên cả PostgreSQL và Lucene 10) |
| Liên kết xấu đã xóa (2 chiều) | **4.993** cạnh trong `document_links` (`0` liên kết xấu còn sót) |
| URL frontier xấu bị chặn | **258** URL chờ chuyển `SKIPPED` *(tổng `407` mục frontier skip gồm cả 149 tài liệu xấu)* |
| Kiểm tra dương tính giả | **0 case** (giữ nguyên `83/83` bài học thuật `bme`, `bkcs`, `asiaccs2025`, `khoa-xxxvi`, `chiem-slot`, `PKU-CS-Summer-School`, hồ sơ CJK/Cyrillic) |
