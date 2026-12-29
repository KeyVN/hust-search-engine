# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR)

## Tổng hợp 4 cấu hình

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.7760 | 0.7920 | 0.4702 | 0.8713 | 0.6596 | 13.92 | 25 |
| `+synonym` | 0.8160 | 0.8240 | 0.4836 | 0.8747 | 0.6881 | 16.56 | 25 |
| `+prf` | 0.7760 | 0.7800 | 0.4643 | 0.8693 | 0.6389 | 36.08 | 25 |
| `+synonym+prf` | 0.8160 | 0.8160 | 0.4796 | 0.8780 | 0.6723 | 45.08 | 25 |

## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | abbreviation | accented | specialized | unaccented |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 0.4045 / 0.6306 | 0.6673 / 0.9375 | 0.8188 / 1.0000 | 0.7718 / 0.9167 |
| `+synonym` | 0.5109 / 0.6444 | 0.6670 / 0.9375 | 0.8340 / 1.0000 | 0.7718 / 0.9167 |
| `+prf` | 0.3630 / 0.6222 | 0.6261 / 0.9375 | 0.7857 / 1.0000 | 0.8093 / 0.9167 |
| `+synonym+prf` | 0.4810 / 0.6583 | 0.6314 / 0.9375 | 0.8030 / 1.0000 | 0.8093 / 0.9167 |

## Phương pháp TREC Blind Pooling & Độ phủ (`evaluation/qrels_live.json`)

- **Kho đánh giá**: `5.087` tài liệu sạch (`APPROVED & SYNCED`), `56` tên miền con, `69` luật đồng nghĩa (`28` thủ công + `41` Gensim).
- **Quy trình xây dựng pool mù (không sửa mã nguồn `search-service`, giữ nguyên `evaluation/qrels.json`)**:
  - Với cả `25` truy vấn trong `evaluation/queries.json`: gom hợp **Top-15** kết quả của cả 4 cấu hình (`baseline`, `+synonym`, `+prf`, `+synonym+prf`) + tối đa **5 ứng viên bổ sung** khớp trực tiếp trong PostgreSQL (`moderation_status = 'APPROVED' AND sync_status = 'SYNCED'`).
  - Khử trùng theo `canonical_url`, trộn ngẫu nhiên bằng seed cố định `20261229`, ẩn toàn bộ tên cấu hình và thứ hạng trước khi chấm.
  - Chấm nhãn khách quan theo thang `0 / 1 / 2` dựa trên `canonical_url`, `doc_type`, `title_raw`, `intro_raw` và trích đoạn `content_raw` thật từ PostgreSQL.
- **Thống kê bộ nhãn `evaluation/qrels_live.json`**:
  - Tổng số cặp `(query_id, url)` đã chấm: **`603`** (gồm `125` ứng viên bổ sung trực tiếp từ PostgreSQL; trung bình **`24,12`** ứng viên/truy vấn).
  - Phân bố nhãn: **`231`** nhãn `2` (rất liên quan) · **`222`** nhãn `1` (liên quan một phần) · **`150`** nhãn `0` (không liên quan) — tổng **`453`** tài liệu liên quan (TB `18,12`/truy vấn, tối thiểu `2`/truy vấn, `0` truy vấn rỗng).
  - **Độ phủ**: **`100%`** (`603/603` URL tồn tại trong PostgreSQL `APPROVED & SYNCED` và khớp chỉ mục Lucene 10 hiện tại; **`0` URL chưa chấm trong Top-10** của cả 4 cấu hình).
- **Điểm nổi bật**:
  - **`+synonym`** dẫn đầu `P@5` (**`0.8160`**), `P@10` (**`0.8240`**), `Recall@10` (**`0.4836`**) và `NDCG@10` (**`0.6881`**, **+4,3%** so với `baseline` `0.6596`) với độ trễ **`16,56 ms`**; riêng nhóm `abbreviation` tăng **`0.4045 → 0.5109`** (**+26,3%**).
  - **`+synonym+prf`** dẫn đầu `MRR` (**`0.8780`**), đồng hạng `P@5` (**`0.8160`**) và cải thiện nhóm `unaccented` lên **`0.8093 / 0.9167`** (**+4,9%** vs `baseline` `0.7718`); nhóm `specialized` đạt **`MRR = 1.0000`** trên cả 4 cấu hình.
