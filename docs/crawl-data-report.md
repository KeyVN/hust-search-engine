# Báo cáo Dữ liệu Thu thập Thực tế (`*.hust.edu.vn`)

> **Phiên thu thập**: Chạy tự động 4 chặng liên tiếp (`132.6 phút`, `4` worker song song, commit `dbc99d8`, tải mới 100% từ web thật — không nạp dữ liệu cũ).  
> **Cơ sở dữ liệu**: PostgreSQL 16 (`hust_search`) đồng bộ toàn phần sang Apache Lucene 10.1.0 (`docCount = 4,113`).

## 1. Tổng quan quy mô & độ phủ tên miền con

| Chỉ số | Giá trị thực tế | Ghi chú |
| --- | ---: | --- |
| Tổng subdomain phát hiện (`discovered_subdomains`) | **140** | `crtsh`: 67, `seed`: 60, `seed,crtsh`: 13 |
| Subdomain đang hoạt động (`is_alive = true`) | **106** | `75.7%` tổng số subdomain phát hiện |
| Subdomain đã lập chỉ mục trong Lucene 10 | **62** | `58.5%` số subdomain sống |
| Subdomain có Sitemap XML (`has_sitemap = true`) | **32** | Đã điều tiết theo IP (IP-throttle) tránh nghẽn |
| Subdomain cần SSL fallback (`requires_insecure_ssl`) | **10** | Tự động xử lý chứng chỉ cũ/tự ký |
| Tổng tài liệu sạch đã đồng bộ (`SYNCED`) | **4,113** | Khớp 100% với Lucene `docCount = 4,113` |
| Độ dài trung bình nội dung (`content_raw`) | **5,846 ký tự** | Đã lọc sạch boilerplate, menu, soft-404 |

## 2. Top 20 Subdomain theo số tài liệu đã lập chỉ mục

Cơ chế hàng đợi công bằng theo từng subdomain (`FOR UPDATE SKIP LOCKED` + `--max-pages-per-subdomain 1000`) giúp phân bố đều trên các trường/viện/khoa thay vì bị trang chủ `hust.edu.vn` chiếm trọn:

| # | Subdomain | Tổng tài liệu | HTML | Tệp đính kèm (PDF/Office/TXT) |
| ---: | --- | ---: | ---: | ---: |
| 1 | `fpt.hust.edu.vn` | 216 | 216 | 0 |
| 2 | `library.hust.edu.vn` | 213 | 58 | **155** |
| 3 | `seee.hust.edu.vn` | 212 | 211 | 1 |
| 4 | `bme.hust.edu.vn` | 212 | 211 | 1 |
| 5 | `soict.hust.edu.vn` | 210 | 199 | 11 |
| 6 | `fami.hust.edu.vn` | 209 | 196 | 13 |
| 7 | `svbk.hust.edu.vn` | 208 | 206 | 2 |
| 8 | `sep.hust.edu.vn` | 208 | 179 | 29 |
| 9 | `smse.hust.edu.vn` | 208 | 202 | 6 |
| 10 | `sem.hust.edu.vn` | 207 | 206 | 1 |
| 11 | `act.hust.edu.vn` | 204 | 204 | 0 |
| 12 | `sme.hust.edu.vn` | 203 | 185 | 18 |
| 13 | `fed.hust.edu.vn` | 196 | 191 | 5 |
| 14 | `scls.hust.edu.vn` | 189 | 189 | 0 |
| 15 | `ts.hust.edu.vn` | 181 | 181 | 0 |
| 16 | `hust.edu.vn` | 176 | 143 | 33 |
| 17 | `research.hust.edu.vn` | 141 | 141 | 0 |
| 18 | `srn.hust.edu.vn` | 129 | 126 | 3 |
| 19 | `icech.hust.edu.vn` | 116 | 67 | 49 |
| 20 | `icpt.hust.edu.vn` | 86 | 84 | 2 |

## 3. Phân bố định dạng tài liệu (`doc_type`) & Apache Tika

Sau chặng 3, hệ thống tự động nâng `priority = 500` cho `507` URL tệp đính kèm đang `PENDING`, giúp số lượng tài liệu trích xuất qua Apache Tika 3.4 tăng mạnh từ `211` lên **`362`** (`8.8%` toàn bộ kho):

| Định dạng (`doc_type`) | Số lượng | Tỷ lệ | PDF scan (`is_scanned = true`) |
| --- | ---: | ---: | ---: |
| `html` | 3,751 | 91.20% | 0 |
| `pdf` | 336 | 8.17% | **18** (`5.4%` số PDF) |
| `xlsx` | 7 | 0.17% | 0 |
| `doc` | 6 | 0.15% | 0 |
| `docx` | 6 | 0.15% | 0 |
| `txt` | 4 | 0.10% | 0 |
| `pptx` | 3 | 0.07% | 0 |
| **Tổng cộng** | **4,113** | **100.00%** | **18** |

