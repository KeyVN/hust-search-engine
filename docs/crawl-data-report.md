# Báo cáo Dữ liệu Thu thập Thực tế (`*.hust.edu.vn`)

> **Tóm tắt nhanh**: Qua **256,9 phút** thu thập thực tế (`132,6` phút đợt đầu + **`124,3` phút** crawl mở rộng nối tiếp trên commit `34bb9d9`, **không xóa volume**), hệ thống ghi nhận **5.268 tài liệu** thô, qua **lớp Kiểm duyệt Nội dung 2 tầng (Content Moderation Gate)** đã chặn sạch **181 tài liệu xấu** (180 `REJECTED` + 1 `QUARANTINED`, tăng thêm **+32** spam bị chặn tự động ngay lúc crawl, **0 tài liệu xấu mới lọt** khi hậu kiểm), giữ lại kho **5.087 tài liệu sạch (`APPROVED`)** trải đều trên **56 tên miền con** của Đại học Bách khoa Hà Nội, đồng bộ khớp 100% giữa PostgreSQL 16 và Apache Lucene 10.1.0. Tỷ lệ lỗi mạng chỉ **0,61%** và bộ nhớ tiến trình thu thập ổn định ở **314,4 MiB** sau crawl (`< 3 GiB`).

---

## Mục lục nhanh

