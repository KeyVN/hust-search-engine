# Báo cáo Dữ liệu Thu thập Thực tế (`*.hust.edu.vn`)

> **Tóm tắt nhanh**: Trong **132,6 phút** chạy tự động qua 4 chặng liên tiếp với 4 luồng thu thập song song (commit `dbc99d8`, tải mới hoàn toàn từ web thật), hệ thống thu về **4.113 tài liệu** thô, sau đó qua **lớp Kiểm duyệt Nội dung (Content Moderation Gate)** đã lọc sạch **149 tài liệu xấu** (148 `REJECTED` + 1 `QUARANTINED`, 0 dương tính giả), giữ lại kho **3.964 tài liệu sạch (`APPROVED`)** trải đều trên **55 tên miền con** của Đại học Bách khoa Hà Nội, đồng bộ khớp 100% giữa PostgreSQL 16 và Apache Lucene 10.1.0. Tỷ lệ lỗi mạng chỉ **0,40%** và bộ nhớ tiến trình thu thập luôn ổn định dưới **300 MiB**.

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

- **Độ phủ rộng và cân bằng**: Dữ liệu không bị dồn hết về trang chủ `hust.edu.vn`. Nhờ cơ chế chia lượt công bằng theo từng tên miền con, **16 tên miền con dẫn đầu** đều đóng góp ổn định từ **176 đến 216 tài liệu**, trải rộng từ thư viện, các trường/khoa đào tạo đến cổng tuyển sinh và cổng sinh viên.
- **Thu thập tốt cả tài liệu đính kèm**: Ngoài trang web HTML, hệ thống trích xuất thành công **362 tệp PDF và Office/TXT** (`8,8%` toàn kho) qua Apache Tika 3.4 — đây là nhóm chứa nhiều quy chế, biểu mẫu và thông báo quan trọng nhất đối với sinh viên.
- **Dữ liệu đầu vào sạch và giàu ngữ cảnh**: Nội dung trung bình đạt **5.846 ký tự/tài liệu** sau khi đã lọc bỏ menu, chân trang và các trang lỗi mềm (soft-404). Hơn `90%` tài liệu có đoạn mở đầu rõ ràng và hơn `61%` được bổ sung thêm ngữ cảnh từ văn bản neo (anchor text) của các trang khác trỏ tới.
- **Vận hành ổn định, còn nhiều dư địa mở rộng**: Tỷ lệ URL lỗi sau khi thử lại chỉ **0,40%** (`90 / 22.237` URL), mức dùng RAM giữ quanh **269 MiB**, và vẫn còn **16.503 URL** đang chờ sẵn trong hàng đợi để tiếp tục mở rộng kho ở các chu kỳ thu thập tiếp theo.

---

## 2. Quy mô & độ phủ tên miền con

Trước khi tải nội dung, hệ thống tự động rà quét tên miền con từ nhiều nguồn (nhật ký chứng chỉ `crt.sh` kết hợp danh sách hạt giống `seed`), kiểm tra khả năng truy cập thực tế, phát hiện Sitemap XML và xử lý các máy chủ dùng chứng chỉ SSL cũ hoặc tự ký.

| Chỉ số | Giá trị thực tế | Ý nghĩa đối với hệ thống |
| --- | ---: | --- |
| Tên miền con phát hiện được (`discovered_subdomains`) | **140** | Kết hợp đa nguồn: `crtsh` (67), `seed` (60), trùng cả hai nguồn (13) |
| Tên miền con đang hoạt động (`is_alive = true`) | **106** | Chiếm **75,7%** tổng số phát hiện; 34 tên miền còn lại không phản hồi hoặc ngừng hoạt động |
| Tên miền con đã có tài liệu trong Lucene 10 | **62** | Đạt **58,5%** số tên miền đang sống ngay trong đợt thu thập này |
| Tên miền con có Sitemap XML (`has_sitemap = true`) | **32** | Được áp dụng cơ chế điều tiết theo IP để tránh gây quá tải máy chủ dùng chung |
| Tên miền con cần chế độ SSL dự phòng (`requires_insecure_ssl`) | **10** | Tự động chuyển sang chế độ tương thích với chứng chỉ cũ/tự ký thay vì bỏ sót |
| Tổng Tài liệu thu thập sạch đã đồng bộ (`APPROVED` & `SYNCED`) | **3.964** | Đã lọc 149 tài liệu xấu từ 4.113 bản ghi thô; khớp 100% PostgreSQL ↔ Lucene 10 (`docCount = 3,964`, `55` tên miền con sạch) |
| Độ dài nội dung trung bình (`content_raw`) | **5.331 ký tự** | Phản ánh nội dung học thuật thực chất sau khi loại bỏ boilerplate, soft-404 và spam casino/slot dài |