## 4. Chất lượng siêu dữ liệu & Trích xuất 3 phần

| Trường siêu dữ liệu | Số tài liệu có dữ liệu | Tỷ lệ phủ | Vai trò trong tìm kiếm |
| --- | ---: | ---: | --- |
| `structured_search_text` | 4,113 / 4,113 | **100.0%** | Nội dung chuẩn hóa + tách từ tiếng Việt PyVi |
| `intro_raw` (đoạn dẫn/mở đầu) | 3,722 / 4,113 | **90.5%** | Trường `intro` trọng số `1.8×` + hiển thị `introSnippet` |
| `published_at` (ngày đăng) | 2,778 / 4,113 | **67.5%** | Hiển thị ngày xuất bản & sắp xếp/lọc theo thời gian |
| `inlink_text_raw` (anchor từ liên kết đến) | 2,528 / 4,113 | **61.5%** | Bổ sung ngữ cảnh cho trang đích và PDF ít tiêu đề |

## 5. Đồ thị liên kết nội bộ (`document_links`)

- **Tổng số cạnh liên kết**: **`94,338`** cạnh
- **Số tài liệu nguồn phát sinh liên kết**: **`3,573`** tài liệu (`86.9%` kho)
- **Số tài liệu đích được phân giải (`target_doc_id IS NOT NULL`)**: **`12,947`** đích duy nhất
- **Số cạnh có `anchor_text` hợp lệ**: **`90,127`** cạnh (`95.5%`) — nguồn dữ liệu trực tiếp tổng hợp `inlink_text_raw`.

## 6. Trạng thái hàng đợi `crawl_frontier` (`22,237` URL)

| Trạng thái | Số lượng | Tỷ lệ | Ý nghĩa |
| --- | ---: | ---: | --- |
| `PENDING` | 16,503 | 74.21% | Sẵn sàng tiếp tục mở rộng kho trong các phiên sau |
| `DONE` | 4,539 | 20.41% | Đã thu thập và xử lý hoàn tất |
| `SKIPPED` | 1,105 | 4.97% | Lọc sớm URL rác, soft-404, trang trùng/rỗng, ngoài phạm vi |
| `FAILED` | 90 | 0.40% | Lỗi mạng/máy chủ đích sau khi hết lượt thử lại |

**Nguồn khám phá URL trong Frontier**: `sitemap` (`14,937`), `outlink` (`7,011`), `qrels` (`181`), `subdomain_discovery` (`103`), `seed` (`5`).

## 7. Tiến độ 4 chặng & So sánh hiệu năng Crawler Trước/Sau tối ưu

### Nhật ký 4 chặng chạy thực tế (~132.6 phút)

| Chặng | Thời lượng | Workers | Tổng tài liệu (`SYNCED`) | Tài liệu mới/chặng | Subdomain | PDF | RAM `crawler-nlp` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Khởi đầu | 0m | 4 | 1,880 | — | 62 | — | 138.0 MiB |
| Chặng 1 | 22.5m | 4 | 2,414 | +534 | 62 | 122 | — |
| Chặng 2 | 29.2m | 4 | 2,961 | +547 | 62 | 164 | — |
| Chặng 3 (+boost 507 tệp) | 37.2m | 4 | 3,524 | +563 | 62 | 200 | **269.2 MiB** |
| Chặng 4 | 43.6m | 4 | **4,113** | +589 | 62 | **336** | < 300 MiB |

### So sánh Trước và Sau tối ưu kiến trúc Crawler (commit `9819315` → `dbc99d8`)

| Hạng mục | Trước tối ưu | Sau tối ưu (`dbc99d8`) | Tác động thực tế |
| --- | --- | --- | --- |
| Xử lý URL bị bỏ qua | Rơi vào trạng thái `LEASED` treo tới khi hết lease | Phát sự kiện `SKIPPED` tức thì (`1,105` URL) | Không lãng phí slot worker, giảm độ trễ giải phóng lease |
| Sitemap trên nhiều subdomain cùng IP | Gửi dồn dập dễ bị 429/timeout | IP-throttle theo địa chỉ IP thực | Duy trì tỷ lệ lỗi `FAILED` chỉ `0.40%` (`90/22,237`) |
| Lọc rác & Soft-404 | Lọt trang 404 trả HTTP 200, trang login/in ấn, tiêu đề PDF thô | Lọc URL rác + phát hiện soft-404 + chuẩn hóa tiêu đề Tika | `4,113` tài liệu sạch, trung bình `5,846` ký tự/tài liệu |
| Cân bằng subdomain & tài nguyên | 1 host lớn chiếm sóng, nguy cơ tràn RAM Playwright | `FOR UPDATE SKIP LOCKED` chia đều 62 subdomain + giám sát RAM | Top 16 subdomain đều đạt 176–216 trang; RAM giữ mức `269 MiB` |
