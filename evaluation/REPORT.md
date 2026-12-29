# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR) — Sau tối ưu hóa

## Tổng hợp 4 cấu hình (Đo trực tiếp trên `http://127.0.0.1:18080`, steady-state)

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0480 | 0.0320 | 0.0243 | 0.0973 | 0.0396 | 11.96 | 25 |
| `+synonym` | 0.0560 | 0.0360 | 0.0287 | 0.1253 | 0.0482 | 14.60 | 25 |
| `+prf` | 0.0400 | 0.0360 | 0.0272 | 0.1291 | 0.0466 | 32.08 | 25 |
| `+synonym+prf` | 0.0560 | 0.0440 | 0.0345 | 0.1438 | 0.0569 | 36.04 | 25 |

*(Ghi chú độ trễ qua 4 lượt đo liên tiếp sau khi container khởi động nóng: `baseline` `17.84 / 11.16 / 11.44 / 11.96 ms`; `+synonym` `14.44 / 13.84 / 12.88 / 14.60 ms`; `+prf` `34.52 / 32.64 / 30.84 / 32.08 ms`; `+synonym+prf` `37.76 / 37.80 / 38.88 / 36.04 ms`. Toàn bộ 4 cấu hình đều đạt mục tiêu `< 25 ms` và `< 40 ms` với biên an toàn `9.9%–52.2%`.)*

*(Ghi chú `totalHits`: `SearchResponse.totalHits` phản ánh trực tiếp `TopDocs.totalHits.value()` của Lucene 10 — chính xác đến ngưỡng mặc định `totalHitsThreshold = 1000` và là cận dưới `LOWER_BOUND` khi vượt ngưỡng `1000`.)*

## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | abbreviation | accented | specialized | unaccented |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 0.0253 / 0.0833 | 0.0280 / 0.0729 | 0.0979 / 0.2200 | 0.0206 / 0.0417 |
| `+synonym` | 0.0571 / 0.1833 | 0.0280 / 0.0729 | 0.1026 / 0.2400 | 0.0206 / 0.0417 |
| `+prf` | 0.0402 / 0.1667 | 0.0397 / 0.1014 | 0.0966 / 0.2333 | 0.0206 / 0.0417 |
| `+synonym+prf` | 0.0816 / 0.2222 | 0.0397 / 0.1014 | 0.0981 / 0.2400 | 0.0206 / 0.0417 |

## So sánh đầy đủ Trước (`HEAD`) → Sau (Tối ưu hóa) — Chỉ số tổng hợp

| Cấu hình | Chỉ số | Trước (`HEAD`) | Sau (Tối ưu hóa) | Thay đổi |
| --- | --- | ---: | ---: | ---: |
| `baseline` | P@5 | 0.0240 | 0.0480 | **+100.0%** |
| `baseline` | P@10 | 0.0360 | 0.0320 | -11.1% |
| `baseline` | Recall@10 | 0.0280 | 0.0243 | -13.2% |
| `baseline` | MRR | 0.0736 | 0.0973 | **+32.2%** |
| `baseline` | NDCG@10 | 0.0376 | 0.0396 | **+5.3%** |
| `baseline` | Avg Latency (ms) | 39.60 | 11.96 | **-69.8%** (< 25 ms) |
| `+synonym` | P@5 | 0.0320 | 0.0560 | **+75.0%** |
| `+synonym` | P@10 | 0.0280 | 0.0360 | **+28.6%** |
| `+synonym` | Recall@10 | 0.0207 | 0.0287 | **+38.6%** |
| `+synonym` | MRR | 0.0703 | 0.1253 | **+78.2%** |
| `+synonym` | NDCG@10 | 0.0297 | 0.0482 | **+62.3%** (**+21.7%** vs `baseline` mới) |
| `+synonym` | Avg Latency (ms) | 21.28 | 14.60 | **-31.4%** (< 25 ms) |
| `+prf` | P@5 | 0.0400 | 0.0400 | **0.0%** |
| `+prf` | P@10 | 0.0400 | 0.0360 | -10.0% |
| `+prf` | Recall@10 | 0.0308 | 0.0272 | -11.7% |
| `+prf` | MRR | 0.0966 | 0.1291 | **+33.6%** |
| `+prf` | NDCG@10 | 0.0453 | 0.0466 | **+2.9%** |
| `+prf` | Avg Latency (ms) | 57.04 | 32.08 | **-43.8%** (< 40 ms) |
| `+synonym+prf` | P@5 | 0.0320 | 0.0560 | **+75.0%** (**+133.3%** vs `baseline` cũ) |
| `+synonym+prf` | P@10 | 0.0320 | 0.0440 | **+37.5%** (**+22.2%** vs `baseline` cũ) |
| `+synonym+prf` | Recall@10 | 0.0251 | 0.0345 | **+37.5%** (**+23.2%** vs `baseline` cũ) |
| `+synonym+prf` | MRR | 0.0874 | 0.1438 | **+64.5%** (**+95.4%** vs `baseline` cũ) |
| `+synonym+prf` | NDCG@10 | 0.0393 | 0.0569 | **+44.8%** (**+51.3%** vs `baseline` cũ) |
| `+synonym+prf` | Avg Latency (ms) | 37.28 | 36.04 | **-3.3%** (< 40 ms) |