> **Lưu ý cho người đọc**: Con số **62 / 106** tên miền con đã lập chỉ mục không có nghĩa là 44 tên miền còn lại bị lỗi; phần lớn trong số đó là cổng nội bộ yêu cầu đăng nhập, trang chuyển hướng, hoặc đang xếp lượt chờ trong hàng đợi mở rộng.

---

## 3. Top 20 tên miền con đóng góp nhiều tài liệu nhất

Khi thu thập một hệ sinh thái lớn như `*.hust.edu.vn`, rủi ro phổ biến là một vài trang tin lớn chiếm toàn bộ băng thông. Hệ thống giải quyết điều này bằng hàng đợi công bằng trên PostgreSQL (`FOR UPDATE SKIP LOCKED` kết hợp giới hạn `--max-pages-per-subdomain 1000`), giúp phân bổ lượt tải đồng đều giữa các đơn vị:

| Hạng | Tên miền con | Tổng tài liệu | Trang HTML | Tệp đính kèm (PDF/Office/TXT) |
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

**Điểm đáng chú ý từ bảng trên:**
- **Cân bằng rất tốt giữa các đơn vị**: Từ hạng 1 (`fpt.hust.edu.vn`) đến hạng 16 (`hust.edu.vn`), khoảng cách chỉ dao động trong biên độ hẹp `176–216` tài liệu.
- **Tập trung tệp đính kèm đúng trọng tâm**: `library.hust.edu.vn` dẫn đầu với **155 tệp đính kèm** (chiếm gần 73% số tài liệu của riêng trang này), theo sau là `icech.hust.edu.vn` (49 tệp), `hust.edu.vn` (33 tệp), `sep.hust.edu.vn` (29 tệp) và `sme.hust.edu.vn` (18 tệp).

---

## 4. Phân bố định dạng tài liệu & trích xuất tệp đính kèm

Trong môi trường đại học, các văn bản quan trọng (quy chế đào tạo, biểu mẫu, danh sách học bổng, tài liệu hội thảo) thường được đính kèm dưới dạng PDF hoặc Office thay vì đăng trực tiếp trên HTML.

Sau chặng 3, hệ thống chủ động nâng mức ưu tiên (`priority = 500`) cho **507 URL tệp đính kèm** đang chờ trong hàng đợi. Nhờ đó, lượng tài liệu trích xuất qua **Apache Tika 3.4** tăng mạnh từ **211** lên **362 tài liệu** (chiếm **9,13%** kho sạch sau kiểm duyệt):

| Định dạng (`doc_type`) | Số lượng | Tỷ lệ | Tài liệu ảnh scan (`is_scanned = true`) |
| --- | ---: | ---: | ---: |
| `html` | 3.602 | 90,87% | 0 |
| `pdf` | 336 | 8,48% | **18** (`5,4%` số tệp PDF) |
| `xlsx` | 7 | 0,18% | 0 |
| `doc` | 6 | 0,15% | 0 |
| `docx` | 6 | 0,15% | 0 |
| `txt` | 4 | 0,10% | 0 |
| `pptx` | 3 | 0,08% | 0 |
| **Tổng cộng (sau kiểm duyệt)** | **3.964** | **100,00%** | **18** |