1. [Điểm nổi bật của đợt thu thập](#1-điểm-nổi-bật-của-đợt-thu-thập)
2. [Quy mô & độ phủ tên miền con](#2-quy-mô--độ-phủ-tên-miền-con)
3. [Top 20 tên miền con đóng góp nhiều tài liệu nhất](#3-top-20-tên-miền-con-đóng-góp-nhiều-tài-liệu-nhất)
4. [Phân bố định dạng tài liệu & trích xuất tệp đính kèm](#4-phân-bố-định-dạng-tài-liệu--trích-xuất-tệp-đính-kèm)
5. [Chất lượng siêu dữ liệu & cấu trúc trích xuất 3 phần](#5-chất-lượng-siêu-dữ-liệu--cấu-trúc-trích-xuất-3-phần)
6. [Đồ thị liên kết nội bộ](#6-đồ-thị-liên-kết-nội-bộ)
7. [Trạng thái hàng đợi & dư địa mở rộng kho dữ liệu](#7-trạng-thái-hàng-đợi--dư-địa-mở-rộng-kho-dữ-liệu)
8. [Nhật ký 4 chặng chạy & hiệu quả sau khi tối ưu Crawler](#8-nhật-ký-4-chặng-chạy--hiệu-quả-sau-khi-tối-ưu-crawler)
9. [Kết quả kiểm duyệt nội dung (Content Moderation Gate)](#9-kết-quả-kiểm-duyệt-nội-dung-content-moderation-gate)
10. [Gợi ý khai thác & bước tiếp theo](#10-gợi-ý-khai-thác--bước-tiếp-theo)

---

## 1. Điểm nổi bật của đợt thu thập

Nếu bạn chỉ cần nắm nhanh chất lượng dữ liệu trước khi đi sâu vào từng bảng, đây là 4 kết quả quan trọng nhất:

- **Độ phủ rộng và cân bằng**: Dữ liệu không bị dồn hết về trang chủ `hust.edu.vn`. Nhờ cơ chế chia lượt công bằng theo từng tên miền con, **15 tên miền con dẫn đầu** đều đóng góp ổn định từ **205 đến 290 tài liệu**, trải rộng từ thư viện, các trường/khoa đào tạo đến cổng tuyển sinh và cổng sinh viên.
- **Thu thập tốt cả tài liệu đính kèm**: Ngoài trang web HTML, hệ thống trích xuất thành công **457 tệp PDF và Office/TXT** (`8,98%` toàn kho sạch) qua Apache Tika 3.4 — đây là nhóm chứa nhiều quy chế, biểu mẫu và thông báo quan trọng nhất đối với sinh viên.
- **Dữ liệu đầu vào sạch và giàu ngữ cảnh**: Nội dung trung bình đạt **5.121 ký tự/tài liệu** sau khi đã lọc bỏ menu, chân trang, trang lỗi mềm (soft-404) và spam dài. **93,9%** tài liệu có đoạn mở đầu rõ ràng và **66,2%** được bổ sung thêm ngữ cảnh từ văn bản neo (anchor text) của các trang khác trỏ tới.
- **Vận hành ổn định, còn nhiều dư địa mở rộng**: Tỷ lệ URL lỗi sau khi thử lại chỉ **0,61%** (`143 / 23.634` URL), mức dùng RAM sau crawl giữ quanh **314,4 MiB**, và vẫn còn **16.107 URL** đang chờ sẵn trong hàng đợi (trong đó đã nâng ưu tiên `priority = 500` cho **168 tệp đính kèm** mới phát hiện).

---

## 2. Quy mô & độ phủ tên miền con

Trước khi tải nội dung, hệ thống tự động rà quét tên miền con từ nhiều nguồn (nhật ký chứng chỉ `crt.sh` kết hợp danh sách hạt giống `seed`), kiểm tra khả năng truy cập thực tế, phát hiện Sitemap XML và xử lý các máy chủ dùng chứng chỉ SSL cũ hoặc tự ký.

| Chỉ số | Giá trị thực tế | Ý nghĩa đối với hệ thống |
| --- | ---: | --- |
| Tên miền con phát hiện được (`discovered_subdomains`) | **140** | Kết hợp đa nguồn: `crtsh` (67), `seed` (60), trùng cả hai nguồn (13) |
| Tên miền con đang hoạt động (`is_alive = true`) | **106** | Chiếm **75,7%** tổng số phát hiện; 34 tên miền còn lại không phản hồi hoặc ngừng hoạt động |
| Tên miền con đã có tài liệu sạch trong Lucene 10 | **56** | Đạt **52,8%** số tên miền đang sống *(trước khi lọc kiểm duyệt là 62 subdomain)* |
| Tên miền con có Sitemap XML (`has_sitemap = true`) | **32** | Được áp dụng cơ chế điều tiết theo IP để tránh gây quá tải máy chủ dùng chung |
| Tên miền con cần chế độ SSL dự phòng (`requires_insecure_ssl`) | **10** | Tự động chuyển sang chế độ tương thích với chứng chỉ cũ/tự ký thay vì bỏ sót |
| Tổng Tài liệu thu thập sạch đã đồng bộ (`APPROVED` & `SYNCED`) | **5.087** | Đã lọc 181 tài liệu xấu từ 5.268 bản ghi thô; khớp 100% PostgreSQL ↔ Lucene 10 (`docCount = 5.087`, `56` tên miền con sạch) |
| Độ dài nội dung trung bình (`content_raw`) | **5.121 ký tự** | Phản ánh nội dung học thuật thực chất sau khi loại bỏ boilerplate, soft-404 và spam casino/slot dài |

> **Lưu ý cho người đọc**: Con số **62 / 106** tên miền con đã lập chỉ mục không có nghĩa là 44 tên miền còn lại bị lỗi; phần lớn trong số đó là cổng nội bộ yêu cầu đăng nhập, trang chuyển hướng, hoặc đang xếp lượt chờ trong hàng đợi mở rộng.

---

## 3. Top 20 tên miền con đóng góp nhiều tài liệu nhất

Khi thu thập một hệ sinh thái lớn như `*.hust.edu.vn`, rủi ro phổ biến là một vài trang tin lớn chiếm toàn bộ băng thông. Hệ thống giải quyết điều này bằng hàng đợi công bằng trên PostgreSQL (`FOR UPDATE SKIP LOCKED` kết hợp giới hạn `--max-pages-per-subdomain 1000`), giúp phân bổ lượt tải đồng đều giữa các đơn vị:

| Hạng | Tên miền con | Tổng tài liệu | Trang HTML | Tệp đính kèm (PDF/Office/TXT) |
| ---: | --- | ---: | ---: | ---: |
| 1 | `fpt.hust.edu.vn` | 290 | 290 | 0 |
| 2 | `library.hust.edu.vn` | 289 | 58 | **231** |
| 3 | `smse.hust.edu.vn` | 286 | 280 | 6 |
| 4 | `sep.hust.edu.vn` | 285 | 239 | 46 |
| 5 | `svbk.hust.edu.vn` | 284 | 282 | 2 |
| 6 | `sme.hust.edu.vn` | 283 | 265 | 18 |
| 7 | `seee.hust.edu.vn` | 277 | 276 | 1 |
| 8 | `soict.hust.edu.vn` | 274 | 262 | 12 |
| 9 | `fami.hust.edu.vn` | 269 | 256 | 13 |
| 10 | `fed.hust.edu.vn` | 264 | 259 | 5 |
| 11 | `ts.hust.edu.vn` | 258 | 258 | 0 |
| 12 | `hust.edu.vn` | 255 | 222 | 33 |
| 13 | `scls.hust.edu.vn` | 255 | 254 | 1 |
| 14 | `sem.hust.edu.vn` | 230 | 229 | 1 |
| 15 | `act.hust.edu.vn` | 205 | 205 | 0 |
| 16 | `bme.hust.edu.vn` | 156 | 155 | 1 |
| 17 | `research.hust.edu.vn` | 141 | 141 | 0 |
| 18 | `srn.hust.edu.vn` | 129 | 126 | 3 |
| 19 | `icech.hust.edu.vn` | 116 | 67 | 49 |
| 20 | `icpt.hust.edu.vn` | 86 | 84 | 2 |

**Điểm đáng chú ý từ bảng trên:**
- **Cân bằng rất tốt giữa các đơn vị**: Từ hạng 1 (`fpt.hust.edu.vn`) đến hạng 15 (`act.hust.edu.vn`), biên độ dao động ổn định trong khoảng `205–290` tài liệu sạch.
- **Tập trung tệp đính kèm đúng trọng tâm**: `library.hust.edu.vn` dẫn đầu với **231 tệp đính kèm** (chiếm gần 80% số tài liệu của riêng trang này), theo sau là `icech.hust.edu.vn` (49 tệp), `sep.hust.edu.vn` (46 tệp), `hust.edu.vn` (33 tệp) và `sme.hust.edu.vn` (18 tệp).
- **`bme.hust.edu.vn` hoàn toàn sạch**: Toàn bộ `161` bài SEO spam casino/cá cược đã bị chặn/loại bỏ, chỉ giữ lại **156 bài học thuật Kỹ thuật Y sinh hợp pháp**.

---

## 4. Phân bố định dạng tài liệu & trích xuất tệp đính kèm

Trong môi trường đại học, các văn bản quan trọng (quy chế đào tạo, biểu mẫu, danh sách học bổng, tài liệu hội thảo) thường được đính kèm dưới dạng PDF hoặc Office thay vì đăng trực tiếp trên HTML.

Nhờ cơ chế ưu tiên tệp đính kèm (`priority = 500`), lượng tài liệu trích xuất qua **Apache Tika 3.4** tiếp tục tăng từ **362** lên **457 tài liệu** (chiếm **8,98%** kho sạch sau kiểm duyệt), và cuối đợt nối tiếp đã tiếp tục nâng ưu tiên thêm **168 URL tệp đính kèm** đang chờ trong `crawl_frontier`:

| Định dạng (`doc_type`) | Số lượng | Tỷ lệ | Tài liệu ảnh scan (`is_scanned = true`) |
| --- | ---: | ---: | ---: |
| `html` | 4.630 | 91,02% | 0 |
| `pdf` | 426 | 8,37% | **18** (`4,2%` số tệp PDF) |
| `docx` | 9 | 0,18% | 0 |
| `xlsx` | 8 | 0,16% | 0 |
| `doc` | 6 | 0,12% | 0 |
| `pptx` | 4 | 0,08% | 0 |
| `txt` | 4 | 0,08% | 0 |
| **Tổng cộng (sau kiểm duyệt)** | **5.087** | **100,00%** | **18** |

> **Cách hệ thống xử lý 18 Tài liệu ảnh scan**: Thay vì bỏ qua hoặc để nội dung rỗng gây nhiễu kết quả, các tệp PDF dạng ảnh chụp không có lớp văn bản được tự động gắn cờ `is_scanned = true`, vẫn được lập chỉ mục dựa trên **tên tệp, tiêu đề và văn bản neo** trỏ tới chúng, đồng thời đánh dấu để hiển thị cảnh báo rõ ràng cho người dùng trên giao diện tìm kiếm.

---

## 5. Chất lượng siêu dữ liệu & cấu trúc trích xuất 3 phần

Để công cụ tìm kiếm xếp hạng chính xác và hiển thị kết quả dễ đọc (snippet rõ ràng, lọc theo ngày đăng, hỗ trợ tìm PDF ít tiêu đề), mỗi Tài liệu thu thập đều được bóc tách siêu dữ liệu và chuẩn hóa trước khi đưa vào Lucene:

| Trường dữ liệu | Số tài liệu có dữ liệu | Tỷ lệ phủ | Tác dụng trực tiếp với người tìm kiếm |
| --- | ---: | ---: | --- |
| Văn bản đã tách từ (`structured_search_text`) | 5.087 / 5.087 | **100,0%** | Chuẩn hóa và tách từ tiếng Việt bằng PyVi, đảm bảo khớp đúng cụm từ ghép |
| Đoạn mở đầu / tóm tắt (`intro_raw`) | 4.778 / 5.087 | **93,9%** | Tăng trọng số tìm kiếm (`1,8×`) và hiển thị đoạn trích dẫn mở đầu (`introSnippet`) |
| Ngày đăng (`published_at`) | 3.411 / 5.087 | **67,1%** | Hiển thị thời gian xuất bản, hỗ trợ sắp xếp và lọc tin tức/quy chế mới |
| Văn bản neo từ trang khác (`inlink_text_raw`) | 3.370 / 5.087 | **66,2%** | Bổ sung từ khóa mô tả cho trang đích (chỉ tổng hợp từ nguồn `APPROVED`) |

---

## 6. Đồ thị liên kết nội bộ

Song song với việc trích xuất nội dung, hệ thống ghi nhận toàn bộ liên kết giữa các trang trong hệ sinh thái `*.hust.edu.vn` vào bảng `document_links`:

- **Tổng số liên kết sạch còn lại**: **119.806** cạnh liên kết *(đã loại bỏ sạch các liên kết xấu 2 chiều từ 181 tài liệu bị chặn)*.
- **Số tài liệu nguồn phát sinh liên kết**: **4.445** tài liệu (`87,4%` kho sạch).
- **Số trang đích duy nhất đã định danh** (`target_doc_id IS NOT NULL`): **15.726** đích.
- **Số liên kết có văn bản neo (`anchor_text`) hợp lệ**: **114.166** cạnh (**95,3%**).

Con số **95,3%** liên kết có văn bản neo hợp lệ là nền tảng trực tiếp tạo nên trường ngữ cảnh `inlink_text_raw` cho `3.370` tài liệu ở mục 5, đồng thời tạo sẵn đồ thị sạch để tính điểm uy tín trang (PageRank nội bộ) ở giai đoạn tiếp theo.

---

## 7. Trạng thái hàng đợi & dư địa mở rộng kho dữ liệu

Tính đến cuối đợt crawl nối tiếp, hàng đợi thu thập (`crawl_frontier`) đã ghi nhận tổng cộng **23.634 URL** hợp lệ trong phạm vi `*.hust.edu.vn`:

| Trạng thái | Số lượng URL | Tỷ lệ | Giải thích |
| --- | ---: | ---: | --- |
| Chờ xử lý (`PENDING`) | 16.107 | 68,15% | Đã khám phá sẵn và đã qua lọc URL kiểm duyệt (gồm `168` tệp đính kèm vừa nâng `priority = 500`) |
| Đã xử lý (`DONE`) | 5.570 | 23,57% | Đã tải và qua pipeline trích xuất; sau kiểm duyệt còn **5.087** tài liệu `APPROVED` & `SYNCED` |
| Bỏ qua sớm (`SKIPPED`) | 1.814 | 7,68% | Gồm URL rác/soft-404 lúc crawl và **439** mục `moderation_blocked` (181 tài liệu + 258 URL chờ) |
| Lỗi tải (`FAILED`) | 143 | 0,61% | Lỗi mạng hoặc lỗi từ máy chủ đích sau khi đã hết lượt thử lại |

**Nguồn phát hiện 23.634 URL trong hàng đợi:**
- Từ **Sitemap XML** (`sitemap`): **14.937** URL (`63,2%`) — nguồn chủ lực giúp khám phá nhanh các bài viết có cấu trúc.
- Từ **liên kết trong trang** (`outlink`): **8.408** URL (`35,6%`) — giúp tìm thấy tệp đính kèm và trang không có trong sitemap.
- Từ **tập chuẩn đánh giá** (`qrels`): **181** URL (`0,8%`).
- Từ **khám phá tên miền con** (`subdomain_discovery`): **103** URL (`0,4%`).
- Từ **danh sách hạt giống** (`seed`): **5** URL (`0,02%`).

---

## 8. Nhật ký 4 chặng chạy & hiệu quả sau khi tối ưu Crawler

### 8.1. Tiến độ thực tế qua 4 chặng liên tiếp (`132,6 phút`)

Trong giai đoạn đo đạc 4 chặng liên tiếp, hệ thống nâng quy mô kho từ mốc **1.880** lên **4.113** tài liệu sạch (tăng thêm **+2.233** tài liệu mới). Tốc độ bổ sung tài liệu duy trì rất đều qua từng chặng (`+534` đến `+589` tài liệu/chặng), trong khi mức tiêu thụ RAM của `crawler-nlp` vẫn kiểm soát chặt dưới `300 MiB`:

| Chặng | Thời lượng | Workers | Tổng tài liệu (`SYNCED`) | Tăng thêm / chặng | Số tên miền con | Số tệp PDF | RAM `crawler-nlp` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mốc khởi đầu | 0 phút | 4 | 1.880 | — | 62 | — | 138,0 MiB |
| Chặng 1 | 22,5 phút | 4 | 2.414 | +534 | 62 | 122 | — |
| Chặng 2 | 29,2 phút | 4 | 2.961 | +547 | 62 | 164 | — |
| Chặng 3 *(ưu tiên 507 tệp đính kèm)* | 37,2 phút | 4 | 3.524 | +563 | 62 | 200 | **269,2 MiB** |
| Chặng 4 | 43,6 phút | 4 | **4.113** | +589 | 62 | **336** | < 300 MiB |

### 8.1b. Đợt crawl mở rộng nối tiếp (`124,3 phút`, commit `34bb9d9`, sau kiểm duyệt nội dung)

Khởi chạy nối tiếp từ mốc kho sạch **`3.964` tài liệu** (`APPROVED & SYNCED`, **không xóa volume**), tích hợp sẵn **Content Moderation Gate 2 tầng** trực tiếp trong lúc thu thập:

| Chặng | Thời lượng | Workers | Tổng tài liệu sạch (`SYNCED`) | Tăng thêm / chặng | Subdomain sạch | PDF | Spam bị chặn thêm | RAM `crawler-nlp` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mốc đầu Pha 1 | 0 phút | 4 | 3.964 | — | 55 | 336 | — (mốc: 149) | 107,4 MiB |
| Chặng 1 (nối tiếp) | 50,5 phút | 4 | 4.517 | +553 | 56 | 390 | +12 (`161`) | — |
| Chặng 2 (nối tiếp) *(boost 168 tệp đính kèm)* | 73,2 phút | 4 | **5.087** | +570 | **56** | **426** | +20 (`181`) | **314,4 MiB** |

Tổng cộng đợt nối tiếp tăng **`+1.123`** tài liệu sạch (**`3.964 → 5.087`**), mở rộng thêm `90` PDF (`336 → 426`), `30.461` liên kết nội bộ sạch (`89.345 → 119.806`), và tự động chặn đứng **`+32`** tài liệu spam ngay tại cổng kiểm duyệt.

### 8.2. So sánh Trước và Sau tối ưu kiến trúc Crawler (`9819315` → `dbc99d8`)

Bảng dưới đây tóm tắt các cải tiến kỹ thuật đã trực tiếp tạo nên độ ổn định và chất lượng dữ liệu của đợt thu thập này:

| Vấn đề vận hành | Trước khi tối ưu (`9819315`) | Sau khi tối ưu (`dbc99d8`) | Hiệu quả ghi nhận thực tế |
| --- | --- | --- | --- |
| **URL bị bỏ qua** | Bị kẹt ở trạng thái giữ chỗ (`LEASED`) cho tới khi hết hạn | Phát tín hiệu `SKIPPED` ngay lập tức (`1.105` URL) | Giải phóng luồng worker tức thì, không lãng phí thời gian chờ |
| **Nhiều tên miền con dùng chung IP** | Tải sitemap dồn dập dễ gặp lỗi `429` hoặc timeout | Điều tiết tốc độ theo địa chỉ IP thực (IP-throttle) | Giữ tỷ lệ lỗi `FAILED` ở mức rất thấp: **0,40%** (`90 / 22.237`) |
| **Trang lỗi mềm & dữ liệu nhiễu** | Dễ lọt trang 404 trả mã HTTP 200, trang login/in ấn, tiêu đề PDF thô | Lọc URL rác + phát hiện soft-404 + chuẩn hóa tiêu đề Tika | **4.113** tài liệu giai đoạn đầu đạt chuẩn trích xuất HTML/Tika, dài trung bình **5.846 ký tự** *(trước bước kiểm duyệt spam ở Mục 9)* |
| **Cân bằng tải & bộ nhớ** | Một host lớn dễ chiếm hết lượt; Playwright có nguy cơ tăng RAM mạnh | Chia lượt công bằng bằng `FOR UPDATE SKIP LOCKED` + giám sát RAM | Top 16 tên miền con đạt đều `176–216` trang; RAM ổn định ở **269 MiB** |

---

## 9. Kết quả kiểm duyệt nội dung (Content Moderation Gate)

Sau đợt thu thập, hệ thống áp dụng lớp **Kiểm duyệt Nội dung 2 tầng** (lọc sớm URL/anchor tại frontier & spider + chấm điểm trọng số 4 nhóm luật trên nội dung có cơ chế giảm điểm ngữ cảnh học thuật) để hậu kiểm toàn bộ **4.113** tài liệu và **16.593** URL đang chờ trong `crawl_frontier`:

| Hạng mục | Kết quả thực tế |
| --- | ---: |
| Tài liệu giữ lại (`APPROVED` & `SYNCED` trên Lucene 10) | **5.087** (`56` tên miền con · `4.630` HTML + `457` tệp đính kèm) |
| Tài liệu bị loại bỏ tổng cộng (`REJECTED` + `QUARANTINED` → `DELETED`) | **181** (`180 REJECTED` + `1 QUARANTINED`, **0 dương tính giả**) |
| Tài liệu xấu chặn tự động thêm trong đợt crawl nối tiếp (`124,3` phút) | **+32** (`149 → 181`, toàn bộ thuộc `bme.hust.edu.vn`: `129 → 161`) |
| Hậu kiểm toàn kho sau crawl (`moderate_docs --dry-run`) | **`0` tài liệu xấu mới lọt** · **`0` URL frontier xấu còn chờ** (`5.268` docs, `16.250` URL) |
| URL frontier bị đánh dấu `moderation_blocked` | **439** mục *(tăng `+32` từ `407`: `181` tài liệu đã gỡ + `258` URL chờ)* |
| Truy vấn kiểm chứng spam live (`kubet`, `mostbet`, `nohu`, `1xbet`) | **`0` kết quả** (`totalHits = 0`) trên cả 4 truy vấn |
| Từ điển đồng nghĩa huấn luyện lại (`synonyms.txt`) | **69** luật sạch (`28` thủ công + `41` Gensim trên `250.069` câu của `5.087` bài `APPROVED`) |

**Phân loại 181 tài liệu xấu đã gỡ/chặn:**
- **`bme.hust.edu.vn` (`161 REJECTED`)**: ổ SEO spam casino/cá cược đa ngôn ngữ năm 2022 (`mostbet`, `pin-up`, `1xbet`, `1win`, `glory-casino`, tiếng Nga/Thổ Nhĩ Kỳ/Azerbaijan/Ả Rập; `+32` bài mới bị chặn tự động ngay trong đợt crawl nối tiếp); giữ nguyên **156** bài Kỹ thuật Y sinh hợp pháp.
- **`nxbbk.hust.edu.vn`, `sbft.hust.edu.vn`, `sce.hust.edu.vn` (`15 REJECTED`)**: 12 trang spam Slot/Nổ Hũ/Game bài đổi thưởng tiếng Việt + 3 trang `Web server` mặc định.
- **`fami.hust.edu.vn` (`1 REJECTED`)**: bài trao học bổng kỳ 2023.2 bị tiêm đoạn spam tiếng Bengal + Ba Lan (`pari match`, `favbet`, `fair spin`).
- **`congnghegiaoduc.hust.edu.vn` (`1 QUARANTINED`)**: trang chủ hợp pháp bị chèn `kubet`/`shbet` ở đầu nội dung.
- **`csvc.hust.edu.vn`, `hosting-cwp152.hust.edu.vn`, `set.hust.edu.vn` (`3 REJECTED`)**: trang mặc định `Apache Tomcat` / `Web server`.

> **Kiểm chứng dương tính giả (`0` case)**: Các bài học thuật nhạy cảm (`khoa-xxxvi`, `chiem-slot`, `vong-bang-giai`, `PKU-CS-Summer-School-2026.pdf`, `bkcs`, `asiaccs2025`, hồ sơ giảng viên có công bố CJK/Cyrillic, trang tin tức `scls.hust.edu.vn/vi/news`) đều giữ nguyên **`APPROVED`**. Trạng thái `crawl_frontier` mới nhất: `16.107 PENDING`, `5.570 DONE`, `1.814 SKIPPED`, `143 FAILED`.

---

## 10. Gợi ý khai thác & bước tiếp theo

Từ bức tranh dữ liệu thực tế trên, có 3 hướng nâng cấp mang lại giá trị rõ rệt nhất cho các chu kỳ tiếp theo:

1. **Mở rộng quy mô kho dữ liệu ngay từ hàng đợi sẵn có**: Với **16.107 URL** đang ở trạng thái `PENDING` (trong đó có **168 tệp đính kèm** mới nâng `priority = 500`), hệ thống có thể tiếp tục thu thập tăng trưởng theo lịch định kỳ mà không cần quét lại từ đầu.
2. **Bổ sung nhận dạng chữ viết (OCR) cho Tài liệu ảnh scan**: Đưa OCR vào pipeline xử lý cho **18 tệp PDF scan** hiện có (và các tệp scan phát sinh thêm) để tìm kiếm được toàn văn bên trong văn bản hành chính dạng ảnh chụp.
3. **Khai thác đồ thị liên kết cho xếp hạng**: Tận dụng **119.806 cạnh liên kết nội bộ sạch** trong `document_links` để tính điểm uy tín (PageRank nội bộ), giúp đẩy các trang thông báo chính thức và văn bản được trích dẫn nhiều lên vị trí cao hơn trong kết quả tìm kiếm.