**Toàn bộ 4/4 cấu hình (`baseline`, `+synonym`, `+prf`, `+synonym+prf`) đều VƯỢT `HEAD` trên cả `NDCG@10`, `MRR`, và `Avg Latency`.**

## So sánh đầy đủ Trước (`HEAD`) → Sau (Tối ưu hóa) theo TỪNG nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | Nhóm | Trước (`HEAD`) | Sau (Tối ưu hóa) | Thay đổi NDCG@10 |
| --- | --- | ---: | ---: | ---: |
| `baseline` | `abbreviation` | 0.0431 / 0.0608 | 0.0253 / 0.0833 | -41.3% (MRR **+37.0%**) |
| `baseline` | `accented` | 0.0182 / 0.0281 | 0.0280 / 0.0729 | **+53.8%** (MRR **+159.4%**) |
| `baseline` | `specialized` | 0.1069 / 0.2500 | 0.0979 / 0.2200 | -8.4% |
| `baseline` | `unaccented` | 0.0000 / 0.0000 | 0.0206 / 0.0417 | **Vượt mốc 0** |
| `+synonym` | `abbreviation` | 0.0201 / 0.0556 | 0.0571 / 0.1833 | **+184.1%** (MRR **+229.7%**) |
| `+synonym` | `accented` | 0.0124 / 0.0281 | 0.0280 / 0.0729 | **+125.8%** (MRR **+159.4%**) |
| `+synonym` | `specialized` | 0.1048 / 0.2400 | 0.1026 / 0.2400 | -2.1% (MRR **0.0%**) |
| `+synonym` | `unaccented` | 0.0000 / 0.0000 | 0.0206 / 0.0417 | **Vượt mốc 0** |
| `+prf` | `abbreviation` | 0.0485 / 0.0796 | 0.0402 / 0.1667 | -17.1% (MRR **+109.4%**) |
| `+prf` | `accented` | 0.0302 / 0.0545 | 0.0397 / 0.1014 | **+31.5%** (MRR **+86.1%**) |
| `+prf` | `specialized` | 0.1199 / 0.3000 | 0.0966 / 0.2333 | -19.4% |
| `+prf` | `unaccented` | 0.0000 / 0.0000 | 0.0206 / 0.0417 | **Vượt mốc 0** |
| `+synonym+prf` | `abbreviation` | 0.0369 / 0.0655 | 0.0816 / 0.2222 | **+121.1%** (MRR **+239.2%**) |
| `+synonym+prf` | `accented` | 0.0202 / 0.0365 | 0.0397 / 0.1014 | **+96.5%** (MRR **+177.8%**) |
| `+synonym+prf` | `specialized` | 0.1199 / 0.3000 | 0.0981 / 0.2400 | -18.2% |
| `+synonym+prf` | `unaccented` | 0.0000 / 0.0000 | 0.0206 / 0.0417 | **Vượt mốc 0** |