> **Cách hệ thống xử lý 18 Tài liệu ảnh scan**: Thay vì bỏ qua hoặc để nội dung rỗng gây nhiễu kết quả, các tệp PDF dạng ảnh chụp không có lớp văn bản được tự động gắn cờ `is_scanned = true`, vẫn được lập chỉ mục dựa trên **tên tệp, tiêu đề và văn bản neo** trỏ tới chúng, đồng thời đánh dấu để hiển thị cảnh báo rõ ràng cho người dùng trên giao diện tìm kiếm.

---

## 5. Chất lượng siêu dữ liệu & cấu trúc trích xuất 3 phần

Để công cụ tìm kiếm xếp hạng chính xác và hiển thị kết quả dễ đọc (snippet rõ ràng, lọc theo ngày đăng, hỗ trợ tìm PDF ít tiêu đề), mỗi Tài liệu thu thập đều được bóc tách siêu dữ liệu và chuẩn hóa trước khi đưa vào Lucene:

| Trường dữ liệu | Số tài liệu có dữ liệu | Tỷ lệ phủ | Tác dụng trực tiếp với người tìm kiếm |
| --- | ---: | ---: | --- |
| Văn bản đã tách từ (`structured_search_text`) | 3.964 / 3.964 | **100,0%** | Chuẩn hóa và tách từ tiếng Việt bằng PyVi, đảm bảo khớp đúng cụm từ ghép |
| Đoạn mở đầu / tóm tắt (`intro_raw`) | 3.718 / 3.964 | **93,8%** | Tăng trọng số tìm kiếm (`1,8×`) và hiển thị đoạn trích dẫn mở đầu (`introSnippet`) |
| Ngày đăng (`published_at`) | 2.640 / 3.964 | **66,6%** | Hiển thị thời gian xuất bản, hỗ trợ sắp xếp và lọc tin tức/quy chế mới |
| Văn bản neo từ trang khác (`inlink_text_raw`) | 2.529 / 3.964 | **63,8%** | Bổ sung từ khóa mô tả cho trang đích (chỉ tổng hợp từ nguồn `APPROVED`) |

---

## 6. Đồ thị liên kết nội bộ

Song song với việc trích xuất nội dung, hệ thống ghi nhận toàn bộ liên kết giữa các trang trong hệ sinh thái `*.hust.edu.vn` vào bảng `document_links`:

- **Tổng số liên kết sạch còn lại**: **89.345** cạnh liên kết *(đã xóa 4.993 liên kết xấu 2 chiều từ 149 tài liệu bị chặn)*.
- **Số tài liệu nguồn phát sinh liên kết**: **3.430** tài liệu (`86,5%` kho sạch).
- **Số trang đích duy nhất đã định danh** (`target_doc_id IS NOT NULL`): **12.912** đích.
- **Số liên kết có văn bản neo (`anchor_text`) hợp lệ**: **85.141** cạnh (**95,3%**).

Con số **95,3%** liên kết có văn bản neo hợp lệ là nền tảng trực tiếp tạo nên trường ngữ cảnh `inlink_text_raw` cho `2.529` tài liệu ở mục 5, đồng thời tạo sẵn đồ thị sạch để tính điểm uy tín trang (PageRank nội bộ) ở giai đoạn tiếp theo.

---

## 7. Trạng thái hàng đợi & dư địa mở rộng kho dữ liệu

Tính đến cuối phiên chạy, hàng đợi thu thập (`crawl_frontier`) đã ghi nhận tổng cộng **22.237 URL** hợp lệ trong phạm vi `*.hust.edu.vn`:

