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
| NLP & Xếp hạng BM25 | Tách từ PyVi (`/tokenize` timeout `500 ms`) · trọng số có dấu/không dấu: `title` `3.0/1.2`, `intro` `1.8/0.7`, `content` `1.0/0.4` + `is_hub` demotion |
| Mở rộng truy vấn | **328** luật đồng nghĩa (`28` thủ công + `300` Gensim train lại trên **3.964** bài `APPROVED`, nạp nóng) · PRF 2 bước (`K=5`, `M=5`, `beta=0.35`) |
| Tốc độ & Đánh giá IR (`25` truy vấn) | **`+prf` tốt nhất**: `P@5 = 0.0400` (`+66,7%`), `MRR = 0.0966` (`+31,3%`), `NDCG@10 = 0.0453` (`+20,5%`) · `+synonym` tăng `P@5` lên `0.0320` (`MRR = 0.0703`) · độ trễ `21,28–57,04 ms` |

## 3. Kết quả Kiểm duyệt Nội dung (Content Moderation Gate)

| Hạng mục | Kết quả |
| --- | --- |
| Tài liệu xấu đã lọc bỏ | **149** (`148 REJECTED` + `1 QUARANTINED` → `DELETED` trên cả PostgreSQL và Lucene 10) |
| Liên kết xấu đã xóa (2 chiều) | **4.993** cạnh trong `document_links` (`0` liên kết xấu còn sót) |
| URL frontier xấu bị chặn | **258** URL chờ chuyển `SKIPPED` *(tổng `407` mục frontier skip gồm cả 149 tài liệu xấu)* |
| Kiểm tra dương tính giả | **0 case** (giữ nguyên `83/83` bài học thuật `bme`, `bkcs`, `asiaccs2025`, `khoa-xxxvi`, `chiem-slot`, `PKU-CS-Summer-School`, hồ sơ CJK/Cyrillic) |