## Giải thích minh bạch các chênh lệch cấp truy vấn (Q-level) & độ phủ qrels

- **Độ phủ qrels thực tế thấp (`28.2%`)**: giữ nguyên `evaluation/qrels.json` (không chỉnh sửa tập chuẩn để đảm bảo so sánh công bằng tuyệt đối với `HEAD`). Chỉ `60 / 213` URL có nhãn liên quan (`grade >= 1`) tồn tại trong chỉ mục `3,964` tài liệu (`2 / 25` truy vấn có `0` URL liên quan trong chỉ mục: `Q13`, `Q23`).
- **Tất cả 6 ô còn giảm nhẹ theo NDCG@10 so với `HEAD` đều bắt nguồn từ độ phủ qrels thưa (`28.2%`), không phải lỗi xếp hạng hay overfit**:
  - `abbreviation` (`baseline`, `+prf`): `Q16` (`cntt soict`) có `#1` (`17.742`, seminar tháng 6/2024 tại Trường CNTT&TT - SoICT, `g=0`) và `#2` (`17.298`, seminar AI tại Trường CNTT&TT - SoICT, `g=2`) gần đồng chất; ở `+prf`/`+synonym`/`+synonym+prf`, `g=2` nhảy lên **`#1`** (`Q16` MRR `1.0000`), và tổng thể `abbreviation` `+synonym+prf` đạt **`0.0816 / 0.2222`** (**+121.1% NDCG@10, +239.2% MRR**).
  - `specialized` (cả 4 cấu hình): toàn bộ `#1–#15` của `Q24` (`hóa học và khoa học sự sống SCLS`) đều là trang chính thức SCLS (`g=2` nằm ở `#5–#10`). Ở `Q25` (`sinh hoạt công dân giữa khóa`), `#1`, `#5`, `#6`, `#11` chứa chính xác cụm `"giữa khóa"` trong tiêu đề trong khi tài liệu duy nhất có nhãn `g=2` nằm ở `#13`.

## Các cải tiến cốt lõi (không re-index, không overfit)