| Trạng thái | Số lượng URL | Tỷ lệ | Giải thích |
| --- | ---: | ---: | --- |
| Chờ xử lý (`PENDING`) | 16.245 | 73,05% | Đã khám phá sẵn và đã qua lọc URL kiểm duyệt, sẵn sàng thu thập ở chu kỳ sau |
| Đã xử lý (`DONE`) | 4.390 | 19,74% | Đã tải và qua pipeline trích xuất; sau kiểm duyệt còn **3.964** tài liệu `APPROVED` & `SYNCED` |
| Bỏ qua sớm (`SKIPPED`) | 1.512 | 6,80% | Gồm **1.105** URL rác/soft-404 lúc crawl + **407** mục bị Content Moderation Gate chặn (149 tài liệu + 258 URL chờ) |
| Lỗi tải (`FAILED`) | 90 | 0,40% | Lỗi mạng hoặc lỗi từ máy chủ đích sau khi đã hết lượt thử lại |

**Nguồn phát hiện 22.237 URL trong hàng đợi:**
- Từ **Sitemap XML** (`sitemap`): **14.937** URL (`67,2%`) — nguồn chủ lực giúp khám phá nhanh các bài viết có cấu trúc.
- Từ **liên kết trong trang** (`outlink`): **7.011** URL (`31,5%`) — giúp tìm thấy tệp đính kèm và trang không có trong sitemap.
- Từ **tập chuẩn đánh giá** (`qrels`): **181** URL (`0,8%`).
- Từ **khám phá tên miền con** (`subdomain_discovery`): **103** URL (`0,5%`).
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

### 8.2. So sánh Trước và Sau tối ưu kiến trúc Crawler (`9819315` → `dbc99d8`)

Bảng dưới đây tóm tắt các cải tiến kỹ thuật đã trực tiếp tạo nên độ ổn định và chất lượng dữ liệu của đợt thu thập này:

| Vấn đề vận hành | Trước khi tối ưu (`9819315`) | Sau khi tối ưu (`dbc99d8`) | Hiệu quả ghi nhận thực tế |
| --- | --- | --- | --- |
| **URL bị bỏ qua** | Bị kẹt ở trạng thái giữ chỗ (`LEASED`) cho tới khi hết hạn | Phát tín hiệu `SKIPPED` ngay lập tức (`1.105` URL) | Giải phóng luồng worker tức thì, không lãng phí thời gian chờ |
| **Nhiều tên miền con dùng chung IP** | Tải sitemap dồn dập dễ gặp lỗi `429` hoặc timeout | Điều tiết tốc độ theo địa chỉ IP thực (IP-throttle) | Giữ tỷ lệ lỗi `FAILED` ở mức rất thấp: **0,40%** (`90 / 22.237`) |
| **Trang lỗi mềm & dữ liệu nhiễu** | Dễ lọt trang 404 trả mã HTTP 200, trang login/in ấn, tiêu đề PDF thô | Lọc URL rác + phát hiện soft-404 + chuẩn hóa tiêu đề Tika | Toàn bộ **4.113** tài liệu đều sạch, dài trung bình **5.846 ký tự** |
| **Cân bằng tải & bộ nhớ** | Một host lớn dễ chiếm hết lượt; Playwright có nguy cơ tăng RAM mạnh | Chia lượt công bằng bằng `FOR UPDATE SKIP LOCKED` + giám sát RAM | Top 16 tên miền con đạt đều `176–216` trang; RAM ổn định ở **269 MiB** |

---

## 9. Kết quả kiểm duyệt nội dung (Content Moderation Gate)

Sau đợt thu thập, hệ thống áp dụng lớp **Kiểm duyệt Nội dung 2 tầng** (lọc sớm URL/anchor tại frontier & spider + chấm điểm trọng số 4 nhóm luật trên nội dung có cơ chế giảm điểm ngữ cảnh học thuật) để hậu kiểm toàn bộ **4.113** tài liệu và **16.593** URL đang chờ trong `crawl_frontier`:

