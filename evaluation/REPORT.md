# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR)

## Tổng hợp 4 cấu hình

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0320 | 0.0280 | 0.0214 | 0.0900 | 0.0354 | 13.88 | 25 |
| `+synonym` | 0.0320 | 0.0320 | 0.0243 | 0.1167 | 0.0424 | 17.48 | 25 |
| `+prf` | 0.0320 | 0.0280 | 0.0214 | 0.1140 | 0.0390 | 43.04 | 25 |
| `+synonym+prf` | 0.0400 | 0.0320 | 0.0259 | 0.1267 | 0.0458 | 49.68 | 25 |

## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | abbreviation | accented | specialized | unaccented |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 0.0253 / 0.0833 | 0.0280 / 0.0729 | 0.0814 / 0.2000 | 0.0171 / 0.0278 |
| `+synonym` | 0.0402 / 0.1667 | 0.0280 / 0.0729 | 0.0986 / 0.2333 | 0.0171 / 0.0278 |
| `+prf` | 0.0402 / 0.1667 | 0.0277 / 0.0750 | 0.0779 / 0.2000 | 0.0206 / 0.0417 |
| `+synonym+prf` | 0.0654 / 0.2083 | 0.0190 / 0.0625 | 0.0951 / 0.2333 | 0.0206 / 0.0417 |

## Ghi chú độ phủ & so chiếu lịch sử (`evaluation/qrels.json`)

- **Kho đánh giá**: `5.087` tài liệu sạch (`APPROVED & SYNCED`), `56` tên miền con, `69` luật đồng nghĩa (`28` thủ công + `41` Gensim).
- **Độ phủ cố định của `evaluation/qrels.json` (không sửa file gốc)**:
  - Theo URL duy nhất: `66 / 228` URL (`28,9%`), `60 / 213` URL liên quan (`28,2%`).
  - Theo cặp `(query_id, url)`: `112 / 396` cặp (`28,3%`), `87 / 321` cặp liên quan (`27,1%`).
  - Truy vấn không có URL liên quan trong chỉ mục: `Q13`, `Q23` (`2 / 25`).
- **So chiếu lịch sử NDCG@10 / MRR (`3.964` docs → `5.087` docs)**:
  - `baseline`: `0.0396 / 0.0973` → `0.0354 / 0.0900` (`11,96 → 13,88 ms`)
  - `+synonym`: `0.0482 / 0.1253` → `0.0424 / 0.1167` (`14,60 → 17,48 ms`, **+19,8%** NDCG@10 vs `baseline` mới)
  - `+prf`: `0.0466 / 0.1291` → `0.0390 / 0.1140` (`32,08 → 43,04 ms`)
  - `+synonym+prf`: `0.0569 / 0.1438` → `0.0458 / 0.1267` (`36,04 → 49,68 ms`, **+29,4%** NDCG@10 vs `baseline` mới)
- Do độ phủ URL của `qrels.json` thưa (`28,2%`), khi kho tăng thêm `+1.123` tài liệu mới có chất lượng tốt chưa được gán nhãn trong tập cũ, chỉ số tuyệt đối giảm nhẹ. Xem đánh giá khách quan có độ phủ **100%** tại [REPORT_LIVE.md](REPORT_LIVE.md) (`evaluation/qrels_live.json`).