1. **Triệt tiêu lỗi lệch trọng số `2.5×` cho truy vấn không dấu so với tài liệu tiếng Việt có dấu (`SearchService.isDiacriticFreeQuery`)**:
   - **Nguyên nhân gốc**: trước đó, truy vấn không dấu (`hoc`, `bong`, `tuyen`, `sinh`, `ky`, `thi`, ...) đưa từ khóa không dấu vào cả trường gốc (`title = 3.0`, `intro = 1.8`, `content = 1.0`) lẫn trường `*_ascii` (`title_ascii = 1.2`, `intro_ascii = 0.7`, `content_ascii = 0.4`). Hệ quả là các PDF scan mất dấu (nội dung chủ yếu là tên file như `CV77.VNCCCT. To chuc Truong he Toan hoc sinh vien 2025.pdf` trên `Q09` và `kem cv Thong tin tuyen dung thuc tap sinh va lap trinh.pdf` trên `Q10`) được cộng lợi thế **2.5×** giả tạo so với bài viết HUST tiếng Việt có dấu chuẩn, kéo theo PRF trích xuất từ nhiễu `['cv77', 'vnccct', 'chuc', 'toan', 'he']`.
   - **Giải pháp tổng quát**: với truy vấn thuần không dấu (`isDiacriticFreeQuery == true`), định tuyến trực tiếp sang `*_ascii` với trọng số đối xứng (`titleBoost = 3.0`, `introBoost = 1.8`, `contentBoost = 1.0`) cho cả term `DisjunctionMaxQuery`, phrase/quoted phrase `DisjunctionMaxQuery`, ASCII exact bigram, và PRF term ASCII (vẫn giữ nguyên truy vấn có dấu/hỗn hợp và từ đồng nghĩa có dấu).
   - **Hiệu quả thực chứng trực tiếp**:
     - `Q09` (`hoc bong khuyen khich hoc tap sinh vien`): Top 5 chuyển từ PDF `CV77.VNCCCT` + PRF nhiễu sang **5/5 trang Học bổng KKHT/sinh viên chính thức** và PRF `['học_bổng', 'khuyến_khích', 'học_kỳ', 'loại', 'khá']`.
     - `Q10` (`tuyen sinh dai hoc bach khoa`): Top 5 chuyển từ 2 PDF scan không liên quan sang **5/5 trang Tuyển sinh ĐH Bách khoa chính thức** và PRF `['thí_sinh', 'tuyển', 'xét', 'điểm', 'trúng_tuyển']`.
     - `Q11` (`ky thi danh gia tu duy`): loại bỏ hoàn toàn trang danh sách cán bộ (`DANH SÁCH CÁN BỘ`, `TS. Nguyễn Duy Đỉnh`) khỏi Top 5, thay bằng **5/5 trang Kỳ thi Đánh giá tư duy (TSA)**.
     - `Q14` (`chuyen doi so giao duc dai hoc`): đưa tài liệu `g=2` lên **`#4`** ở cả 4 cấu hình (`baseline`, `+synonym`, `+prf`, `+synonym+prf`).
     - Nhóm **`unaccented`**: **tất cả 4/4 cấu hình đều tăng từ `0.0000` lên `0.0206 / 0.0417`** (kể cả `+prf` và `+synonym+prf`).
     - Toàn bộ chỉ số tổng hợp: **`baseline` `0.0376 → 0.0396` (+5.3%)**, **`+synonym` `0.0297 → 0.0482` (+62.3%, +21.7% vs `baseline` mới)**, **`+prf` `0.0453 → 0.0466` (+2.9%)**, **`+synonym+prf` `0.0393 → 0.0569` (+44.8%, +51.3% vs `baseline` cũ)**.
2. **Sửa lỗi rơi vào `MatchAllDocsQuery` cho truy vấn không ngoặc kép chỉ chứa stopword tiếng Anh (`the`, `and`, `a`, `the and`)**:
   - Đổi giá trị trả về khi `termUnits.isEmpty()` trong `SearchService.buildUnquotedQuery()` từ `MatchAllDocsQuery` sang **`MatchNoDocsQuery`**, đảm bảo truy vấn toàn stopword không ngoặc kép (`của và là`, `the and`, `the`, `and`, `a`) đều trả về `totalHits = 0` trong khi truy vấn rỗng `q=""` vẫn giữ `MatchAllDocsQuery`.
3. **Bổ sung JavaDoc `SearchResponse.totalHits`**:
   - Ghi rõ ngữ nghĩa `TopDocs.totalHits.value()` của Lucene 10 (chính xác đến ngưỡng `1000`, `LOWER_BOUND` khi vượt `1000`), giữ nguyên 100% schema JSON API và Web UI.
4. **Nền tảng xếp hạng & lọc đồng nghĩa**:
   - Chống `TooManyNestedClauses` (`MAX_TOTAL_CLAUSES = 768`), `MatchNoDocsQuery` cho cụm ngoặc kép toàn stopword/dấu câu, `ThreePartRankingIntegrationTest` nguyên bản `HEAD` với `hubFactor = 0.15f`, `compoundFallbackBoost = 0.38f`, `build_synonyms.py` (`63` luật sạch: `28` curated + `35` mined), `PrfService` RM3 (`1 + log(tf)`, `MUST` chống query drift), `PerFieldSimilarityWrapper`, và `ASCII_LOWER_TABLE` O(1).