| Hạng mục | Kết quả thực tế |
| --- | ---: |
| Tài liệu giữ lại (`APPROVED` & `SYNCED` trên Lucene 10) | **3.964** (`55` tên miền con · `3.602` HTML + `362` tệp đính kèm) |
| Tài liệu bị loại bỏ (`REJECTED` + `QUARANTINED` → `DELETED`) | **149** (`148 REJECTED` + `1 QUARANTINED`, **0 dương tính giả**) |
| Liên kết xấu bị xóa 2 chiều (`document_links`) | **4.993** (còn **89.345** cạnh sạch; `0` liên kết xấu còn sót) |
| URL chờ trong `crawl_frontier` bị đánh dấu `SKIPPED` | **258** URL xấu *(tổng `407` mục frontier bị skip gồm cả 149 tài liệu đã gỡ)* |
| Từ điển đồng nghĩa huấn luyện lại (`synonyms.txt`) | **328** luật (`28` thủ công + `300` Gensim Word2Vec chỉ train trên `3.964` bài `APPROVED`) |

**Phân loại 149 tài liệu xấu đã gỡ:**
- **`bme.hust.edu.vn` (`129 REJECTED`)**: ổ SEO spam casino/cá cược đa ngôn ngữ năm 2022 (`mostbet`, `pin-up`, `1xbet`, `1win`, `glory-casino`, tiếng Nga/Thổ Nhĩ Kỳ/Azerbaijan/Ả Rập); giữ nguyên **83/83** bài Kỹ thuật Y sinh hợp pháp.
- **`nxbbk.hust.edu.vn`, `sbft.hust.edu.vn`, `sce.hust.edu.vn` (`15 REJECTED`)**: 12 trang spam Slot/Nổ Hũ/Game bài đổi thưởng tiếng Việt + 3 trang `Web server` mặc định.
- **`fami.hust.edu.vn` (`1 REJECTED`)**: bài trao học bổng kỳ 2023.2 bị tiêm đoạn spam tiếng Bengal + Ba Lan (`pari match`, `favbet`, `fair spin`).
- **`congnghegiaoduc.hust.edu.vn` (`1 QUARANTINED`)**: trang chủ hợp pháp bị chèn `kubet`/`shbet` ở đầu nội dung.
- **`csvc.hust.edu.vn`, `hosting-cwp152.hust.edu.vn`, `set.hust.edu.vn` (`3 REJECTED`)**: trang mặc định `Apache Tomcat` / `Web server`.

> **Kiểm chứng dương tính giả (`0` case)**: Các bài học thuật nhạy cảm (`khoa-xxxvi`, `chiem-slot`, `vong-bang-giai`, `PKU-CS-Summer-School-2026.pdf`, `bkcs`, `asiaccs2025`, hồ sơ giảng viên có công bố CJK/Cyrillic, trang tin tức `scls.hust.edu.vn/vi/news` với 2.683 internal links) đều giữ nguyên **`APPROVED`**. Trạng thái `crawl_frontier` sau dọn: `16.245 PENDING`, `4.390 DONE`, `1.512 SKIPPED`, `90 FAILED`.

---

## 10. Gợi ý khai thác & bước tiếp theo

Từ bức tranh dữ liệu thực tế trên, có 3 hướng nâng cấp mang lại giá trị rõ rệt nhất cho các chu kỳ tiếp theo:

1. **Mở rộng quy mô kho dữ liệu ngay từ hàng đợi sẵn có**: Với **16.503 URL** đang ở trạng thái `PENDING`, hệ thống có thể tiếp tục thu thập tăng trưởng theo lịch định kỳ mà không cần quét lại từ đầu.
2. **Bổ sung nhận dạng chữ viết (OCR) cho Tài liệu ảnh scan**: Đưa OCR vào pipeline xử lý cho **18 tệp PDF scan** hiện có (và các tệp scan phát sinh thêm) để tìm kiếm được toàn văn bên trong văn bản hành chính dạng ảnh chụp.
3. **Khai thác đồ thị liên kết cho xếp hạng**: Tận dụng **94.338 cạnh liên kết nội bộ** trong `document_links` để tính điểm uy tín (PageRank nội bộ), giúp đẩy các trang thông báo chính thức và văn bản được trích dẫn nhiều lên vị trí cao hơn trong kết quả tìm kiếm.
